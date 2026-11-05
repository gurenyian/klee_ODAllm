"""Generic, offline KLEE/LLM commit pilot for simple C projects (Linux/WSL).

The manifest supplies build sources/flags and a manual or LLM-generated harness. No
repository names, function names, expected outputs or input domains are built in.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent


def copy_partial_checkout(repo, destination, commit):
    repo = Path(repo).resolve()
    if not (repo / '.git').is_dir():
        return False
    partial = subprocess.run(['git', '-c', f'safe.directory={repo}', '-C', str(repo),
                              'config', '--bool', '--get', 'remote.origin.promisor'],
                             capture_output=True, text=True)
    if partial.stdout.strip() != 'true':
        return False
    head = subprocess.run(['git', '-c', f'safe.directory={repo}', '-C', str(repo),
                           'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    requested = subprocess.run(['git', '-c', f'safe.directory={repo}', '-C', str(repo),
                                'rev-parse', '--verify', commit],
                               check=True, capture_output=True, text=True).stdout.strip()
    if head != requested:
        raise ValueError('Partial-clone checkout must be pinned to the requested commit')
    dirty = subprocess.run(['git', '-c', f'safe.directory={repo}', '-C', str(repo),
                            'status', '--porcelain', '--untracked-files=no'],
                           check=True, capture_output=True, text=True).stdout
    if dirty:
        raise ValueError('Partial-clone checkout has tracked modifications')
    listed = subprocess.run(['git', '-c', f'safe.directory={repo}', '-C', str(repo),
                             'ls-files', '-z'], check=True, capture_output=True).stdout
    tracked = {os.fsdecode(name) for name in listed.split(b'\0') if name}
    directories = {str(parent) for name in tracked for parent in Path(name).parents}

    def ignore_untracked(directory, names):
        relative = Path(directory).relative_to(repo)
        if relative.parts and relative.parts[0] == '.git':
            return set()
        return {name for name in names if not (relative == Path('.') and name == '.git')
                and str(relative / name) not in tracked
                and str(relative / name) not in directories}

    shutil.copytree(repo, destination, symlinks=True, ignore=ignore_untracked)
    return True


def default_config(values):
    defaults = dict(cflags=[], ldflags=[], budget_seconds=180, probe_seconds=5,
        max_tests=128, max_candidates=2, path_threshold=64, min_saved_fraction=0.10,
        opt='opt-13', libc='klee', min_validation_tests=1, max_validation_tests=32,
        replay_timeout=3, clang='clang-13', llvm_link='llvm-link-13',
        llvm_cov='llvm-cov-13', llvm_profdata='llvm-profdata-13',
        klee=os.environ.get('ODA_KLEE_BIN', '/snap/bin/klee'),
        klee_root=os.environ.get('ODA_KLEE_ROOT', '/snap/klee/current/usr/local'))
    return dict(defaults, **values)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def walk(node):
    if isinstance(node, dict):
        yield node
        for child in node.get('inner', []):
            yield from walk(child)


def changed_lines(patch):
    result, line = set(), 0
    for text in patch.splitlines():
        if text.startswith('@@'):
            line = int(re.search(r'\+(\d+)', text)[1])
        elif text.startswith('+') and not text.startswith('+++'):
            result.add(line)
            line += 1
        elif not text.startswith(('-', '\\')):
            line += 1
    return sorted(result)


def call_name(node):
    refs = [x['referencedDecl']['name'] for x in walk(node.get('inner', [{}])[0])
            if x.get('kind') == 'DeclRefExpr' and x.get('referencedDecl', {}).get('kind') == 'FunctionDecl']
    return refs[0] if len(refs) == 1 else '<indirect>'


def condition_parts(node):
    children = node.get('inner', [])
    kind = node.get('kind')
    if kind == 'IfStmt':
        return children[:-(2 if node.get('hasElse') else 1)]
    if kind in ('WhileStmt', 'SwitchStmt'):
        return children[:-1]
    if kind == 'ForStmt':
        return children[:-1]
    if kind == 'DoStmt':
        return children[-1:]
    if kind in ('ConditionalOperator', 'BinaryConditionalOperator'):
        return children[:1]
    return []


def function_facts(node):
    """Conservative local return-value taint; no claim of alias completeness."""
    nodes = list(walk(node))
    local_ids = {n['id'] for n in nodes if n.get('kind') in ('VarDecl', 'ParmVarDecl') and n.get('storageClass') != 'static'}
    taint = {}

    def origins(expr):
        value = set()
        for part in walk(expr):
            if part.get('kind') == 'CallExpr':
                value.add(call_name(part))
            ref = part.get('referencedDecl', {})
            if part.get('kind') == 'DeclRefExpr':
                value.update(taint.get(ref.get('id'), set()))
        return value

    # Fixed point handles assignments before later condition uses, even loops.
    assignments = []
    for part in nodes:
        inner = part.get('inner', [])
        if part.get('kind') == 'VarDecl' and inner:
            assignments.append((part['id'], inner[-1]))
        if part.get('kind') in ('BinaryOperator', 'CompoundAssignOperator') and part.get('opcode') in (
                '=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=') and len(inner) == 2:
            lhs = [n for n in walk(inner[0]) if n.get('kind') == 'DeclRefExpr']
            if len(lhs) == 1:
                assignments.append((lhs[0]['referencedDecl']['id'], inner[1]))
    for _ in range(len(assignments) + 1):
        updated = False
        for identifier, rhs in assignments:
            new = taint.get(identifier, set()) | origins(rhs)
            if new != taint.get(identifier, set()):
                taint[identifier] = new
                updated = True
        if not updated:
            break
    controls, returns, writes = set(), set(), []
    for part in nodes:
        for expr in condition_parts(part):
            controls.update(origins(expr))
        if part.get('kind') == 'ReturnStmt':
            returns.update(origins(part))
        inner = part.get('inner', [])
        mutates = ((part.get('kind') in ('BinaryOperator', 'CompoundAssignOperator') and
                    part.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='))
                   or (part.get('kind') == 'UnaryOperator' and part.get('opcode') in ('++', '--')))
        if mutates and inner:
            lhs = list(walk(inner[0]))
            through_memory = any(n.get('kind') in ('ArraySubscriptExpr', 'MemberExpr') or
                                 (n.get('kind') == 'UnaryOperator' and n.get('opcode') == '*') for n in lhs)
            global_write = any(n.get('kind') == 'DeclRefExpr' and
                               n.get('referencedDecl', {}).get('kind') == 'VarDecl' and
                               n['referencedDecl']['id'] not in local_ids for n in lhs)
            if through_memory or global_write:
                writes.append(dict(offset=part.get('range', {}).get('begin', {}).get('offset'),
                                   memory=through_memory, global_state=global_write))
    sites = []
    for part in nodes:
        if part.get('kind') != 'CallExpr':
            continue
        begin = part.get('range', {}).get('begin', {})
        begin = begin.get('expansionLoc', begin)
        arguments = [x.get('type', {}).get('qualType', '') for x in part.get('inner', [])[1:]]
        sites.append(dict(callee=call_name(part), offset=begin.get('offset'), argument_types=arguments,
                          pointer_arguments_may_write=any('*' in t and not t.startswith('const ') for t in arguments)))
    calls = sorted({site['callee'] for site in sites})
    return dict(calls=calls, condition_dependencies=sorted(controls), return_dependencies=sorted(returns),
                writes=writes, call_sites=sites, leaf=not any(not n.startswith('__builtin_') for n in calls))


def extract_functions(tree, source, relative):
    raw = source.read_bytes()
    functions = []
    for node in tree.get('inner', []):
        if node.get('kind') != 'FunctionDecl':
            continue
        body = next((x for x in node.get('inner', []) if x.get('kind') == 'CompoundStmt'), None)
        loc = node.get('loc', {})
        # Headers/inlined definitions and macro-defined function bodies stay real.
        if not body or loc.get('includedFrom') or 'offset' not in loc:
            continue
        if 'file' in loc and Path(loc['file']).resolve() != source.resolve():
            continue
        name = node['name']
        if raw[loc['offset']:loc['offset'] + len(name)] != name.encode():
            continue
        begin, end = node['range']['begin'], node['range']['end']
        bbegin, bend = body['range']['begin'], body['range']['end']
        if any('offset' not in x for x in (begin, end, bbegin, bend)):
            continue
        start, stop = begin['offset'], end['offset'] + end['tokLen']
        facts = function_facts(node)
        for site in facts['call_sites']:
            site['line'] = raw[:site['offset']].count(b'\n') + 1 if site['offset'] is not None else None
            site['return_affects_condition'] = site['callee'] in facts['condition_dependencies']
        functions.append(dict(key=relative + '::' + name, file=relative, name=name,
            static=node.get('storageClass') == 'static', signature=node['type']['qualType'],
            begin=start, end=stop, body_begin=bbegin['offset'], body_end=bend['offset'] + bend['tokLen'],
            first_line=raw[:start].count(b'\n') + 1, last_line=raw[:stop].count(b'\n') + 1,
            source=raw[start:stop].decode(), **facts))
    return functions


def analyze_graph(functions, target_key, changes, shared_changes=()):
    by_key = {f['key']: f for f in functions}
    if len(by_key) != len(functions):
        raise ValueError('Duplicate function definitions in source inventory')
    for fn in functions:
        edges, external, conditions = [], [], []
        for name in fn['calls']:
            local = [f for f in functions if f['file'] == fn['file'] and f['name'] == name]
            matches = local or [f for f in functions if not f['static'] and f['name'] == name]
            if len(matches) > 1:
                raise ValueError('Ambiguous definition: ' + name)
            if matches:
                key = matches[0]['key']
                edges.append(key)
                if name in fn['condition_dependencies']:
                    conditions.append(key)
            else:
                external.append(name)
        fn.update(edges=edges, external_calls=external, condition_edges=conditions,
                  changed=bool(set(changes.get(fn['file'], [])) & set(range(fn['first_line'], fn['last_line'] + 1))))

    def reachable(key):
        seen, queue = set(), [key]
        while queue:
            item = queue.pop()
            if item not in seen:
                seen.add(item)
                queue.extend(by_key[item]['edges'])
        return seen

    target_reach = reachable(target_key)
    control_roots = {key for fn in functions if fn['key'] in target_reach for key in fn['condition_edges']}
    control_reach = set().union(*(reachable(k) for k in control_roots)) if control_roots else set()
    for fn in functions:
        below = reachable(fn['key'])
        reasons = []
        if fn['key'] in control_reach:
            reasons.append('return/control dependency (direct, local taint, or transitive callee)')
        if any(by_key[k]['writes'] for k in below):
            reasons.append('syntactic memory/global write in function or its dependency subtree')
        if any(site['pointer_arguments_may_write'] for k in below for site in by_key[k]['call_sites']):
            reasons.append('conservative possible write through a pointer argument')
        fn.update(reachable=fn['key'] in target_reach, relevant_reasons=reasons,
                  protected=bool(shared_changes or fn['key'] == target_key or any(by_key[k]['changed'] or k == target_key for k in below)),
                  shared_change_protection=list(shared_changes),
                  subtree=sorted(below))
    return functions


def read_ktest(path):
    raw = Path(path).read_bytes()
    if raw[:5] not in (b'KTEST', b'BOUT\n'):
        raise ValueError('Invalid KTest: ' + str(path))
    offset = 5

    def u32():
        nonlocal offset
        result = struct.unpack('>I', raw[offset:offset + 4])[0]
        offset += 4
        return result

    def data():
        nonlocal offset
        n = u32()
        result = raw[offset:offset + n]
        offset += n
        if len(result) != n:
            raise ValueError('Truncated KTest')
        return result

    version = u32()
    if version > 3:
        raise ValueError('Unsupported KTest version')
    for _ in range(u32()):
        data()
    if version >= 2:
        u32(); u32()
    return [(data().decode(), data().hex()) for _ in range(u32())]


class Runner:
    def __init__(self, output):
        self.out = Path(output).resolve()
        self.state = load(self.out / 'state.json') if (self.out / 'state.json').exists() else {}
        self.deadline = None

    def checkpoint(self):
        save(self.out / 'state.json', self.state)

    @property
    def source(self):
        return self.out / 'source'

    @property
    def config(self):
        return self.state['config']

    def remaining(self):
        return max(0, self.deadline - time.monotonic()) if self.deadline else float('inf')

    def shared_harness_cost(self):
        return float(self.config.get('harness_generation', {}).get('seconds', 0))

    def checkout(self, repo, commit):
        if Path(repo).exists():
            if not copy_partial_checkout(repo, self.source, commit):
                self.command(['git', 'clone', '--no-checkout', '--no-hardlinks', '--', repo, self.source], 'clone', cwd=self.out)
                self.command(['git', 'checkout', '--detach', commit], 'checkout')
        else:
            self.source.mkdir()
            self.command(['git', 'init', '-q'], 'init')
            self.command(['git', 'remote', 'add', 'origin', repo], 'remote')
            self.command(['git', 'fetch', '--depth=2', 'origin', commit], 'fetch', timeout=180)
            self.command(['git', 'checkout', '--detach', 'FETCH_HEAD'], 'checkout')
        self.state['commit'] = self.command(['git', 'rev-parse', 'HEAD'], 'commit')['stdout'].strip()
        self.state['parent'] = self.command(['git', 'rev-parse', 'HEAD^'], 'parent')['stdout'].strip()

    def command(self, argv, name, cwd=None, timeout=120, check=True, env=None):
        timeout = min(timeout, self.remaining())
        if timeout < 0.1:
            raise TimeoutError('Testing budget exhausted before ' + name)
        log = self.out / 'logs' / name
        log.parent.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        process = subprocess.Popen([str(x) for x in argv], cwd=cwd or self.source,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
        killed = False
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
            killed = True
        log.with_suffix('.stdout').write_bytes(stdout)
        log.with_suffix('.stderr').write_bytes(stderr)
        row = dict(command=list(map(str, argv)), seconds=time.monotonic() - start,
                   exit_code=process.returncode, watchdog_timeout=killed, log=str(log.relative_to(self.out)))
        with (self.out / 'commands.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row) + '\n')
        if check and (killed or process.returncode):
            raise RuntimeError(name + ' failed; see ' + str(log.with_suffix('.stderr')))
        return dict(**row, stdout=stdout.decode(errors='replace'), stderr=stderr.decode(errors='replace'))

    def flags(self, source_relative=None):
        source_flags = self.config.get('source_cflags', {}).get(source_relative,
                                                               self.config['cflags'])
        return ['-I' + str(ROOT / 'include'), '-I' + self.config['klee_root'] + '/include', *source_flags]

    def ast(self, source, name, extra=(), source_relative=None):
        if source_relative is None:
            try:
                source_relative = Path(source).resolve().relative_to(self.source.resolve()).as_posix()
            except ValueError:
                pass
        row = self.command([self.config['clang'], *self.flags(source_relative), *extra,
                            '-Xclang', '-ast-dump=json',
                            '-fsyntax-only', source], name)
        return json.loads(row['stdout'])

    def build(self, replacements, label, native=False):
        directory = self.out / 'build' / label
        directory.mkdir(parents=True, exist_ok=True)
        sources = []
        for index, relative in enumerate(self.config['sources']):
            original = self.source / relative
            text = original.read_bytes()
            edits = [(f, replacements[f['key']]) for f in self.state['functions'] if f['file'] == relative and f['key'] in replacements]
            for fn, body in sorted(edits, key=lambda x: x[0]['body_begin'], reverse=True):
                text = text[:fn['body_begin']] + body.encode() + text[fn['body_end']:]
            if edits:
                # Preserve quoted local includes without modifying the pinned checkout.
                path = directory / (str(index) + '-' + original.name)
                path.write_bytes(text)
            else:
                path = original
            sources.append((path, ['-iquote', str(original.parent)]))
        sources.append((self.out / 'harness.c', []))
        objects = []
        for index, (path, extra) in enumerate(sources):
            output = directory / (str(index) + ('.o' if native else '.bc'))
            source_relative = self.config['sources'][index] if index < len(self.config['sources']) else None
            flags = ['-DODA_NATIVE', '-ffunction-sections', '-fdata-sections', '-fprofile-instr-generate', '-fcoverage-mapping'] if native else [
                     '-include', 'klee/klee.h', '-emit-llvm', '-Xclang', '-disable-O0-optnone']
            self.command([self.config['clang'], *self.flags(source_relative),
                          *extra, '-O0', '-g', '-fno-builtin',
                          *flags, '-c', path, '-o', output], label + '-compile-' + str(index))
            objects.append(output)
        result = directory / ('program' if native else 'program.bc')
        if native:
            lib = self.config['klee_root'] + '/lib'
            self.command([self.config['clang'], *objects, '-fprofile-instr-generate', '-L' + lib,
                          '-Wl,-rpath,' + lib, '-Wl,--gc-sections', '-lkleeRuntest', *self.config['ldflags'], '-o', result], label + '-link')
        else:
            linked = directory / 'linked.bc'
            self.command([self.config['llvm_link'], *objects, '-o', linked], label + '-link')
            self.command([self.config['opt'], '-internalize', '-internalize-public-api-list=main',
                          '-globaldce', linked, '-o', result], label + '-prune')
        return result

    def klee(self, bitcode, label, seconds, allow_external_calls=False):
        output = self.out / 'klee' / label
        output.parent.mkdir(parents=True, exist_ok=True)
        result = self.command([self.config['klee'], '--libc=' + self.config['libc'], '--max-memory=2048',
            '--only-output-states-covering-new',
            '--max-tests=' + str(self.config['max_tests']), '--max-time=' + str(max(1, int(seconds))) + 's',
            '--output-dir=' + str(output), bitcode], label, timeout=max(15, seconds + 10), check=False)
        text = result['stdout'] + result['stderr']
        counts = {}
        for key in ('completed paths', 'partially completed paths', 'generated tests'):
            match = re.search(re.escape(key) + r'\s*=\s*(\d+)', text)
            counts[key] = int(match[1]) if match else 0
        result.pop('stdout'); result.pop('stderr')
        unresolved = sorted(set(re.findall(r'undefined reference to function:?\s*[\x27\"]?([\w.]+)', text)))
        external = sorted(set(re.findall(r'calling external:\s*[\x27\"]?([\w.]+)', text)))
        result.update(directory=str(output), counts=counts,
            time_limit_reached='HaltTimer' in text or 'max-time exceeded' in text,
            errors=sorted(p.name for p in output.glob('*.err')),
            unresolved_declarations=unresolved, external_calls=external)
        save(self.out / 'klee' / (label + '.json'), result)
        if result['watchdog_timeout'] or result['exit_code'] or (external and not allow_external_calls):
            raise RuntimeError('Invalid KLEE execution: ' + label + '; see logs and klee/' + label + '.json')
        return result

    def tests(self, result):
        unique = {}
        for path in sorted(Path(result['directory']).glob('*.ktest')):
            value = read_ktest(path)
            unique.setdefault(digest(json.dumps(value)), path)
        return list(unique.values())

    def replay(self, binary, tests, label, require_marker=True):
        rows = []
        profiles = self.out / 'replay' / label
        profiles.mkdir(parents=True, exist_ok=True)
        for index, test in enumerate(tests):
            env = dict(os.environ, KTEST_FILE=str(test), LLVM_PROFILE_FILE=str(profiles / (str(index) + '.profraw')))
            env.pop('KLEE_RANDOM', None)
            env.pop('KLEE_RUN_TEST_ERRORS_NON_FATAL', None)
            row = self.command([binary], label + '-' + str(index), env=env, check=False,
                               timeout=self.config['replay_timeout'])
            valid = (row['exit_code'] == 0 and not row['watchdog_timeout'] and
                     (not require_marker or 'ODA:' in row['stdout']) and
                     not re.search(r'KLEE_RUN_TEST_ERROR|invalid klee_assume|object name mismatch|KLEE-RUNTIME:.*(?:error|cannot|unable)', row['stderr'], re.I))
            rows.append(dict(test=str(test), valid=valid, exit_code=row['exit_code'],
                stdout=row['stdout'], stderr=row['stderr'], seconds=row['seconds']))
        save(profiles / 'results.json', rows)
        return rows

    def coverage(self, binary, label):
        directory = self.out / 'replay' / label
        profiles = sorted(directory.glob('*.profraw'))
        if not profiles:
            raise RuntimeError('No real replay profiles: ' + label)
        merged = directory / 'coverage.profdata'
        self.command([self.config['llvm_profdata'], 'merge', '-sparse', *profiles, '-o', merged], label + '-merge')
        target = next(f for f in self.state['functions'] if f['key'] == self.state['target_key'])
        source = str((self.source / target['file']).resolve())
        row = self.command([self.config['llvm_cov'], 'export', binary, '-instr-profile=' + str(merged),
                            '-name=' + self.config['target'], source], label + '-export')
        exported = json.loads(row['stdout'])
        save(directory / 'coverage.json', exported)
        files = [f for datum in exported['data'] for f in datum['files'] if str(Path(f['filename']).resolve()) == source]
        if len(files) != 1:
            raise RuntimeError('Target coverage mapping not found')
        shown = self.command([self.config['llvm_cov'], 'show', binary,
                              '-instr-profile=' + str(merged), '-name=' + self.config['target'],
                              source], label + '-show')['stdout']
        (directory / 'coverage-lines.txt').write_text(shown, encoding='utf-8')
        executable, covered = set(), set()
        for line in shown.splitlines():
            match = re.match(r'^\s*(\d+)\|\s*([^|]*)\|', line)
            if not match or not target['first_line'] <= int(match[1]) <= target['last_line']:
                continue
            count = match[2].strip()
            if count and count != '-':
                executable.add(int(match[1]))
                if float(count.rstrip('kMGT')) > 0:
                    covered.add(int(match[1]))
        changed = set(self.state['changes'].get(target['file'], [])) & executable
        if not changed:
            raise RuntimeError('No executable added/modified lines inside target')
        branches = [b for b in files[0].get('branches', []) if target['first_line'] <= b[0] <= target['last_line']]
        return dict(changed_lines_total=len(changed), changed_lines_hit=len(changed & covered),
            changed_lines=sorted(changed), changed_lines_covered=sorted(changed & covered),
            target_lines_total=len(executable), target_lines_hit=len(covered),
            target_branch_sides_total=2 * len(branches),
            target_branch_sides_hit=sum(int(b[4] > 0) + int(b[5] > 0) for b in branches),
            all_dependencies_real=True, whole_application_reachability_claim=False)

    def prepare(self, manifest, overrides):
        if self.state or self.out.exists():
            raise ValueError('Use a new --output directory; existing evidence is never overwritten')
        self.out.mkdir(parents=True)
        start = time.monotonic()
        cfg = load(manifest)
        cfg.update({k: v for k, v in overrides.items() if v is not None})
        cfg = default_config(cfg)
        for key in ('repo', 'commit', 'target', 'target_file', 'sources', 'harness', 'input_contract'):
            if not cfg.get(key):
                raise ValueError('Missing manifest field: ' + key)
        if not re.fullmatch(r'[A-Za-z_]\w*', cfg['target']):
            raise ValueError('Invalid C function name')
        if cfg['budget_seconds'] < 30 or cfg['probe_seconds'] < 1 or cfg['max_tests'] < 1:
            raise ValueError('Require budget >=30s, probe >=1s, max_tests >=1')
        repo = cfg['repo']
        local = (Path(manifest).resolve().parent / repo).resolve()
        if local.exists():
            repo = str(local)
        harness = (Path(manifest).resolve().parent / cfg['harness']).resolve()
        shutil.copyfile(harness, self.out / 'harness.c')
        generation = cfg.get('harness_generation')
        if generation:
            from harness_auto import verify_generation
            verify_generation(generation, harness, cfg)
        self.state = dict(schema_version=1, config=cfg, policy_preparation_seconds=0,
                          limitations=['offline, bounded harness only; sampled behavior checking is not equivalence proof',
                                       'prefix-stop profiling measures whole-driver effects, not exclusive per-function time',
                                       'local variable taint and syntactic writes; complex alias/control dependence is incomplete'])
        if generation:
            self.state['limitations'].append('automatic harness checks are bounded evidence, not proof of object invariants, complete observations or application-entry reachability')
        self.checkout(repo, cfg['commit'])
        commit, parent = self.state['commit'], self.state['parent']
        self.state['harness_sha256'] = digest(harness.read_bytes())
        if generation and commit != generation['commit']:
            raise ValueError('Generated harness commit binding changed')
        for source in cfg['sources']:
            path = (self.source / source).resolve()
            if not path.is_relative_to(self.source) or not path.is_file() or path.suffix != '.c':
                raise ValueError('Sources must be existing C files inside the pinned repository: ' + source)
        self.state['functions'] = []
        self.state['common_setup_seconds'] = time.monotonic() - start
        start = time.monotonic()
        functions, changes, shared_changes, context_headers = [], {}, [], {}
        modified_files = self.command(['git', 'diff', '--name-only', parent, commit], 'changed-files')['stdout'].splitlines()
        shared_changes.extend('header:' + p for p in modified_files if Path(p).suffix in ('.h', '.inc'))
        for i, relative in enumerate(cfg['sources']):
            tree = self.ast(self.source / relative, 'ast-' + str(i))
            functions.extend(extract_functions(tree, self.source / relative, relative))
            dependencies = self.command([cfg['clang'], *self.flags(relative), '-MM', '-MT', 'oda',
                                         self.source / relative], 'headers-' + str(i))['stdout']
            for token in shlex.split(dependencies.replace('\\\n', ' '))[1:]:
                header = (self.source / token).resolve()
                if header.is_relative_to(self.source) and header.suffix in ('.h', '.inc') and header.is_file():
                    context_headers[header.relative_to(self.source).as_posix()] = digest(header.read_bytes())
            patch = self.command(['git', 'diff', '--unified=0', parent, commit, '--', relative], 'diff-' + str(i))['stdout']
            changes[relative] = changed_lines(patch)
            raw = (self.source / relative).read_bytes()
            for declaration in tree.get('inner', []):
                if declaration.get('kind') != 'VarDecl' or declaration.get('loc', {}).get('includedFrom'):
                    continue
                bounds = declaration.get('range', {})
                if 'offset' in bounds.get('begin', {}) and 'offset' in bounds.get('end', {}):
                    first = raw[:bounds['begin']['offset']].count(b'\n') + 1
                    last = raw[:bounds['end']['offset']].count(b'\n') + 1
                    if set(changes[relative]) & set(range(first, last + 1)):
                        shared_changes.append('global:' + relative + ':' + declaration.get('name', '?'))
        key = cfg['target_file'] + '::' + cfg['target']
        if key not in {f['key'] for f in functions}:
            raise ValueError('Target definition not found in listed translation units: ' + key)
        functions = analyze_graph(functions, key, changes, shared_changes)
        target = next(f for f in functions if f['key'] == key)
        if not target['changed']:
            raise ValueError('Target contains no added/modified lines in this commit')
        self.state.update(functions=functions, changes=changes, target_key=key, context_headers=context_headers)
        self.state['policy_preparation_seconds'] += time.monotonic() - start
        save(self.out / 'dependency-inventory.json', functions)
        start = time.monotonic()
        self.state['real_bc'] = str(self.build({}, 'real'))
        self.state['real_native'] = str(self.build({}, 'real-native', native=True))
        self.state['common_setup_seconds'] += time.monotonic() - start
        self.checkpoint()
        self.deadline = time.monotonic() + cfg['budget_seconds'] - self.shared_harness_cost() - self.state['policy_preparation_seconds'] - self.reserve()
        start = time.monotonic()
        decisions = []
        real = self.klee(self.state['real_bc'], 'real-probe', cfg['probe_seconds'])
        tests = self.tests(real)[:cfg['max_validation_tests']]
        if real['errors'] or len(tests) < cfg['min_validation_tests']:
            raise RuntimeError('Real harness probe errors or insufficient concrete validation tests')
        original = self.replay(self.state['real_native'], tests, 'validation-real')
        if not all(row['valid'] for row in original):
            raise RuntimeError('Real probe replay failed or missing oda_observe output')
        repeat = self.replay(self.state['real_native'], tests[:2], 'validation-determinism')
        if [r['stdout'] for r in repeat] != [r['stdout'] for r in original[:2]]:
            raise RuntimeError('Nondeterministic harness observations; cannot compare summaries')
        self.state.update(real_probe=real, validation_tests=list(map(str, tests)), validation_observations=original)
        candidates = sorted((f for f in functions if f['reachable'] and f['relevant_reasons'] and not f['protected']),
                            key=lambda f: (f['leaf'], f['key']))
        pressure = sum(real['counts'][k] for k in ('completed paths', 'partially completed paths'))
        real_expensive = real['time_limit_reached'] or real['seconds'] >= 0.9 * cfg['probe_seconds'] or pressure >= cfg['path_threshold']
        for fn in candidates:
            if sum(d['request_llm'] for d in decisions) >= cfg['max_candidates'] or self.remaining() < cfg['probe_seconds'] + 5:
                decisions.append(dict(key=fn['key'], request_llm=False, reason='candidate/budget cap'))
                continue
            # A profiling intervention only: stop the current execution path at
            # this dependency entry, while retaining real caller initialization.
            try:
                stopped = self.build({fn['key']: '{ klee_silent_exit(0); }'}, 'stop-' + str(len(decisions)))
                probe = self.klee(stopped, 'stop-probe-' + str(len(decisions)), cfg['probe_seconds'])
            except (RuntimeError, TimeoutError) as exc:
                decisions.append(dict(key=fn['key'], request_llm=False,
                                      reason='prefix probe unsupported or out of budget: ' + str(exc)))
                continue
            saved = real['seconds'] - probe['seconds']
            path_drop = pressure - sum(probe['counts'][k] for k in ('completed paths', 'partially completed paths'))
            impacted = saved >= max(0.1, 0.1 * real['seconds']) or path_drop >= cfg['path_threshold']
            request = real_expensive and impacted
            decisions.append(dict(key=fn['key'], leaf=fn['leaf'], request_llm=request,
                reason='whole-driver pressure and prefix-stop impact' if request else 'no measured whole-driver pressure/impact',
                real_probe_seconds=real['seconds'], prefix_stop_probe=probe, seconds_difference=saved,
                path_difference=path_drop, relevance=fn['relevant_reasons']))
        self.state['decisions'] = decisions
        self.state['policy_preparation_seconds'] += time.monotonic() - start
        self.state['stage'] = 'prepared'
        self.deadline = None
        self.checkpoint()
        save(self.out / 'selection.json', decisions)
        print('Prepared:', commit, '| candidates:', sum(d['request_llm'] for d in decisions), flush=True)

    def reserve(self):
        return min(20, self.config['budget_seconds'] * 0.15)

    def verify_inputs(self):
        if digest((self.out / 'harness.c').read_bytes()) != self.state['harness_sha256']:
            raise ValueError('Harness changed after prepare; create a new run')
        actual = self.command(['git', 'rev-parse', 'HEAD'], 'verify-commit')['stdout'].strip()
        dirty = self.command(['git', 'status', '--porcelain'], 'verify-clean')['stdout'].strip()
        if actual != self.state['commit'] or dirty:
            raise ValueError('Pinned source checkout changed after prepare; create a new run')

    def summarize(self):
        if self.state.get('stage') != 'prepared':
            raise ValueError('summarize requires a successful prepare stage')
        phase_start = time.monotonic()
        model_seconds = 0
        from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env
        selected = [d for d in self.state['decisions'] if d['request_llm']]
        if selected:
            cfg = load_llm_config_from_env()
            cfg.retries, cfg.temperature, cfg.max_tokens = 0, 0, 3500
            client = OpenAICompatLLM(cfg)
            client._client = client._client.with_options(max_retries=0)
        for index, decision in enumerate(selected):
            directory = self.out / 'llm' / str(index)
            directory.mkdir(parents=True, exist_ok=True)
            fn = next(f for f in self.state['functions'] if f['key'] == decision['key'])
            scope = dict(commit=self.state['commit'], harness_sha256=self.state['harness_sha256'],
                         input_contract=self.config['input_contract'], cflags=self.config['cflags'])
            context = dict(function=fn, input_scope=scope, target=self.state['target_key'],
                harness=(self.out / 'harness.c').read_text(), decision=decision,
                observation_api=(ROOT / 'include/oda_harness.h').read_text(),
                supporting_headers={p: (self.source / p).read_text() for p in self.state.get('context_headers', {})},
                supporting_sources={p: (self.source / p).read_text() for p in self.config['sources']})
            prompt = '''Create a C dependency summary to reduce KLEE exploration cost.
Return one JSON object with exactly: function, applicability, body,
preserved_behaviors, unmodeled_effects, unknowns.
Do NOT include a type field. The final three fields must be JSON arrays;
unknowns and unmodeled_effects must be empty arrays when nothing is omitted.
function must equal context.function.name; applicability must copy input_scope
exactly. body is ONLY a compound statement { ... } replacing that function body.
Preserve its existing signature, return values, all caller-visible memory writes,
pointer offsets and global effects under this exact bounded caller harness.
Use the real source and call context. Do not invent or narrow the input scope.
Do not change the target, harness, initialization or caller constraints.
No includes/preprocessor, helper functions, KLEE APIs, new symbolic values,
assume/assert, asm, allocation or I/O. Calls are limited to __builtin_* and
strlen/memcpy/memmove/memset. Prefer equivalent bounded/branchless expressions.
Actively eliminate avoidable data-dependent branches: for example, conditional
increments can often become arithmetic accumulation of a boolean or bit value.
Copying a branch-heavy dependency into the caller does not reduce path cost.
If necessary context/semantics are unknown, put them in unknowns; do not guess.
No expected correct target outputs are supplied; this is coverage generation.
CONTEXT:\n''' + json.dumps(context, ensure_ascii=False, indent=2)
            save(directory / 'context.json', context)
            (directory / 'prompt.txt').write_text(prompt, encoding='utf-8')
            remaining = self.config['budget_seconds'] - self.shared_harness_cost() - self.state['policy_preparation_seconds'] - self.reserve()
            started = time.monotonic()
            receipt = dict(fresh_request=False, requested_model=cfg.model, prompt_sha256=digest(prompt))
            try:
                if remaining < 3 or len(prompt) > 120000:
                    raise ValueError('Model context or testing budget limit')
                receipt['fresh_request'] = True
                response = client._client.chat.completions.create(model=cfg.model,
                    messages=[dict(role='system', content='You are a careful C semantic modeling expert.'),
                              dict(role='user', content=prompt)], temperature=0, max_tokens=3500,
                    timeout=min(120, remaining), response_format={'type': 'json_object'})
                raw = response.choices[0].message.content or ''
                (directory / 'response.txt').write_text(raw, encoding='utf-8')
                cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip())
                save(directory / 'candidate.json', json.loads(cleaned))
                receipt.update(returned_model=response.model, response_id=response.id,
                    usage=response.usage.model_dump() if response.usage else None, response_sha256=digest(raw), failure=None)
            except Exception as exc:
                # Only record exception category: SDK messages can contain URLs/credentials.
                receipt['failure'] = type(exc).__name__
            receipt['seconds'] = time.monotonic() - started
            model_seconds += receipt['seconds']
            self.state['policy_preparation_seconds'] += receipt['seconds']
            decision['model_directory'] = directory.relative_to(self.out).as_posix()
            save(directory / 'receipt.json', receipt)
            self.checkpoint()
            print('LLM:', fn['name'], '|', receipt.get('failure') or 'response saved', flush=True)
        self.state['policy_preparation_seconds'] += time.monotonic() - phase_start - model_seconds
        self.state['stage'] = 'summarized'
        self.checkpoint()

    def validate_candidate(self, decision, replacements, index):
        directory = self.out / decision['model_directory'].replace('\\', '/')
        receipt = load(directory / 'receipt.json')
        if receipt.get('failure'):
            raise ValueError('model request failed: ' + receipt['failure'])
        candidate = load(directory / 'candidate.json')
        raw = (directory / 'response.txt').read_text(encoding='utf-8')
        prompt = (directory / 'prompt.txt').read_text(encoding='utf-8')
        parsed_raw = json.loads(re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip()))
        if (parsed_raw != candidate or digest(raw) != receipt['response_sha256'] or
                digest(prompt) != receipt['prompt_sha256']):
            raise ValueError('Model output/receipt provenance mismatch')
        # Some compatible services insert response_format metadata into content.
        # Ignore only this exact inert marker; preserve the unmodified response.
        if candidate.get('type') == 'json_object':
            candidate = {k: v for k, v in candidate.items() if k != 'type'}
        fn = next(f for f in self.state['functions'] if f['key'] == decision['key'])
        scope = load(directory / 'context.json')['input_scope']
        expected = {'function', 'applicability', 'body', 'preserved_behaviors', 'unmodeled_effects', 'unknowns'}
        if set(candidate) != expected or candidate['function'] != fn['name'] or candidate['applicability'] != scope:
            raise ValueError('summary schema/scope mismatch')
        if candidate['unknowns'] or candidate['unmodeled_effects']:
            raise ValueError('summary has unknown or unmodeled effects')
        if not all(isinstance(candidate[k], list) for k in ('unknowns', 'unmodeled_effects', 'preserved_behaviors')):
            raise ValueError('summary behavior fields must be arrays')
        body = candidate['body']
        if not isinstance(body, str) or not body.strip().startswith('{') or not body.strip().endswith('}'):
            raise ValueError('summary must be one compound statement')
        if re.search(r'^\s*#|\bklee_|\b(?:asm|__asm__|assert|assume|malloc|calloc|realloc|free)\b', body, re.M):
            raise ValueError('forbidden summary API/directive')
        replacements = dict(replacements, **{fn['key']: body})
        binary = self.build(replacements, 'candidate-native-' + str(index), native=True)
        # Parsing the actual replacement rejects escaped bodies/new helper defs.
        source_index = self.config['sources'].index(fn['file'])
        modified = binary.parent / (str(source_index) + '-' + Path(fn['file']).name)
        tree = self.ast(modified, 'candidate-ast-' + str(index),
                        ['-iquote', str((self.source / fn['file']).parent)],
                        source_relative=fn['file'])
        parsed = extract_functions(tree, modified, fn['file'])
        original_defs = [f for f in self.state['functions'] if f['file'] == fn['file']]
        if {(f['name'], f['signature']) for f in parsed} != {(f['name'], f['signature']) for f in original_defs}:
            raise ValueError('summary changed declarations/function inventory')
        replacement = next(f for f in parsed if f['name'] == fn['name'])
        data = modified.read_bytes()[replacement['body_begin']:replacement['body_end']].decode()
        if data.strip() != body.strip():
            raise ValueError('summary escaped function body')
        if any(not c.startswith('__builtin_') and c not in ('strlen', 'memcpy', 'memmove', 'memset') for c in replacement['calls']):
            raise ValueError('summary introduces unsupported ordinary calls')
        observed = self.replay(binary, [Path(p) for p in self.state['validation_tests']], 'candidate-check-' + str(index))
        real = self.state['validation_observations']
        if not all(r['valid'] for r in observed) or [r['stdout'] for r in observed] != [r['stdout'] for r in real]:
            raise ValueError('summary differs from real harness observations')
        bc = self.build(replacements, 'candidate-' + str(index))
        probe = self.klee(bc, 'candidate-probe-' + str(index), self.config['probe_seconds'])
        if probe['errors'] or probe['time_limit_reached']:
            raise ValueError('summary probe errors or reaches time limit')
        extra = self.tests(probe)
        if not extra:
            raise ValueError('summary probe generated no tests')
        actual = self.replay(self.state['real_native'], extra, 'candidate-real-extra-' + str(index))
        summary = self.replay(binary, extra, 'candidate-extra-' + str(index))
        if not all(r['valid'] for r in actual + summary) or [r['stdout'] for r in actual] != [r['stdout'] for r in summary]:
            raise ValueError('summary differs on its own generated inputs')
        if probe['seconds'] > (1 - self.config['min_saved_fraction']) * self.state['real_probe']['seconds']:
            raise ValueError('no measured whole-driver cost reduction')
        return body, dict(probe=probe, validation_tests=len(observed) + len(extra),
                          check='bounded native observation comparison, not equivalence proof')

    def finish(self):
        if self.state.get('stage') != 'summarized':
            raise ValueError('finish requires a successful summarize stage')
        cfg = self.config
        started = time.monotonic()
        self.deadline = started + cfg['budget_seconds'] - self.shared_harness_cost() - self.state['policy_preparation_seconds'] - self.reserve()
        self.verify_inputs()
        replacements, adoption = {}, []
        for i, decision in enumerate(self.state['decisions']):
            if not decision.get('model_directory'):
                continue
            row = dict(key=decision['key'], adopted=False)
            try:
                body, evidence = self.validate_candidate(decision, replacements, i)
                replacements[decision['key']] = body
                row.update(adopted=True, **evidence)
            except (ValueError, RuntimeError, TimeoutError) as exc:
                row['reason'] = str(exc)
            adoption.append(row)
            save(self.out / 'adoption.json', adoption)
        try:
            policy_bc = self.build(replacements, 'policy') if replacements else Path(self.state['real_bc'])
            policy_native = self.build(replacements, 'policy-native', native=True) if replacements else None
        except TimeoutError:
            replacements = {}
            policy_bc, policy_native = Path(self.state['real_bc']), None
            for row in adoption:
                row.update(adopted=False, reason='budget exhausted before policy build; use real implementation')
        self.state['policy_preparation_seconds'] += time.monotonic() - started
        self.state['adoption'] = adoption
        self.state['replacements'] = replacements
        save(self.out / 'adoption.json', adoption)
        self.deadline = None
        self.checkpoint()
        groups = {}
        for group, bc in [('baseline', Path(self.state['real_bc'])), ('policy', policy_bc)]:
            spent = self.shared_harness_cost() + (self.state['policy_preparation_seconds'] if group == 'policy' else 0)
            start = time.monotonic()
            self.deadline = start + max(0, cfg['budget_seconds'] - spent)
            try:
                if self.remaining() < self.reserve() + 2:
                    raise TimeoutError('No final testing budget after preparation')
                klee = self.klee(bc, 'final-' + group, self.remaining() - self.reserve() - 1)
                tests = self.tests(klee)
                if not tests or klee['errors']:
                    raise RuntimeError('Final KLEE has no inputs or reports errors')
                replay = self.replay(self.state['real_native'], tests, group)
                if not all(r['valid'] for r in replay):
                    raise RuntimeError('Incomplete/invalid real replay')
                mismatch = False
                if group == 'policy' and policy_native:
                    summarized = self.replay(policy_native, tests, 'policy-summary-audit')
                    mismatch = (not all(r['valid'] for r in summarized) or
                                [r['stdout'] for r in summarized] != [r['stdout'] for r in replay])
                charged = spent + time.monotonic() - start
                self.deadline = None
                metrics = self.coverage(self.state['real_native'], group)
                groups[group] = dict(status='summary_mismatch' if mismatch else 'passed', klee=klee,
                    unique_inputs=len(tests), coverage=metrics, total_charged_seconds=charged,
                    budget_exceeded=charged > cfg['budget_seconds'])
            except (ValueError, RuntimeError, TimeoutError) as exc:
                groups[group] = dict(status='failed', reason=str(exc),
                                    total_charged_seconds=spent + time.monotonic() - start)
            self.deadline = None
        success = all(g['status'] == 'passed' and not g.get('budget_exceeded') for g in groups.values())
        result = dict(status='passed' if success else 'incomplete', commit=self.state['commit'], parent=self.state['parent'],
            target=self.state['target_key'], budget_seconds=cfg['budget_seconds'], groups=groups,
            adopted_summaries=list(replacements), adoption=adoption,
            policy_preparation_seconds=self.state['policy_preparation_seconds'],
            common_setup_seconds=self.state['common_setup_seconds'],
            accounting='Each group charges its final KLEE + real replay. Policy additionally charges AST/diff analysis, real and prefix probes, model requests, validation and policy builds/audit. Common Git checkout and initial real builds, coverage export and report are excluded.',
            limitations=self.state['limitations'])
        result['harness_generation'] = cfg.get('harness_generation')
        result['shared_harness_generation_seconds'] = self.shared_harness_cost()
        if self.shared_harness_cost():
            result['accounting'] += ' Automatic harness context/model/validation cost is shared and charged in full to BOTH groups.'
        receipts = [load(self.out / d['model_directory'] / 'receipt.json')
                    for d in self.state['decisions'] if d.get('model_directory')]
        result['fresh_model_requests'] = sum(bool(r['fresh_request']) for r in receipts)
        result['model_request_failures'] = sum(bool(r.get('failure')) for r in receipts)
        result['dependency_model_requests'] = result['fresh_model_requests']
        generation = cfg.get('harness_generation', {})
        result['harness_model_requests'] = generation.get('model_requests', 0)
        result['fresh_model_requests'] += result['harness_model_requests']
        result['model_request_failures'] += generation.get('model_request_failures', 0)
        save(self.out / 'summary.json', result)
        self.state['stage'] = 'finished'
        self.checkpoint()
        lines = ['# Generic commit experiment', '', f"Status: **{result['status']}**", '',
                 f"Commit: `{result['commit']}`; target: `{result['target']}`", '',
                 '| Group | Status | Real changed lines | Target branch sides | Charged seconds |',
                 '| --- | --- | --- | --- | --- |']
        for name, row in groups.items():
            cov = row.get('coverage', {})
            lines.append(f"| {name} | {row['status']} | {cov.get('changed_lines_hit', '-')}/{cov.get('changed_lines_total', '-')} | {cov.get('target_branch_sides_hit', '-')}/{cov.get('target_branch_sides_total', '-')} | {row['total_charged_seconds']:.3f} |")
        lines += ['', 'Adopted summaries: ' + (', '.join(replacements) or 'none'), '', result['accounting'], '',
                  '## Limits', '', *['- ' + s for s in result['limitations']], '',
                  'Real replay coverage is within the supplied harness; it does not prove application-entry reachability.',
                  'Coverage gains are not guaranteed; rejected summaries retain real implementations.']
        (self.out / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        print('\n'.join(lines[:11]), flush=True)
        return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['run', 'prepare', 'summarize', 'finish'])
    parser.add_argument('--config', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repo')
    parser.add_argument('--commit')
    parser.add_argument('--target')
    parser.add_argument('--auto-harness', action='store_true', help='run only: generate and validate a harness using real model requests')
    args = parser.parse_args()
    if os.name == 'nt' and args.stage != 'summarize':
        parser.error('Use WSL/Linux for compilation and KLEE. summarize also works on Windows.')
    if args.stage in ('prepare', 'run') and not args.config:
        parser.error('--config is required for prepare/run')
    if args.stage in ('prepare', 'run') and args.output.exists():
        parser.error('Use a new --output directory; existing evidence is never overwritten')
    runner = Runner(args.output)
    try:
        if args.stage in ('prepare', 'run'):
            supplied = load(args.config)
            automatic = args.auto_harness or not supplied.get('harness') or supplied.get('harness') == 'auto'
            if automatic:
                if args.stage != 'run':
                    raise ValueError('Use run for automatic harnesses, or harness_auto.py prepare/generate/validate stages')
                from harness_auto import HarnessBuilder
                builder = HarnessBuilder(str(args.output.resolve()) + '.harness')
                builder.prepare(args.config.resolve(), dict(repo=args.repo, commit=args.commit, target=args.target))
                while True:
                    builder.generate()
                    code = builder.validate()
                    if code != 2:
                        break
                if code:
                    raise ValueError('Automatic harness validation failed; experiment not started')
                args.config = builder.out / 'generated-experiment.json'
        if args.stage in ('prepare', 'run'):
            runner.prepare(args.config.resolve(), {} if automatic else dict(repo=args.repo, commit=args.commit, target=args.target))
        if args.stage in ('summarize', 'run'):
            runner.summarize()
        if args.stage in ('finish', 'run'):
            if not runner.finish():
                return 1
    except Exception as exc:
        runner.out.mkdir(parents=True, exist_ok=True)
        save(runner.out / 'failure.json', dict(stage=args.stage, error_type=type(exc).__name__, reason=str(exc)))
        print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
