"""Capture real call-entry states without treating sampled PCs as global contracts."""

import hashlib
import copy
import json
from pathlib import Path
import re
import subprocess
import time


def prompt_context(contract, limit=48000):
    """Keep whole state records; never splice or merge different path formulas."""
    result = {k: v for k, v in contract.items() if k != 'records'}
    result.update(records=[], observed_records=len(contract['records']), omitted_records=[])
    for record in contract['records']:
        record = copy.deepcopy(record)
        for binding in record.get('bindings', []):
            domains = binding.pop('byte_domains', {})
            runs = []
            for index, domain in sorted(domains.items(), key=lambda item: int(item[0])):
                if runs and runs[-1]['last_byte'] + 1 == int(index) and runs[-1]['domain'] == domain:
                    runs[-1]['last_byte'] = int(index)
                else:
                    runs.append(dict(first_byte=int(index), last_byte=int(index), domain=domain))
            if runs:
                binding['byte_domain_runs'] = runs
                binding['captured'] = {k: v for k, v in binding['captured'].items()
                                       if not re.fullmatch(r'byte\[\d+\]\.values(?:_complete)?', k)}
        if len(json.dumps(result)) + len(json.dumps(record)) <= limit:
            result['records'].append(record)
        else:
            result['omitted_records'].append(dict(state_id=record['state_id'],
                sequence=record['sequence'], raw_file=record['raw_file'], sha256=record['sha256'],
                reason='whole record omitted to respect prompt character budget'))
    return result


def capture_body(candidate, stop=True):
    parameters = candidate.get('parameter_declarations', [])
    if not parameters or '...' in candidate.get('signature', ''):
        raise ValueError('entry capture requires named nonvariadic parameters')
    for parameter in parameters:
        if not re.fullmatch(r'[A-Za-z_]\w*', parameter['name']):
            raise ValueError('entry capture requires a named parameter')
        if re.search(r'[()[\]]', parameter['c_type']):
            raise ValueError('complex parameter declarator is not supported by entry capture')
    site = int(candidate['id'])
    types = ', '.join(['unsigned', 'unsigned', *[p['c_type'] for p in parameters]])
    values = ', '.join(['128u', '512u', *[p['name'] for p in parameters]])
    return ('{\nextern unsigned long long oda_online_generic_context_entry_' + str(site) +
            '(' + types + ');\nextern void klee_silent_exit(int) __attribute__((noreturn));\n'
            '(void)oda_online_generic_context_entry_' + str(site) + '(' + values + ');\n' +
            ('klee_silent_exit(0);\n}' if stop else candidate['original_body'][1:]))


