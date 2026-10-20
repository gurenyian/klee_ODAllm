"""Reproducible one-commit experiment. Run with Python 3 inside local WSL."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import tarfile
import time

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'evidence/fullflow-20261015'
WORK = Path('/home/codexklee/libgit2-fullflow-20261015')
KLEE = '/snap/bin/klee'
KROOT = Path('/snap/klee/current/usr/local')
SHAS = {'fix': '1e9bbdc068642beb7cecd780d4c58e9571a0d787',
        'parent': '95ff8c2baceb270469657663ded9934d5faf5627'}
HASHES = {'fix': 'd836c4043b20f3377d9d967f0d476903ff2b66a9d74ce71b2670b67048373113',
          'parent': 'c35e4244b50a398dbdc1fb6e550b99de17fada4dc46b829d322827279874096a'}

def save(name, data):
    (OUT / name).write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')

def run(args, name, cwd=None, env=None, check=True, timeout=600, separate_stderr=False):
    start = time.monotonic()
    p = subprocess.run([str(x) for x in args], cwd=cwd, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE if separate_stderr else subprocess.STDOUT, timeout=timeout)
    (OUT / (name + '.log')).write_bytes(p.stdout)
    if separate_stderr:
        (OUT / (name + '-stderr.log')).write_bytes(p.stderr)
    with (OUT / 'commands.jsonl').open('a') as f:
        f.write(json.dumps({'command': [str(x) for x in args], 'cwd': str(cwd or Path.cwd()),
                           'exit_code': p.returncode, 'seconds': time.monotonic()-start,
                           'log': name+'.log'})+'\n')
    print(name, p.returncode, round(time.monotonic()-start, 2), flush=True)
    if check and p.returncode:
        raise RuntimeError(name + ': ' + p.stdout.decode(errors='replace')[-2500:])
    return p

def nodes(node):
    yield node
    for child in node.get('inner', []):
        yield from nodes(child)

def json_stream(text):
    # Clang 13 prefixes each filtered JSON object with a 'Dumping NAME:' line.
    text = re.sub(r'(?m)^Dumping [^\n]*:\n', '', text)
    decoder = json.JSONDecoder()
    while text.strip():
        text = text.lstrip()
        obj, end = decoder.raw_decode(text)
        yield obj
        text = text[end:]

def flags(label, suffix):
    entries = json.loads((WORK / ('build-'+label) / 'compile_commands.json').read_text())
    entry = next(e for e in entries if e['file'].endswith(suffix))
    parts = shlex.split(entry['command'])[1:]
    result = []
    skip = False
    for p in parts:
        if skip:
            skip = False
            continue
        if p == '-o':
            skip = True
        elif p not in ('-c', entry['file']) and not p.startswith('-O'):
            result.append(p)
    return result, Path(entry['file']), entry['directory']

def ast_function(label, suffix, name):
    opts, source, cwd = flags(label, suffix)
    p = run(['clang-13', *opts, '-fsyntax-only', '-Xclang', '-ast-dump=json',
             '-Xclang', '-ast-dump-filter', '-Xclang', name, source], label+'-ast-'+name, cwd, separate_stderr=True)
    objs = list(json_stream(p.stdout.decode()))
    definitions = [o for o in objs if o.get('name') == name and
                   any(c.get('kind') == 'CompoundStmt' for c in o.get('inner', []))]
    if len(definitions) != 1:
        raise RuntimeError('Expected one definition: '+name)
    definition = definitions[0]
    raw = source.read_bytes()
    start = definition['range']['begin']['offset']
    end = definition['range']['end']
    body = raw[start:end['offset']+end['tokLen']].decode()
    (OUT / (label+'-'+name+'.c')).write_text(body+'\n')
    calls = []
    for n in nodes(definition):
        if n.get('kind') != 'CallExpr':
            continue
        refs = [x['referencedDecl'] for x in nodes(n['inner'][0]) if 'referencedDecl' in x]
        refs = [x for x in refs if x.get('kind') == 'FunctionDecl']
        loc = n['range']['begin']
        expansion = loc.get('expansionLoc', loc)
        offset = expansion.get('offset')
        token = re.match(rb'\w+', raw[offset:]).group().decode() if offset is not None else None
        calls.append({'callee': refs[0]['name'] if len(refs)==1 else None,
                      'type': refs[0].get('type') if len(refs)==1 else None,
                      'source_token': token, 'macro_expansion': 'expansionLoc' in loc,
                      'line': raw[:offset].count(b'\n')+1 if offset is not None else None,
                      'location': loc, 'resolved': len(refs)==1})
    return {'function': name, 'source': str(source), 'calls': calls,
            'sha256': hashlib.sha256(body.encode()).hexdigest()}

def prepare():
    OUT.mkdir(exist_ok=True, parents=True)
    WORK.mkdir(exist_ok=True, parents=True)
    manifest = {}
    for label, sha in SHAS.items():
        archive = ROOT / 'upstream' / (label+'.tar.gz')
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert digest == HASHES[label], (label, digest)
        dest = WORK / ('source-'+label)
        if not (dest / '.extracted-sha').exists():
            dest.mkdir(exist_ok=True)
            with tarfile.open(archive) as t:
                members = t.getmembers()
                assert all(m.name.split('/')[0] == 'libgit2-'+sha for m in members)
                for m in members:
                    parts = Path(m.name).parts[1:]
                    if not parts:
                        continue
                    if '..' in parts or m.name.startswith('/'):
                        raise RuntimeError('Unexpected archive member '+m.name)
                    m.name = str(Path(*parts))
                    if m.islnk():
                        raise RuntimeError('Unexpected hard link '+m.name)
                    if m.issym():
                        target = (dest / m.name).parent / m.linkname
                        if not target.resolve().is_relative_to(dest.resolve()):
                            raise RuntimeError('Symlink escapes source directory '+m.name)
                    t.extract(m, dest)
            (dest / '.extracted-sha').write_text(sha+'\n')
        manifest[label] = {'sha': sha, 'archive_sha256': digest, 'source': str(dest)}
        build = WORK / ('build-'+label)
        run(['cmake', '-S', dest, '-B', build, '-DBUILD_TESTS=ON', '-DBUILD_CLI=OFF',
             '-DBUILD_EXAMPLES=OFF', '-DUSE_SSH=OFF', '-DUSE_HTTPS=OFF', '-DUSE_AUTH_NTLM=OFF',
             '-DCMAKE_BUILD_TYPE=Debug', '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON',
             '-DCMAKE_C_COMPILER=clang-13'], label+'-configure')
        shutil.copyfile(build/'compile_commands.json', OUT/(label+'-compile_commands.json'))
        inventory = [ast_function(label, '/src/libgit2/config.c', 'git_config_parse_int64'),
                     ast_function(label, '/src/util/util.c', 'git__strntol64')]
        save(label+'-dependencies.json', inventory)
        run(['cmake', '--build', build, '--target', 'libgit2_tests', 'libgit2package', '-j', '4'],
            label+'-build')
    save('source-manifest.json', manifest)
    run(['clang-13', '--version'], 'clang-version')
    run([KLEE, '--version'], 'klee-version')

def analyze():
    inventory = {}
    for label in SHAS:
        data = json.loads((OUT/(label+'-dependencies.json')).read_text())
        assert all(c['resolved'] for f in data for c in f['calls'])
        inventory[label] = data
    error = ast_function('fix', '/src/util/errors.c', 'git_error_set')
    save('diagnostic-boundary.json', error)
    # Declaration provenance is queried with the same compilation database.
    opts, source, cwd = flags('fix', '/src/libgit2/config.c')
    p = run(['clang-13', *opts, '-fsyntax-only', '-Xclang', '-ast-dump=json',
             '-Xclang', '-ast-dump-filter', '-Xclang', 'strlen', source],
            'strlen-declaration', cwd, separate_stderr=True)
    declarations = [o for o in json_stream(p.stdout.decode()) if o.get('name') == 'strlen']
    save('strlen-declaration.json', declarations)
    decisions = [
        {'name': 'strlen', 'origin': 'C library; see strlen-declaration.json', 'action': 'real',
         'reason': 'Input length affects parsing; KLEE uclibc provides implementation.'},
        {'name': 'git__multiply_int64_overflow', 'origin': 'integer.h macro -> __builtin_mul_overflow',
         'action': 'original_macro', 'reason': 'Preserve exact overflow check; no LLM replacement.'},
        {'name': 'git__add_int64_overflow', 'origin': 'integer.h macro -> __builtin_add_overflow',
         'action': 'original_macro', 'reason': 'Transitive parser dependency; preserve original intrinsic.'},
        {'name': 'git__isspace', 'origin': 'ctype_compat.h macro -> libc __ctype_b_loc on this build',
         'action': 'original_macro', 'reason': 'Preserve libc character classification through uclibc.'},
        {'name': 'git_error_set', 'origin': 'src/util/errors.c', 'action': 'llm_noop',
         'reason': 'Only error text/thread-local diagnostic state is omitted. Target/harness does not read it.',
         'observed': ['target return status', 'out only on successful parse']},
        {'name': 'git__strntol64', 'origin': 'src/util/util.c', 'action': 'real_baseline_first',
         'observed': ['return status', 'parsed number', 'endptr'],
         'reason': 'Run exact upstream body before deciding whether a parser summary is needed.'}]
    save('dependency-decisions.json', decisions)
    upstream = WORK/'source-fix/tests/libgit2/config/read.c'
    text = upstream.read_text()
    begin = text.index('void test_config_read__number_suffix_overflow(void)')
    (OUT/'upstream-regression.c').write_text(text[begin:]+ '\n')

def compile_harness(label, variant):
    opts, _, cwd = flags(label, '/src/util/util.c')
    path = OUT/(label+'-'+variant+'.c')
    run(['clang-13', *opts, '-fno-builtin', '-I'+str(KROOT/'include'),
         '-emit-llvm', '-c', '-g', '-O0', '-Xclang', '-disable-O0-optnone', path,
         '-o', path.with_suffix('.bc')], label+'-'+variant+'-compile', cwd)
    missing = run(['llvm-nm-13', '--undefined-only', path.with_suffix('.bc')],
                  label+'-'+variant+'-undefined')
    names = {line.split()[-1] for line in missing.stdout.decode().splitlines() if line.strip()}
    allowed = {'__assert_fail', '__ctype_b_loc', 'strlen', 'klee_assume', 'klee_make_symbolic'}
    assert names <= allowed, 'Unmodeled dependency: '+str(names-allowed)
    run([KLEE, '--libc=uclibc', '--max-time=60s', '--max-memory=2048',
         '--output-dir='+str(OUT/(label+'-'+variant+'-klee')), path.with_suffix('.bc')],
        label+'-'+variant+'-klee', timeout=100, check=False)

def baseline():
    stub = json.loads((OUT/'diagnostic_summary.json').read_text())['stub_code']
    (OUT/'diagnostic_summary.c').write_text(stub+'\n')
    main = (OUT/'main.c').read_text()
    for label in SHAS:
        prelude = '#include "util.h"\n#include <klee/klee.h>\n'
        parser = (OUT/(label+'-git__strntol64.c')).read_text()
        target = (OUT/(label+'-git_config_parse_int64.c')).read_text()
        (OUT/(label+'-real.c')).write_text('\n'.join([prelude, stub, parser, target, main]))
        compile_harness(label, 'real')

def clar_original():
    for label in SHAS:
        build = WORK/('build-'+label)
        run([build/'libgit2_tests', '-sconfig::read', '-t'], label+'-clar-original', build,
            check=False)

def summarized():
    data = json.loads((OUT/'parser_summary.json').read_text())
    model = data['stub_code']
    assert 'klee_assume' not in model and 'klee_make_symbolic' not in model
    (OUT/'parser_summary.c').write_text(model+'\n')
    stub = (OUT/'diagnostic_summary.c').read_text()
    main = (OUT/'main.c').read_text()
    real = (OUT/'fix-git__strntol64.c').read_text()
    assert real == (OUT/'parent-git__strntol64.c').read_text()
    prelude = '#include "util.h"\n#include <klee/klee.h>\n'
    proof_main = main[:main.index('    uint64_t val')] + '''
    int64_t a=0, b=0;
    const char *ea=0, *eb=0;
    int ra = real_strntol64(&a, input, strlen(input), &ea, 0);
    int rb = git__strntol64(&b, input, strlen(input), &eb, 0);
    klee_assert(ra == rb);
    klee_assert(a == b);
    klee_assert(ea == eb);
    klee_assert(ra == 0);
    klee_assert(ea == input+10);
    return 0;
}
'''
    original = real.replace('git__strntol64(', 'real_strntol64(', 1)
    (OUT/'fix-equivalence.c').write_text('\n'.join([prelude, stub, original, model, proof_main]))
    compile_harness('fix', 'equivalence')
    proofdir = OUT/'fix-equivalence-klee'
    prooflog = (OUT/'fix-equivalence-klee.log').read_text()
    assert not list(proofdir.glob('*.err'))
    assert 'partially completed paths = 0' in prooflog and 'HaltTimer' not in prooflog
    for label in SHAS:
        target = (OUT/(label+'-git_config_parse_int64.c')).read_text()
        (OUT/(label+'-summary.c')).write_text('\n'.join([prelude, stub, model, target, main]))
        compile_harness(label, 'summary')

def read_ktest(path):
    raw = path.read_bytes()
    assert raw[:5] in (b'KTEST', b'BOUT\n')
    pos = 5
    def uint():
        nonlocal pos
        n = struct.unpack('>I', raw[pos:pos+4])[0]
        pos += 4
        return n
    def blob():
        nonlocal pos
        n = uint()
        b = raw[pos:pos+n]
        pos += n
        return b
    version = uint()
    for _ in range(uint()):
        blob()
    if version >= 2:
        uint(); uint()
    objects = {blob().decode(): blob() for _ in range(uint())}
    assert pos == len(raw)
    return objects

def boundary():
    main = (OUT/'boundary_main.c').read_text()
    for label in SHAS:
        original = (OUT/(label+'-summary.c')).read_text()
        original_main = (OUT/'main.c').read_text()
        assert original.endswith(original_main)
        (OUT/(label+'-boundary.c')).write_text(original[:-len(original_main)]+main)
        compile_harness(label, 'boundary')

def export_cases():
    cases = []
    for label in SHAS:
        for variant in ('real', 'summary', 'boundary'):
            for path in sorted((OUT/(label+'-'+variant+'-klee')).glob('*.ktest')):
                objects = read_ktest(path)
                value = objects['input']
                assert len(value)==12 and re.fullmatch(rb'[1-9][0-9]{9}[Gg]\x00', value)
                text = value[:-1].decode('ascii')
                number = int(text[:10])
                product = number * (1024**3)
                valid = product <= (2**63-1)
                cases.append({'source': label+'-'+variant, 'ktest': str(path.relative_to(OUT)),
                              'input': text, 'bytes_hex': value.hex(), 'prefix': number,
                              'mathematical_product': str(product), 'expect': 'success' if valid else 'error',
                              'expected_out': str(product) if valid else None,
                              'failed_out_is_observed': False,
                              'klee_errors': [p.name for p in path.parent.glob(path.stem+'.*.err')]})
    save('testcases.json', cases)
    return cases

def replay():
    cases = export_cases()
    main = (OUT/'main.c').read_text()
    native = '#include <git2.h>\n#include <stdint.h>\n#include <limits.h>\n#include <klee/klee.h>\n'+main
    (OUT/'native_main.c').write_text(native)
    inspector = '''#include <git2.h>
#include <stdint.h>
#include <inttypes.h>
#include <stdio.h>
int main(int argc, char **argv) {
    if(argc != 2) return 2;
    int64_t out=0;
    int ret=git_config_parse_int64(&out, argv[1]);
    printf("{\\"ret\\":%d,\\"out\\":\\"%" PRId64 "\\"}\\n",ret,out);
    return 0;
}
'''
    (OUT/'native_inspect.c').write_text(inspector)
    build = WORK/'build-fix'
    inc = WORK/'source-fix/include'
    for source, binary, runtest in [('native_main.c', 'native_replay', True),
                                    ('native_inspect.c', 'native_inspect', False)]:
        cmd = ['clang-13', '-I'+str(inc), '-I'+str(KROOT/'include'), OUT/source,
               '-L'+str(build), '-lgit2', '-o', OUT/binary]
        if runtest:
            cmd += ['-L'+str(KROOT/'lib'), '-lkleeRuntest']
        run(cmd, binary+'-compile')
    results = []
    for idx, case in enumerate(cases):
        for label in SHAS:
            env = dict(os.environ, LD_LIBRARY_PATH=str(WORK/('build-'+label))+':'+str(KROOT/'lib'),
                       KTEST_FILE=str(OUT/case['ktest']))
            actual = run([OUT/'native_inspect', case['input']], f'inspect-{idx:03d}-{label}', env=env)
            observed = json.loads(actual.stdout.decode())
            p = run([OUT/'native_replay'], f'replay-{idx:03d}-{label}', env=env, check=False)
            conforms = (observed['ret']==0 and observed['out']==case['expected_out']) if case['expect']=='success' else observed['ret']!=0
            assert conforms == (p.returncode==0)
            results.append({'case':idx, 'library':label, 'input':case['input'], **observed,
                            'expected':case['expect'], 'expected_out':case['expected_out'],
                            'conforms':conforms, 'replay_exit':p.returncode})
    save('native-results.json', results)
    assert all(r['conforms'] for r in results if r['library']=='fix')
    assert any(not r['conforms'] for r in results if r['library']=='parent')

def clar_generated():
    cases = json.loads((OUT/'testcases.json').read_text())
    unique = {c['input']: c for c in cases}
    lines = ['#include "clar_libgit2.h"', '#include <stdint.h>']
    for idx, (text, case) in enumerate(sorted(unique.items())):
        lines += [f'void test_config_klee_generated__case_{idx:03d}(void) {{', 'int64_t out=0;',
                  f'int ret=git_config_parse_int64(&out, "{text}");']
        if case['expect']=='error':
            lines += ['cl_must_fail(ret);']
        else:
            lines += ['cl_git_pass(ret);', f'cl_assert_equal_i(out, INT64_C({case["expected_out"]}));']
        lines += ['}']
    generated = '\n'.join(lines)+'\n'
    (OUT/'clar-generated.c').write_text(generated)
    regression = '#include "clar_libgit2.h"\n'+(OUT/'upstream-regression.c').read_text().replace(
        'test_config_read__number_suffix_overflow','test_config_klee_regression__number_suffix_overflow')
    (OUT/'clar-regression.c').write_text(regression)
    for label in SHAS:
        source = WORK/('source-'+label)
        build = WORK/('build-'+label)
        (source/'tests/libgit2/config/klee_generated.c').write_text(generated)
        (source/'tests/libgit2/config/klee_regression.c').write_text(regression)
        run(['cmake', '-S', source, '-B', build], label+'-clar-reconfigure')
        run(['cmake', '--build', build, '--target', 'libgit2_tests', '-j', '4'], label+'-clar-build')
        gen = run([build/'libgit2_tests', '-sconfig::klee::generated', '-t'], label+'-clar-generated', build, check=False)
        reg = run([build/'libgit2_tests', '-sconfig::klee::regression', '-t'], label+'-clar-regression', build, check=False)
        if label=='fix':
            assert gen.returncode==0 and reg.returncode==0
        else:
            assert gen.returncode!=0 and reg.returncode!=0
    save('clar-integration.json', {'unique_cases':len(unique), 'framework':'unmodified upstream Clar',
        'new_test_files':['tests/libgit2/config/klee_generated.c','tests/libgit2/config/klee_regression.c'],
        'upstream_regression_transplanted_to_parent':True,
        'target_source_changed':False, 'oracle':'Python arbitrary-precision integer and generated C __int128 oracle'})

def verify():
    """Check the complete evidence chain; KLEE's process exit alone is insufficient."""
    commands = [json.loads(line) for line in (OUT/'commands.jsonl').read_text().splitlines()]
    latest = {c['log']: c for c in commands}
    summary = {'klee': {}, 'clar': {}, 'source_audit': {}}
    for label, sha in SHAS.items():
        archive = ROOT/'upstream'/(label+'.tar.gz')
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == HASHES[label]
        files = ['src/libgit2/config.c', 'src/util/util.c', 'src/util/errors.c',
                 'src/util/integer.h', 'src/util/ctype_compat.h', 'deps/clar/clar.h']
        with tarfile.open(archive) as t:
            for name in files:
                original = t.extractfile('libgit2-'+sha+'/'+name).read()
                current = (WORK/('source-'+label)/name).read_bytes()
                assert current == original, (label, name)
        summary['source_audit'][label] = {'sha': sha, 'unchanged_files': files}
        inventory = json.loads((OUT/(label+'-dependencies.json')).read_text())
        assert all(c['resolved'] for f in inventory for c in f['calls'])
    for name in ['fix-real', 'parent-real', 'fix-summary', 'parent-summary',
                 'fix-equivalence', 'fix-boundary', 'parent-boundary']:
        log = (OUT/(name+'-klee.log')).read_text()
        directory = OUT/(name+'-klee')
        errors = sorted(directory.glob('*.err'))
        completed = int(re.search(r'done: completed paths = (\d+)', log)[1])
        partial = int(re.search(r'done: partially completed paths = (\d+)', log)[1])
        tests = int(re.search(r'done: generated tests = (\d+)', log)[1])
        assert tests == len(list(directory.glob('*.ktest'))) and tests > 0
        assert 'HaltTimer' not in log and 'halting execution' not in log.lower()
        assert latest[name+'-klee.log']['exit_code'] == 0
        if name.startswith('fix'):
            assert not errors and partial == 0
        else:
            assert errors and partial > 0
            assert all(p.name.endswith('.assert.err') and 'ret != 0' in p.read_text() for p in errors)
        summary['klee'][name] = {'completed': completed, 'partial': partial, 'tests': tests,
            'errors': len(errors), 'seconds': latest[name+'-klee.log']['seconds']}
    main = (OUT/'main.c').read_text()
    boundary_main = (OUT/'boundary_main.c').read_text()
    assert re.findall(r'klee_assume\([^;]+;', main) == re.findall(r'klee_assume\([^;]+;', boundary_main)
    cases = json.loads((OUT/'testcases.json').read_text())
    results = json.loads((OUT/'native-results.json').read_text())
    unique = {c['input']: c for c in cases}
    assert {'8589934591G', '8589934592G'} <= set(unique)
    assert len(results) == 2*len(cases)
    for idx, case in enumerate(cases):
        raw = read_ktest(OUT/case['ktest'])['input']
        assert raw.hex() == case['bytes_hex'] and raw[:-1].decode() == case['input']
        product = int(case['input'][:-1]) * 1024**3
        valid = product <= 2**63-1
        assert str(product) == case['mathematical_product']
        assert case['expect'] == ('success' if valid else 'error')
        assert case['expected_out'] == (str(product) if valid else None)
        rows = [r for r in results if r['case'] == idx]
        assert {r['library'] for r in rows} == set(SHAS)
        for row in rows:
            label = row['library']
            actual = json.loads((OUT/f'inspect-{idx:03d}-{label}.log').read_text())
            assert all(row[k] == actual[k] for k in ['ret', 'out'])
            conforms = actual['ret'] == 0 and actual['out'] == str(product) if valid else actual['ret'] != 0
            assert row['conforms'] == conforms
            assert row['replay_exit'] == latest[f'replay-{idx:03d}-{label}.log']['exit_code']
            assert conforms == (row['replay_exit'] == 0)
            if not conforms:
                assert 'ret != 0' in (OUT/f'replay-{idx:03d}-{label}.log').read_text()
    assert all(r['conforms'] for r in results if r['library'] == 'fix')
    assert any(not r['conforms'] for r in results if r['library'] == 'parent')
    for label in SHAS:
        for suite in ['original', 'generated', 'regression']:
            logname = label+'-clar-'+suite+'.log'
            log = (OUT/logname).read_text()
            total = int(re.search(r'^1\.\.(\d+)$', log, re.M)[1])
            passed = len(re.findall(r'^ok \d+ - ', log, re.M))
            failed = len(re.findall(r'^not ok \d+ - ', log, re.M))
            assert total == passed+failed and '# SKIP' not in log.upper()
            if suite == 'original' or label == 'fix':
                assert failed == 0 and latest[logname]['exit_code'] == 0
            else:
                assert failed > 0 and latest[logname]['exit_code'] != 0
            if suite == 'generated':
                assert total == len(unique)
            summary['clar'][label+'-'+suite] = {'total': total, 'passed': passed, 'failed': failed}
    summary['ktests'] = len(cases)
    summary['unique_inputs'] = len(unique)
    summary['native'] = {label: {'total': len(cases),
        'passed': sum(r['conforms'] for r in results if r['library'] == label)} for label in SHAS}
    table = ['# 本轮 KTest 输入与真实库输出', '',
             '同一输入可能来自多个 KTest；失败时 out 不属于有效输出，不作正确性比较。', '',
             '| 输入 | 数学乘积 | 预期 | fix ret / 有效 out | parent ret / out |',
             '| --- | --- | --- | --- | --- |']
    for text, case in sorted(unique.items()):
        observed = {r['library']: r for r in results if r['input'] == text}
        fix, parent = observed['fix'], observed['parent']
        fixout = fix['out'] if fix['ret'] == 0 else '不观察'
        parentout = parent['out'] if parent['ret'] == 0 else '不观察'
        table.append(f'| `{text}` | {case["mathematical_product"]} | {case["expect"]} | '
                     f'{fix["ret"]} / {fixout} | {parent["ret"]} / {parentout} |')
    (OUT/'testcases.md').write_text('\n'.join(table)+'\n')
    save('verification.json', summary)
    print(json.dumps(summary, indent=2))

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['prepare', 'analyze', 'baseline', 'clar_original',
                                        'summarized', 'boundary', 'replay', 'clar_generated', 'verify'])
    args = parser.parse_args()
    globals()[args.stage]()
