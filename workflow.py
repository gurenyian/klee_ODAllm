"""One-commit offline summary experiment with explicit context and typed relations.

This does not access a live KLEE ExecutionState. Existing fullflow.py evidence
is a historical baseline; every new run uses a separate output directory.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tarfile
import time

import fullflow as experiment
import pilot

ROOT = Path(__file__).resolve().parent
HISTORY = ROOT / 'evidence/fullflow-20261015'
DEFAULT_OUT = ROOT / 'evidence/workflow-v2-20261015-r2'
DOMAIN = {'base': 0, 'nptr_len': 11, 'digits': 10, 'first_digit_min': 49,
          'digit_min': 48, 'digit_max': 57, 'suffix_bytes': [71, 103], 'nul_index': 11,
          'result_pointer': 'valid_nonaliasing_local',
          'endptr_pointer': 'valid_nonaliasing_local'}


def digest(value):
    raw = value if isinstance(value, bytes) else json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(out, name, value):
    (out/name).write_text(json.dumps(value, indent=2, ensure_ascii=False)+'\n', encoding='utf-8')


def definition(out, label, name):
    objects = experiment.json_stream((out/(label+'-ast-'+name+'.log')).read_text())
    return next(o for o in objects if o.get('name') == name and
                any(n.get('kind') == 'CompoundStmt' for n in o.get('inner', [])))


def source_text(node, raw):
    extent = node.get('range', {})
    begin, end = extent.get('begin', {}), extent.get('end', {})
    if 'offset' not in begin or 'offset' not in end:
        return None  # Macro/header locations require separate provenance.
    return raw[begin['offset']:end['offset']+end.get('tokLen', 0)].decode()


def driver_check(main):
    expected = ["(input[0] >= '1') & (input[0] <= '9')"]
    expected += [f"(input[{i}] >= '0') & (input[{i}] <= '9')" for i in range(1, 10)]
    expected += ["(input[10] == 'G') | (input[10] == 'g')", "input[11] == '\\0'"]
    actual = re.findall(r'klee_assume\((.*?)\);', main)
    if actual != expected or main.count('klee_make_symbolic(') != 1:
        raise ValueError('Driver domain changed; summary applicability must be re-established')
    if 'klee_make_symbolic(input, sizeof(input), "input")' not in main:
        raise ValueError('Unexpected symbolic object')


def prepare(out):
    if out.exists():
        raise FileExistsError('Use a fresh --out; existing evidence is preserved: '+str(out))
    out.mkdir(parents=True)
    experiment.OUT = out
    audit = {}
    for label, sha in experiment.SHAS.items():
        archive = ROOT/'upstream'/(label+'.tar.gz')
        if digest(archive.read_bytes()) != experiment.HASHES[label]:
            raise ValueError('Source archive mismatch: '+label)
        with tarfile.open(archive) as source_archive:
            for name in ['src/libgit2/config.c', 'src/util/util.c', 'src/util/errors.c',
                         'src/util/util.h', 'src/util/integer.h', 'src/util/ctype_compat.h']:
                original = source_archive.extractfile('libgit2-'+sha+'/'+name).read()
                if (experiment.WORK/('source-'+label)/name).read_bytes() != original:
                    raise ValueError('Working source differs from pinned commit: '+label+'/'+name)
        records = [experiment.ast_function(label, '/src/libgit2/config.c', 'git_config_parse_int64'),
                   experiment.ast_function(label, '/src/util/util.c', 'git__strntol64')]
        write(out, label+'-dependencies.json', records)
        audit[label] = records
    # Only this dependency boundary is expanded; no recursive whole-project graph.
    if audit['fix'][1]['sha256'] != audit['parent'][1]['sha256']:
        raise ValueError('Parser changed between versions; separate analysis is required')
    for name in ['main.c', 'boundary_main.c', 'diagnostic_summary.c']:
        (out/name).write_bytes((HISTORY/name).read_bytes())
    for name in ['main.c', 'boundary_main.c']:
        driver_check((out/name).read_text())
    generated = read(HISTORY/'generated_main.json')['main_code']
    if pilot.function_text(generated, 'main')+'\n' != (out/'main.c').read_text():
        raise ValueError('Frozen driver differs from recorded LLM output')
    raw = (experiment.WORK/'source-fix/src/libgit2/config.c').read_bytes()
    target = definition(out, 'fix', 'git_config_parse_int64')
    calls = []
    for node in experiment.nodes(target):
        if node.get('kind') != 'CallExpr' or not node.get('inner'):
            continue
        refs = [x['referencedDecl'] for x in experiment.nodes(node['inner'][0])
                if x.get('referencedDecl', {}).get('kind') == 'FunctionDecl']
        if len(refs) == 1 and refs[0]['name'] == 'git__strntol64':
            calls.append({'code': source_text(node, raw),
                          'arguments': [source_text(n, raw) for n in node['inner'][1:]],
                          'location': node.get('range')})
    if len(calls) != 1 or calls[0]['arguments'] != ['&num', 'value', 'strlen(value)', '&num_end', '0']:
        raise ValueError('Unknown callsite; do not assume the previous argument mapping')
    parser = definition(out, 'fix', 'git__strntol64')
    params = [{'name': n['name'], 'type': n['type']['qualType']} for n in parser['inner']
              if n.get('kind') == 'ParmVarDecl']
    parser_raw = (experiment.WORK/'source-fix/src/util/util.c').read_bytes()
    writes = [source_text(n, parser_raw) for n in experiment.nodes(parser)
              if n.get('kind') == 'BinaryOperator' and n.get('opcode') == '='
              and n.get('inner', [{}])[0].get('kind') == 'UnaryOperator'
              and n['inner'][0].get('opcode') == '*']
    opts, _, _ = experiment.flags('fix', '/src/util/util.c')
    normalized = [s.replace(str(experiment.WORK/'source-fix'), '$SRC').replace(
        str(experiment.WORK/'build-fix'), '$BUILD') for s in opts]
    experiment.run(['clang-13', '--version'], 'clang-version')
    headers = ['src/util/util.h', 'src/util/integer.h', 'src/util/ctype_compat.h']
    context = {
        'schema_version': 1, 'execution_mode': 'offline_precompiled_summary',
        'target': 'git_config_parse_int64', 'function': 'git__strntol64',
        'commits': experiment.SHAS, 'source_sha256': audit['fix'][1]['sha256'],
        'target_source_sha256': {label: audit[label][0]['sha256'] for label in audit},
        'implementation': (out/'fix-git__strntol64.c').read_text(),
        'signature': parser['type']['qualType'], 'parameters': params,
        'callsite': calls[0], 'caller': (out/'fix-git_config_parse_int64.c').read_text(),
        'domain': DOMAIN, 'domain_provenance': 'explicit frozen driver; not live ExecutionState',
        'runtime_state': None, 'parameter_binding_provenance': 'Clang AST',
        'observations': ['return_status', '*result', '*endptr'],
        'observations_provenance': 'reviewer-selected from caller; not automatic dataflow',
        'effects': {'direct_pointer_assignments': writes,
                    'transitive_calls': audit['fix'][1]['calls'],
                    'analysis_scope': 'direct AST facts; not complete alias or ModRef analysis',
                    'excluded_from_observations': ['diagnostic_thread_local_state']},
        'compiler_flags': normalized,
        'compiler_version_sha256': digest((out/'clang-version.log').read_bytes()),
        'headers': {name: digest((experiment.WORK/'source-fix'/name).read_bytes()) for name in headers},
        'driver_sha256': digest((out/'main.c').read_bytes()),
        'boundary_driver_sha256': digest((out/'boundary_main.c').read_bytes()),
        'diagnostic_stub_sha256': digest((out/'diagnostic_summary.c').read_bytes()),
        'lowerer_sha256': digest(Path(__file__).read_bytes()),
        'specification': {'dependency_contract': 'derive from supplied implementation',
                          'target_oracle': 'withheld from summary generation',
                          'tests': 'target Clar tests remain separate oracle evidence'},
        'scope': 'single target; no claim about whole-commit transitive impact'}
    write(out, 'summary-context.json', context)
    write(out, 'context-binding.json', {'context_sha256': digest(context),
        'historical_evidence': str(HISTORY), 'validation_status': 'not_yet_validated',
        'generation_mode': 'LLM semantic candidate followed by deterministic C lowering',
        'online_support': False})
    # Oracle and target tests are kept separate from the LLM summary request.
    write(out, 'oracle-evidence.json', {'source': 'independent integer multiplication and upstream Clar',
        'domain': DOMAIN, 'driver_sha256': context['driver_sha256'],
        'expected_rule': 'prefix * 1024**3 <= INT64_MAX => success and exact output; otherwise error',
        'status': 'reviewed bounded mathematical rule; not inferred from target outputs',
        'clar_role': 'auxiliary input/oracle evidence and optional regression export'})
    print('Prepared context', digest(context), flush=True)


def check_binding(out):
    context = read(out/'summary-context.json')
    binding = read(out/'context-binding.json')
    if digest(context) != binding['context_sha256']:
        raise ValueError('Context changed; create a new run')
    for filename, field in [('main.c', 'driver_sha256'), ('boundary_main.c', 'boundary_driver_sha256'),
                            ('diagnostic_summary.c', 'diagnostic_stub_sha256')]:
        if digest((out/filename).read_bytes()) != context[field]:
            raise ValueError('Applicability binding changed: '+filename)
    if digest(Path(__file__).read_bytes()) != context['lowerer_sha256']:
        raise ValueError('Lowerer changed; regenerate and revalidate')
    return context


IR_DESCRIPTION = '''Return STRICT JSON only, with exactly these fields:
schema_version: 1; function: supplied function name;
preconditions: copy the supplied domain without narrowing it;
return_value: signed 32-bit integer constant derived from implementation;
writes: a list with one write per observed pointer:
  {"parameter":"result","condition":"always",
   "value":{"op":"decimal_prefix","input":"nptr","count":<integer>}}
  {"parameter":"endptr","condition":"nonnull",
   "value":{"op":"pointer_offset","input":"nptr","bytes":<integer>}}
unmodeled_effects: ["diagnostic_thread_local_state"];
unknowns: list of any behavior needing more context (empty only if understood);
evidence: short explanation citing supplied implementation statements.
This narrow IR supports only decimal-prefix accumulation and a pointer offset.
It is not a general-purpose summary language. If inadequate, report unknowns.
No C code, new assumptions, symbolic output objects, or target-oracle answers.
Infer the relationships from the dependency implementation and caller, rather
than choosing outputs to make the target pass. Do not describe unknown memory
effects as proven unchanged. Pointer locals are distinct in this frozen driver.
'''


def generate(out):
    context = check_binding(out)
    binding = read(out/'context-binding.json')
    cfg = pilot.load_llm_config_from_env()
    cfg.max_tokens = 1800
    cfg.timeout_s = 60
    cfg.retries = 0
    prompt = IR_DESCRIPTION+'\nSOURCE AND CALLSITE CONTEXT:\n'+json.dumps(context, ensure_ascii=False, indent=2)
    request_key = digest({'prompt': prompt, 'context_sha256': binding['context_sha256'],
                          'model': cfg.model, 'temperature': cfg.temperature, 'max_tokens': cfg.max_tokens})
    if (out/'candidate.json').exists():
        metadata = read(out/'generation.json')
        if metadata['request_key'] != request_key or metadata['candidate_sha256'] != digest(read(out/'candidate.json')):
            raise ValueError('Cached candidate binding mismatch')
        print('Reusing exact candidate; validation receipt is still required', flush=True)
        return
    (out/'summary-prompt.txt').write_text(prompt, encoding='utf-8')
    start = time.monotonic()
    client = pilot.OpenAICompatLLM(cfg)
    # Avoid multiplying the adapter's retries by the SDK's automatic retries.
    client._client = client._client.with_options(max_retries=0)
    try:
        raw = client.generate(prompt, request_tag='libgit2_structured_summary',
                              diag_path=out/'generation-diagnostics.json')
    except Exception as exc:
        write(out, 'generation-failure.json', {'model': cfg.model,
            'context_sha256': binding['context_sha256'], 'request_key': request_key,
            'seconds': time.monotonic()-start, 'error_type': type(exc).__name__,
            'status': 'no_candidate_generated'})
        raise RuntimeError('Model request failed; no candidate was adopted. See generation-failure.json') from None
    (out/'summary-response.txt').write_text(raw, encoding='utf-8')
    candidate = pilot.parse_json_reply(raw)
    write(out, 'candidate.json', candidate)
    write(out, 'generation.json', {'model': cfg.model, 'request_key': request_key,
        'context_sha256': binding['context_sha256'], 'candidate_sha256': digest(candidate),
        'seconds': time.monotonic()-start, 'status': 'candidate_unverified'})
    print('Generated semantic candidate with', cfg.model, flush=True)


def lower(candidate, context):
    fields = {'schema_version', 'function', 'preconditions', 'return_value', 'writes',
              'unmodeled_effects', 'unknowns', 'evidence'}
    if not isinstance(candidate, dict) or set(candidate) != fields:
        raise ValueError('Unsupported IR fields')
    if candidate['schema_version'] != 1 or candidate['function'] != context['function']:
        raise ValueError('IR version/function mismatch')
    if candidate['preconditions'] != context['domain'] or candidate['unknowns'] != []:
        raise ValueError('Applicability unknown or narrowed: more context required')
    ret = candidate['return_value']
    if type(ret) is not int or not -(2**31) <= ret < 2**31:
        raise ValueError('Invalid return constant')
    if candidate['unmodeled_effects'] != ['diagnostic_thread_local_state']:
        raise ValueError('Unexpected effect boundary')
    writes = candidate['writes']
    if not isinstance(writes, list) or len(writes) != 2 or any(
        not isinstance(w, dict) or set(w) != {'parameter', 'condition', 'value'} or
        not isinstance(w['parameter'], str) for w in writes):
        raise ValueError('Unsupported write structure')
    by_parameter = {w['parameter']: w for w in writes}
    if set(by_parameter) != {'result', 'endptr'}:
        raise ValueError('Missing/duplicate observed write')
    result, endptr = by_parameter['result'], by_parameter['endptr']
    value, pointer = result['value'], endptr['value']
    if not isinstance(value, dict) or set(value) != {'op', 'input', 'count'} or value['op'] != 'decimal_prefix' or value['input'] != 'nptr':
        raise ValueError('Unsupported value expression')
    if not isinstance(pointer, dict) or set(pointer) != {'op', 'input', 'bytes'} or pointer['op'] != 'pointer_offset' or pointer['input'] != 'nptr':
        raise ValueError('Unsupported pointer expression')
    count, offset = value['count'], pointer['bytes']
    if type(count) is not int or not 1 <= count <= context['domain']['digits']:
        raise ValueError('Out-of-domain read')
    if type(offset) is not int or not 0 <= offset <= context['domain']['nul_index']:
        raise ValueError('Out-of-domain pointer')
    if result['condition'] != 'always' or endptr['condition'] != 'nonnull':
        raise ValueError('Unsupported write condition')
    return '''int git__strntol64(int64_t *result, const char *nptr, size_t nptr_len,
                   const char **endptr, int base)
{
    uint64_t value = 0;
    int i;
    (void)nptr_len;
    (void)base;
    for (i = 0; i < %d; i++)
        value = value * UINT64_C(10) + (uint64_t)(nptr[i] - '0');
    *result = (int64_t)value;
    if (endptr)
        *endptr = nptr + %d;
    return %d;
}
''' % (count, offset, ret)


def run_experiment(out, with_clar=False):
    start = time.monotonic()
    context = check_binding(out)
    if any(p.is_dir() for p in out.glob('*-klee')):
        raise FileExistsError('KLEE evidence already exists; create a fresh experiment directory')
    generation = read(out/'generation.json')
    if generation['context_sha256'] != digest(context) or generation['candidate_sha256'] != digest(read(out/'candidate.json')):
        raise ValueError('Candidate was changed or belongs to another context')
    experiment.OUT = out
    # Re-extract and compare against current source/configuration before reuse.
    for label in experiment.SHAS:
        fresh = experiment.ast_function(label, '/src/util/util.c', 'git__strntol64')
        if fresh['sha256'] != context['source_sha256']:
            raise ValueError('Dependency source changed; cached summary is inapplicable')
        target = experiment.ast_function(label, '/src/libgit2/config.c', 'git_config_parse_int64')
        if target['sha256'] != context['target_source_sha256'][label]:
            raise ValueError('Target source changed; repeat scope and oracle review')
    opts, _, _ = experiment.flags('fix', '/src/util/util.c')
    normalized = [s.replace(str(experiment.WORK/'source-fix'), '$SRC').replace(
        str(experiment.WORK/'build-fix'), '$BUILD') for s in opts]
    if normalized != context['compiler_flags']:
        raise ValueError('Compilation configuration changed')
    experiment.run(['clang-13', '--version'], 'clang-version-check')
    if digest((out/'clang-version-check.log').read_bytes()) != context['compiler_version_sha256']:
        raise ValueError('Compiler version changed')
    for name, expected in context['headers'].items():
        if digest((experiment.WORK/'source-fix'/name).read_bytes()) != expected:
            raise ValueError('Header configuration changed: '+name)
    # Same diagnostic abstraction in both groups; not an all-dependencies-real baseline.
    write(out, 'diagnostic_summary.json', read(HISTORY/'diagnostic_summary.json'))
    experiment.baseline()
    decision = {'mode': 'offline_precompiled_summary', 'online_support': False,
                'selected': 'original_parser', 'candidate_status': 'not_applied'}
    try:
        candidate = read(out/'candidate.json')
        code = lower(candidate, context)
        write(out, 'parser_summary.json', {'stub_code': code, 'strategy': 'typed_IR_lowering',
              'candidate_sha256': digest(candidate)})
        experiment.summarized()  # Equivalence must finish before target summary runs.
        decision.update(selected='validated_parser_summary', candidate_status='bounded_observational_check_passed')
    except (ValueError, AssertionError, RuntimeError) as exc:
        decision.update(candidate_status='rejected', fallback='original_parser', reason=str(exc))
    write(out, 'summary-decision.json', decision)
    for label in experiment.SHAS:
        variant = 'summary' if decision['selected'] == 'validated_parser_summary' else 'real'
        text = (out/(label+'-'+variant+'.c')).read_text()
        main = (out/'main.c').read_text()
        if not text.endswith(main):
            raise ValueError('Frozen main composition mismatch')
        (out/(label+'-boundary.c')).write_text(text[:-len(main)]+(out/'boundary_main.c').read_text())
        experiment.compile_harness(label, 'boundary')
    experiment.replay()
    if with_clar:
        experiment.clar_original()
        (out/'upstream-regression.c').write_bytes((HISTORY/'upstream-regression.c').read_bytes())
        experiment.clar_generated()
    results = read(out/'native-results.json')
    cases = read(out/'testcases.json')
    assert all(r['conforms'] for r in results if r['library'] == 'fix')
    assert any(not r['conforms'] for r in results if r['library'] == 'parent')
    assert {'8589934591G', '8589934592G'} <= {c['input'] for c in cases}
    metrics = {}
    for label in experiment.SHAS:
        for variant in ['real', 'summary', 'boundary']:
            logpath = out/(label+'-'+variant+'-klee.log')
            if not logpath.exists():
                continue
            log = logpath.read_text()
            errors = list((out/(label+'-'+variant+'-klee')).glob('*.err'))
            assert 'halting execution' not in log.lower() and 'HaltTimer' not in log
            if label == 'fix':
                assert not errors and 'partially completed paths = 0' in log
            else:
                assert errors and all(p.name.endswith('.assert.err') and 'ret != 0' in p.read_text() for p in errors)
            metrics[label+'-'+variant] = {k: int(re.search(r'done: '+pattern+r' = (\d+)', log)[1])
                for k, pattern in [('completed', 'completed paths'), ('partial', 'partially completed paths'), ('tests', 'generated tests')]}
    validation = {'context_sha256': digest(context), 'decision': decision, 'ktests': len(cases),
        'unique_inputs': len({c['input'] for c in cases}), 'klee': metrics,
        'native': {label: {'total': len(cases), 'passed': sum(r['conforms'] for r in results if r['library'] == label)}
                   for label in experiment.SHAS}, 'clar_executed': with_clar,
        'observations': context['observations'], 'excluded_observations': ['diagnostic_thread_local_state'],
        'validation_scope': 'frozen nonaliasing driver domain; not arbitrary caller states',
        'generation_seconds': read(out/'generation.json')['seconds'],
        'validation_and_execution_seconds': time.monotonic()-start,
        'coverage': 'not measured; path/test counts are not coverage',
        'support': 'offline only; no runtime state, scheduling, or online cache application'}
    write(out, 'validation.json', validation)
    print(json.dumps(validation, indent=2), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['prepare', 'generate', 'run'])
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--clar', action='store_true', help='Optional native Clar regression export')
    args = parser.parse_args()
    if args.stage == 'run':
        run_experiment(args.out.resolve(), args.clar)
    else:
        globals()[args.stage](args.out.resolve())