def parse_capture(path, candidate, text_limit=32000):
    text = Path(path).read_text(encoding='utf-8')
    if 'constraints (KQuery):\n' not in text:
        raise ValueError('entry capture has no complete constraint section')
    metadata, constraints = text.split('constraints (KQuery):\n', 1)
    def field(name):
        match = re.search(r'^' + re.escape(name) + r': ([^\n]*)$', metadata, re.M)
        return match[1] if match else None
    if field('capture_hook') != 'oda_online_generic_context_entry_' + str(candidate['id']):
        raise ValueError('entry capture belongs to a different candidate')
    if not field('state_id') or not field('export_sequence'):
        raise ValueError('entry capture lacks state/sequence binding')
    parameters = candidate['parameter_declarations']
    matches = list(re.finditer(r'^argument\[(\d+)\]\.([^:\n]+): ', metadata, re.M))
    bindings = [dict(index=i, formal=p['name'], c_type=p['c_type'], captured={})
                for i, p in enumerate(parameters)]
    for i, match in enumerate(matches):
        index = int(match[1])
        if index >= len(bindings):
            raise ValueError('capture/formal arity mismatch')
        end = matches[i + 1].start() if i + 1 < len(matches) else len(metadata)
        value = metadata[match.end():end].strip()
        # The last parameter precedes top-level completeness flags.
        value = re.split(r'\n(?:binding_complete|nested_pointer_capture_complete):', value)[0]
        bindings[index]['captured'][match[2]] = value
    if any('expr' not in b['captured'] for b in bindings):
        raise ValueError('capture omitted formal arguments')
    for binding in bindings:
        domains = {}
        for key, value in binding['captured'].items():
            match = re.fullmatch(r'byte\[(\d+)\]\.values', key)
            if match:
                complete = binding['captured'].get('byte[' + match[1] + '].values_complete') == 'true'
                values = [int(v) for v in value.split(',') if v]
                domains[match[1]] = dict(values=values, complete=complete,
                    ascii=''.join(chr(v) if 32 <= v <= 126 else '\\x%02x' % v for v in values),
                    meaning='exact per-byte projection under this state PC' if complete else
                            'sampled values only; NOT a complete domain')
        if domains:
            binding['byte_domains'] = domains
    aliases = []
    for i, left in enumerate(bindings):
        for right in bindings[i + 1:]:
            a, b = left['captured'], right['captured']
            if a.get('object_id') and a.get('object_id') == b.get('object_id'):
                aliases.append(dict(left=left['formal'], right=right['formal'],
                                    object_id=a['object_id'], left_offset=a.get('offset'),
                                    right_offset=b.get('offset')))
    return dict(state_id=int(field('state_id')), sequence=int(field('export_sequence')),
                checkpoint_origin=int(field('checkpoint_origin') or 0),
                call_site=field('call_site'), candidate_key=candidate['key'],
                bindings=bindings, aliases=aliases,
                direct_memory_complete=field('binding_complete') == 'true',
                nested_memory_complete=(field('nested_pointer_capture_complete') == 'true' and
                    not any(p['c_type'].count('*') > 1 for p in parameters)),
                nested_scope='bounded struct fields only; not a transitive heap snapshot',
                constraints=dict(format='KQuery', complete=len(constraints) <= text_limit,
                    text=constraints if len(constraints) <= text_limit else None,
                    omission=None if len(constraints) <= text_limit else 'constraint text exceeds prompt limit'),
                raw_file=str(path), sha256=hashlib.sha256(text.encode()).hexdigest())


