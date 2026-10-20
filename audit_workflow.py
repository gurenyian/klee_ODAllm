"""Read back offline workflow evidence without rerunning KLEE or the model."""
import argparse
import json
from pathlib import Path
import re

import fullflow
import workflow


def audit(out):
    context = workflow.check_binding(out)
    candidate = workflow.read(out/'candidate.json')
    generation = workflow.read(out/'generation.json')
    validation = workflow.read(out/'validation.json')
    if generation['candidate_sha256'] != workflow.digest(candidate):
        raise ValueError('Candidate fingerprint mismatch')
    if validation['context_sha256'] != workflow.digest(context):
        raise ValueError('Validation context mismatch')
    if validation['decision']['selected'] != 'validated_parser_summary':
        raise ValueError('This audit requires a successful candidate comparison; inspect fallback separately')
    code = workflow.lower(candidate, context)
    if (out/'parser_summary.c').read_text() != code+'\n':
        raise ValueError('Generated C does not match the typed relations')
    prooflog = (out/'fix-equivalence-klee.log').read_text()
    proofdir = out/'fix-equivalence-klee'
    if list(proofdir.glob('*.err')) or 'partially completed paths = 0' not in prooflog:
        raise ValueError('Equivalence check did not finish without errors')
    if 'HaltTimer' in prooflog or 'halting execution' in prooflog.lower():
        raise ValueError('Equivalence check was interrupted')
    cases = workflow.read(out/'testcases.json')
    results = workflow.read(out/'native-results.json')
    if len(results) != 2*len(cases):
        raise ValueError('Incomplete native replay table')
    commands = [json.loads(line) for line in (out/'commands.jsonl').read_text().splitlines()]
    latest = {c['log']: c for c in commands}
    for idx, case in enumerate(cases):
        raw = fullflow.read_ktest(out/case['ktest'])['input']
        if not re.fullmatch(rb'[1-9][0-9]{9}[Gg]\x00', raw) or raw.hex() != case['bytes_hex']:
            raise ValueError('KTest bytes/domain mismatch')
        if raw[:-1].decode() != case['input']:
            raise ValueError('KTest string mismatch')
        product = int(case['input'][:-1]) * 1024**3
        valid = product <= 2**63-1
        if (case['mathematical_product'] != str(product)
                or case['expected_out'] != (str(product) if valid else None)
                or case['expect'] != ('success' if valid else 'error')):
            raise ValueError('Independent arithmetic expectation mismatch')
        rows = [r for r in results if r['case'] == idx]
        if len(rows) != 2 or {r['library'] for r in rows} != set(fullflow.SHAS):
            raise ValueError('Missing library replay')
        for row in rows:
            label = row['library']
            observed = workflow.read(out/f'inspect-{idx:03d}-{label}.log')
            conforms = observed['ret'] == 0 and observed['out'] == str(product) if valid else observed['ret'] != 0
            exit_code = latest[f'replay-{idx:03d}-{label}.log']['exit_code']
            if row['input'] != case['input'] or any(row[k] != observed[k] for k in ['ret', 'out']):
                raise ValueError('Native observation mismatch')
            if row['conforms'] != conforms or (exit_code == 0) != conforms or row['replay_exit'] != exit_code:
                raise ValueError('Native replay exit/oracle mismatch')
    if not all(r['conforms'] for r in results if r['library'] == 'fix'):
        raise ValueError('Fixed library violates the oracle')
    if not any(not r['conforms'] for r in results if r['library'] == 'parent'):
        raise ValueError('No reproduced parent counterexample')
    for name, stats in validation['klee'].items():
        directory = out/(name+'-klee')
        log = (out/(name+'-klee.log')).read_text()
        if stats['tests'] != len(list(directory.glob('*.ktest'))):
            raise ValueError('KLEE test count mismatch')
        for field, pattern in [('completed', 'completed paths'), ('partial', 'partially completed paths'), ('tests', 'generated tests')]:
            match = re.search(r'done: '+pattern+r' = (\d+)', log)
            if not match or int(match[1]) != stats[field]:
                raise ValueError('KLEE completion statistics mismatch')
        errors = list(directory.glob('*.err'))
        if 'HaltTimer' in log or 'halting execution' in log.lower():
            raise ValueError('KLEE target exploration was interrupted')
        if name.startswith('fix') and (errors or stats['partial'] != 0):
            raise ValueError('Unexpected fixed-version error or partial path')
        if name.startswith('parent') and (not errors or any(
                not p.name.endswith('.assert.err') or 'ret != 0' not in p.read_text() for p in errors)):
            raise ValueError('Unexpected parent-version error type')
        if latest[name+'-klee.log']['exit_code'] != 0:
            raise ValueError('KLEE process failure')
    if latest['fix-equivalence-klee.log']['exit_code'] != 0:
        raise ValueError('Equivalence process failed')
    preserved = workflow.read(workflow.ROOT/'evidence/workflow-review-20261015/preserved-baseline.json')
    for item in preserved:
        if workflow.digest((workflow.HISTORY/item['path']).read_bytes()) != item['sha256']:
            raise ValueError('Historical baseline changed: '+item['path'])
    table = ['# 新流程 KTest 与真实库结果', '',
        '| 输入 | 数学乘积 | 预期 | fix 返回值/有效输出 | parent 返回值/输出 |',
        '| --- | --- | --- | --- | --- |']
    for text in sorted({c['input'] for c in cases}):
        case = next(c for c in cases if c['input'] == text)
        observations = {r['library']: r for r in results if r['input'] == text}
        fixed, parent = observations['fix'], observations['parent']
        table.append(f'| `{text}` | {case["mathematical_product"]} | {case["expect"]} | '
            f'{fixed["ret"]} / {fixed["out"] if fixed["ret"] == 0 else "不观察"} | '
            f'{parent["ret"]} / {parent["out"] if parent["ret"] == 0 else "不观察"} |')
    (out/'testcases.md').write_text('\n'.join(table)+'\n', encoding='utf-8')
    costs = {name: round(c['seconds'], 3) for name, c in latest.items()
             if re.fullmatch(r'(fix|parent)-(real|summary|equivalence|boundary)-klee.log', name)}
    costs.update(model_generation_seconds=round(generation['seconds'], 3),
        validation_and_execution_wall_seconds=round(validation['validation_and_execution_seconds'], 3),
        note='KLEE entries are components of execution wall time; do not add them twice. '
             'Preparation, abandoned first request and network diagnosis are excluded.')
    workflow.write(out, 'costs.json', costs)
    receipt = {'audit': 'passed', 'candidate_sha256': workflow.digest(candidate),
        'context_sha256': workflow.digest(context), 'historical_files_unchanged': len(preserved),
        'ktests': len(cases), 'unique_inputs': len({c['input'] for c in cases}),
        'native': validation['native'], 'clar_executed': validation['clar_executed'],
        'proof_observations': context['observations'], 'online_support': False}
    workflow.write(out, 'audit.json', receipt)
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=workflow.DEFAULT_OUT)
    audit(parser.parse_args().out.resolve())