def collect(source, build, candidates, names, directory, klee, clang, klee_root,
            cflags, source_cflags, environment, budget=5, objects=None, libc='klee', stop_at_entry=True):
    """Separate original-prefix probe, stopping each path at its first selected entry.

    Probe states are not performance-group tests or resumable checkpoints. A completed
    probe is not a proof about subsequent calls or unseen caller memory/global state.
    """
    started = time.monotonic()
    directory.mkdir(parents=True)
    captures = directory / 'captures'; captures.mkdir()
    report = dict(status='pending', scope='observed original-prefix states only',
                  entries={}, unsupported={}, max_records=None, stop_at_entry=stop_at_entry,
                  all_calls_covered=False, globals_captured=False,
                  scope_rule='A sampled entry PC is not a universal condition for other calls. '
                             'Derive executable input conditions from source and readable state; '
                             'apply the configured summary-domain policy explicitly. '
                             'Keep the harness unchanged. Incomplete memory remains unknown.')
    def save():
        report['seconds'] = time.monotonic() - started
        (directory / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    def run(label, args, timeout=60, env=None):
        with (directory / (label + '.log')).open('w') as log:
            result = subprocess.run(list(map(str, args)), stdout=log, stderr=subprocess.STDOUT,
                                    timeout=timeout, env=env)
        if result.returncode:
            raise ValueError(label + ': ' + (directory / (label + '.log')).read_text()[-1200:])
    selected = []
    for candidate in candidates:
        try:
            capture_body(candidate,stop=stop_at_entry)
            selected.append(candidate)
        except ValueError as error:
            report['unsupported'][candidate['key']] = str(error)
    if not selected:
        report['status'] = 'unsupported'; save(); return report
    try:
        compiled = []
        for index, name in enumerate(names):
            matches = [c for c in selected if c['file'] == name]
            cached = Path(objects[name]) if objects and name in objects else build / ('baseline-' + str(index) + '.bc')
            if not matches and cached.is_file():
                compiled.append(cached); continue
            original = source / name
            raw = original.read_bytes()
            for candidate in sorted(matches, key=lambda c: c['body_begin'], reverse=True):
                assert raw[candidate['body_begin']:candidate['body_end']].decode() == candidate['original_body']
                raw = raw[:candidate['body_begin']] + capture_body(candidate,stop=stop_at_entry).encode() + raw[candidate['body_end']:]
            path = directory / ('source-' + str(index) + '.c'); path.write_bytes(raw)
            bitcode = directory / (str(index) + '.bc')
            flags = (source_cflags or {}).get(name, cflags)
            run('compile-' + str(index), [clang, '-std=c11', '-O0', '-g', '-emit-llvm',
                '-I' + str(Path(__file__).resolve().parents[2] / 'include'),
                '-I' + str(klee_root / 'include'), '-iquote', original.parent,
                *flags, '-c', path, '-o', bitcode])
            compiled.append(bitcode)
        run('link', ['llvm-link-13', *compiled, '-o', directory / 'linked.bc'])
        run('opt', ['opt-13', '-internalize', '-internalize-public-api-list=main', '-globaldce',
                    directory / 'linked.bc', '-o', directory / 'probe.bc'])
        env = dict(environment, ODA_ENTRY_CONTEXT_DIR=str(captures))
        env.pop('ODA_ONLINE_CONTEXT', None)
        args = [klee, '--oda-online-generic-abi', '--libc=' + libc, '--external-calls=concrete',
                '--max-memory=2000', '--max-time=' + str(max(1, int(budget))) + 's',
                '--max-solver-time=2s', '--output-dir=' + str(directory / 'klee'), directory / 'probe.bc']
        report['command'] = list(map(str, args))
        run('probe', args, timeout=budget + 10, env=env)
        log = (directory / 'probe.log').read_text(errors='replace')
        report['budget_exhausted'] = 'HaltTimer' in log or 'halting execution' in log
        report['record_limit_reached'] = (captures / 'TRUNCATED').exists()
        report['errors'] = [p.name for p in (directory / 'klee').glob('*.err')]
        report['error_details'] = {p.name: p.read_text(errors='replace')[:3000]
                                  for p in (directory / 'klee').glob('*.err')}
        report['status'] = 'no_entry_export'
    except (ValueError, OSError, AssertionError, subprocess.TimeoutExpired) as error:
        report.update(status='unavailable', reason=str(error))
    # Probe termination failure does not erase already written observations.
    # Retain partial/unknown memory flags and never treat samples as a full domain.
    report['record_limit_reached'] = (captures/'TRUNCATED').exists()
    for path in sorted(captures.glob('entry-*.txt')):
        try:
            header=path.read_text().splitlines()[0]
            for candidate in selected:
                if header=='capture_hook: oda_online_generic_context_entry_'+str(candidate['id']):
                    entry=parse_capture(path,candidate)
                    report['entries'].setdefault(candidate['key'],[]).append(entry)
                    break
        except (ValueError,KeyError,IndexError,OSError) as error:
            report.setdefault('capture_errors',[]).append(dict(file=str(path),reason=str(error)))
    if report['entries']:
        report['status']='partial_capture' if report.get('reason') else 'captured'
    save()
    for candidate in candidates:
        if candidate['key'] in report['entries']:
            candidate['entry_contract'] = dict(scope=report['scope'],
                scope_rule=report['scope_rule'], all_calls_covered=False,
                globals_captured=False, records=report['entries'][candidate['key']],
                collection_status=report['status'], budget_exhausted=report.get('budget_exhausted'),
                record_limit_reached=report.get('record_limit_reached'))
    return report
