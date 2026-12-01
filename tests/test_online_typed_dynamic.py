"""Generic typed-stub discovery, instrumentation, and live request contracts."""

from contextlib import nullcontext
import ctypes
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from examples.online_summary.dynamic import discover, instrument
from examples.online_summary.typed_request import request_site
from examples.online_summary.run_dynamic import compare_coverage, experiment
from llm_integration.llm_client import LLMConfig


DEPENDENCY = '''#include <stdint.h>
#include <stddef.h>
static int is_decimal(char digit) { return digit >= '0' && digit <= '9'; }
int parse_amount(int64_t *value_out, const char *bytes, size_t size, const char **tail, int radix)
{
    size_t index = 0;
    uint64_t value = 0;
    while (index < size && is_decimal(bytes[index])) {
        value = value * 10 + (uint64_t)(bytes[index] - '0');
        index = index + 1;
    }
    if (tail) *tail = bytes + index;
    *value_out = (int64_t)value;
    return 0;
}
'''
TARGET = '''#include <stdint.h>
#include <stddef.h>
int parse_amount(int64_t *, const char *, size_t, const char **, int);
int process(const char *bytes, size_t size)
{
    int64_t value = 0;
    const char *tail = 0;
    int status = parse_amount(&value, bytes, size, &tail, 10);
    if (status == 0 && value == 12)
        return 7;
    return 0;
}
'''
STUB = '''int parse_amount(int64_t *value_out, const char *bytes, size_t size, const char **tail, int radix)
{
    size_t index = 0;
    uint64_t value = 0;
    while (index < size && bytes[index] >= '0' && bytes[index] <= '9') {
        value = value * 10 + (uint64_t)(bytes[index] - '0');
        index = index + 1;
    }
    if (tail) *tail = bytes + index;
    *value_out = (int64_t)value;
    return 0;
}
'''
SCALAR_STUB = '''int complex_update(unsigned input, unsigned *output)
{
    unsigned count = 0;
    for (unsigned bit = 0; bit < 4; ++bit)
        count += (input >> bit) & 1u;
    *output = count;
    return (int)(input & 1u);
}
'''
COMPLEX_SCALAR_STUB = '''int complex_update(unsigned input, unsigned *output)
{
    unsigned count = 0;
    for (unsigned bit = 0; bit < 5; ++bit)
        count += (input >> bit) & 1u;
    *output = count;
    return (int)((input >> 1) & 1u);
}
'''


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class GenericTypedTests(unittest.TestCase):
    def test_direct_call_goal_records_required_return_value(self):
        target = '''int complex_update(unsigned int, unsigned int *);
int process(unsigned int input)
{
    unsigned int output = 0;
    if (complex_update(input, &output) == 1)
        return 7;
    return 0;
}
'''
        dependency = '''static int helper(unsigned int input) { return input & 1u; }
int complex_update(unsigned int input, unsigned int *output)
{
    *output = (unsigned int)helper(input);
    return helper(input);
}
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / 'target.c').write_text(target)
            (source / 'dependency.c').write_text(dependency)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [6]},
                                     typed=True, compiled_c=True)
            self.assertEqual(len(candidates), 1)
            goals = candidates[0]['target_goals']
            self.assertEqual(len(goals), 1)
            self.assertEqual(goals[0]['required_outcome'], 'true')
            self.assertEqual(goals[0]['output_requirements'][0]['value'], '1')
            self.assertEqual(goals[0]['output_requirements'][0]['kind'], 'return')

    def test_changed_branch_goals_bind_return_and_output_writes(self):
        target = '''int complex_update(unsigned int, unsigned int *);
int process(unsigned int input)
{
    unsigned int output = 0;
    int status = complex_update(input, &output);
    if (status == 1 && output == 1)
        return 7;
    else
        return 9;
}
'''
        dependency = '''static int helper(unsigned int input) { return input & 1u; }
int complex_update(unsigned int input, unsigned int *output)
{
    *output = (unsigned int)helper(input);
    return helper(input);
}
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / 'target.c').write_text(target)
            (source / 'dependency.c').write_text(dependency)
            changed = [7, 9]
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': changed},
                                     typed=True, compiled_c=True)
            self.assertEqual([candidate['name'] for candidate in candidates], ['complex_update'])
            goals = candidates[0]['target_goals']
            self.assertEqual([(goal['condition'], goal['required_outcome'], goal['changed_lines'])
                              for goal in goals],
                             [('status == 1 && output == 1', 'true', [7]),
                              ('status == 1 && output == 1', 'false', [9])])
            self.assertEqual([(requirement['kind'], requirement['expression'],
                               requirement['operator'], requirement['value'])
                              for requirement in goals[0]['output_requirements']],
                             [('return', 'status', '==', '1'),
                              ('parameter_write', 'output', '==', '1')])
            self.assertEqual(goals[1]['output_requirements'], [])
            self.assertTrue(all(goal['evidence'] == 'syntactic_influence_not_path_constraint'
                                for goal in goals))

    def test_coverage_comparison_requires_both_original_replays(self):
        groups = dict(baseline=dict(real_replays=1, coverage=dict(changed_lines_covered=[2, 4]),
                                    total_charged_seconds=5, censored=False),
                      policy=dict(real_replays=1, coverage=dict(changed_lines_covered=[4, 6]),
                                  total_charged_seconds=7, censored=False))
        comparison = compare_coverage(groups)
        self.assertEqual(comparison['policy_only_changed_lines'], [6])
        self.assertEqual(comparison['baseline_only_changed_lines'], [2])
        self.assertEqual(comparison['changed_lines_delta'], 0)
        self.assertEqual(comparison['policy_minus_baseline_charged_seconds'], 2)
        groups['baseline']['real_replays'] = 0
        groups['baseline']['censored'] = True
        comparison = compare_coverage(groups)
        self.assertIsNone(comparison['policy_only_changed_lines'])
        self.assertIsNone(comparison['changed_lines_delta'])
        self.assertTrue(comparison['censored'])

    @unittest.skipUnless(Path('/tmp/oda-klee-build/bin/klee').exists(), 'Patched KLEE required')
    def test_compiled_scalar_dependency_replays_on_original_commit(self):
        class ModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.server.prompts.append(request['messages'][-1]['content'])
                response = {'id': 'mock', 'object': 'chat.completion', 'created': 0,
                            'model': 'mock', 'choices': [{'index': 0, 'finish_reason': 'stop',
                                                         'message': {'role': 'assistant',
                                                                     'content': self.server.stub}}]}
                encoded = json.dumps(response).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), ModelHandler)
        server.prompts = []
        complex_case = os.environ.get('ODA_ONLINE_SCALAR_COMPLEX') == '1'
        signed_case = os.environ.get('ODA_ONLINE_SCALAR_SIGNED') == '1'
        void_case = os.environ.get('ODA_ONLINE_SCALAR_VOID') == '1'
        nonlocal_case = os.environ.get('ODA_ONLINE_SCALAR_NONLOCAL') == '1'
        nonlocal_read_case = os.environ.get('ODA_ONLINE_SCALAR_NONLOCAL_READ') == '1'
        live_model = os.environ.get('ODA_ONLINE_SCALAR_LIVE_MODEL') == '1'
        server.stub = COMPLEX_SCALAR_STUB if complex_case else SCALAR_STUB
        if signed_case:
            server.stub = server.stub.replace('unsigned', 'int')
        if void_case:
            server.stub = server.stub.replace('int complex_update(', 'int oda_scalar_stub(')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            evidence_path = os.environ.get('ODA_ONLINE_SCALAR_EVIDENCE')
            if evidence_path:
                Path(evidence_path).mkdir()
            directory_context = nullcontext(evidence_path) if evidence_path else tempfile.TemporaryDirectory()
            with directory_context as directory:
                root = Path(directory)
                repo = root / 'repo'
                repo.mkdir()
                fixture = (Path(__file__).resolve().parents[1] / 'examples/online_summary' /
                           ('complex_fixture' if complex_case else 'stub_fixture'))
                for name in ('target.c', 'dependency.c', 'harness.c'):
                    shutil.copyfile(fixture / name, repo / name)
                    if signed_case:
                        path = repo / name
                        path.write_text(path.read_text().replace('unsigned', 'int'))
                    if void_case and name == 'dependency.c':
                        path = repo / name
                        path.write_text(path.read_text().replace('int complex_update(',
                                                               'void complex_update(').replace(
                            'return (int)(input & 1u);', 'return;'))
                    if void_case and name == 'target.c':
                        path = repo / name
                        path.write_text(path.read_text().replace('int complex_update(',
                                                               'void complex_update(').replace(
                            'int status = complex_update(input, &output);',
                            'complex_update(input, &output);').replace('status == 0 && ', ''))
                if nonlocal_case:
                    dependency = repo / 'dependency.c'
                    dependency.write_text('static unsigned hidden_state;\n' +
                                          dependency.read_text().replace(
                                              'unsigned count = 0;',
                                              'unsigned count = 0;\n    hidden_state = input;'))
                if nonlocal_read_case:
                    dependency = repo / 'dependency.c'
                    dependency.write_text('static unsigned hidden_state = 1;\n' +
                                          dependency.read_text().replace(
                                              'return count;', 'return count + hidden_state;'))
                target_guard = '#ifndef ONLY_TARGET\n#error target flags missing\n#endif\n'
                dependency_guard = '#ifndef ONLY_DEPENDENCY\n#error dependency flags missing\n#endif\n'
                (repo / 'target.c').write_text(target_guard + (repo / 'target.c').read_text())
                (repo / 'dependency.c').write_text(dependency_guard + (repo / 'dependency.c').read_text())
                harness = repo / 'harness.c'
                if not complex_case:
                    harness.write_text(harness.read_text().replace(
                        'int result = process(input);',
                        'klee_assume(input <= 3u);\n    int result = process(input);'))
                target = repo / 'target.c'
                updated = target.read_text()
                target.write_text((fixture / 'parent_target.c').read_text() if complex_case else
                                  updated.replace('output == 3', 'output == 2'))
                for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                                ['git', 'config', 'user.email', 'test@example.invalid'],
                                ['git', 'add', '.'], ['git', 'commit', '-qm', 'parent']):
                    subprocess.run(command, cwd=repo, check=True, capture_output=True)
                target.write_text(updated)
                subprocess.run(['git', 'add', 'target.c'], cwd=repo, check=True)
                subprocess.run(['git', 'commit', '-qm', 'changed predicate'], cwd=repo, check=True)
                commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo,
                                                 text=True).strip()
                environment = ({} if live_model else
                               dict(ODA_LLM_API_KEY='test', ODA_LLM_MODEL='mock',
                                    ODA_LLM_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                                    ODA_LLM_DISABLE_RESPONSES='1'))
                with patch.dict(os.environ, environment):
                    report = experiment(root / 'evidence', 60 if live_model else 30,
                                        str(repo), commit,
                                        ['target.c', 'dependency.c', 'oda_generated_harness.c'],
                                        harness='oda_generated_harness.c',
                                        harness_source=harness,
                                        source_cflags={'target.c': ['-DONLY_TARGET'],
                                                       'dependency.c': ['-DONLY_DEPENDENCY']},
                                        state_aware_klee=Path('/tmp/oda-klee-build/bin/klee'),
                                        typed=True, compiled_c=True,
                                        max_requests=6 if complex_case else 2)
                self.assertEqual(report['candidates'], ['dependency.c::complex_update'])
                comparison = report['coverage_comparison']
                self.assertEqual(comparison['source'], 'original_native_replay')
                if comparison['baseline_observed'] and comparison['policy_observed']:
                    baseline_lines = set(report['groups']['baseline']['coverage']['changed_lines_covered'])
                    policy_lines = set(report['groups']['policy']['coverage']['changed_lines_covered'])
                    self.assertEqual(comparison['policy_only_changed_lines'],
                                     sorted(policy_lines - baseline_lines))
                else:
                    self.assertIsNone(comparison['policy_only_changed_lines'])
                if live_model:
                    self.assertFalse(server.prompts)
                    self.assertGreater(report['runtime_selection']['stub_uses'], 0)
                    self.assertGreater(report['groups']['policy']['real_replays'], 0)
                    self.assertEqual(report['groups']['policy']['invalid_replays'], 0)
                    self.assertEqual(report['groups']['policy']['coverage']['changed_lines_total'],
                                     12 if complex_case else 1)
                    print('LIVE_SCALAR=' + json.dumps(dict(
                        status=report['status'], requests=len(report['events']),
                        adopted=sum(event['adopted'] for event in report['events']),
                        uses=report['runtime_selection']['stub_uses'],
                        coverage={name: group['coverage']['changed_lines_hit']
                                  for name, group in report['groups'].items()})))
                    return
                self.assertEqual(report['status'], 'partial' if complex_case else 'provisional')
                self.assertGreater(report['runtime_selection']['stub_uses'], 0)
                self.assertGreater(report['groups']['policy']['real_replays'], 0)
                self.assertEqual(report['groups']['policy']['invalid_replays'], 0)
                self.assertGreaterEqual(report['groups']['baseline']['coverage']['changed_lines_total'],
                                        8 if complex_case else 1)
                self.assertTrue(server.prompts)
                self.assertTrue(all('input_binding: scalar_value' in prompt and
                                    'complex_update' in prompt for prompt in server.prompts))
                self.assertTrue(all(event['abi'] == 'scalar_output' and event['adopted']
                                    for event in report['events']))
                if nonlocal_case or nonlocal_read_case:
                    self.assertTrue(all(event['summary_mode'] == 'speculative_unbound_state' and
                                        event['unbound_state'] for event in report['events']))
                    self.assertTrue(any('NOT bound by the live state request' in prompt
                                        for prompt in server.prompts))
                    if nonlocal_read_case:
                        self.assertTrue(any('hidden_state = 1' in prompt and
                                            'not a snapshot' in prompt for prompt in server.prompts))
                if void_case:
                    self.assertTrue(any('oda_scalar_stub' in prompt for prompt in server.prompts))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_signed_scalar_output_abi_uses_live_stub(self):
        with patch.dict(os.environ, {'ODA_ONLINE_SCALAR_SIGNED': '1'}):
            self.test_compiled_scalar_dependency_replays_on_original_commit()

    def test_void_scalar_output_abi_uses_live_stub(self):
        with patch.dict(os.environ, {'ODA_ONLINE_SCALAR_VOID': '1'}):
            self.test_compiled_scalar_dependency_replays_on_original_commit()

    def test_nonlocal_scalar_output_uses_speculative_stub(self):
        with patch.dict(os.environ, {'ODA_ONLINE_SCALAR_NONLOCAL': '1'}):
            self.test_compiled_scalar_dependency_replays_on_original_commit()

    def test_nonlocal_read_uses_original_replay_for_coverage(self):
        with patch.dict(os.environ, {'ODA_ONLINE_SCALAR_NONLOCAL_READ': '1'}):
            self.test_compiled_scalar_dependency_replays_on_original_commit()

    def test_stale_typed_context_falls_back_without_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / 'hook.so'
            hook = Path(__file__).resolve().parents[1] / 'examples/online_summary/dynamic_hook.c'
            subprocess.run(['clang-13', '-std=c11', '-shared', '-fPIC', str(hook), '-o', str(library)],
                           check=True, capture_output=True)
            context = root / 'context.txt'
            context.write_text('export_sequence: 1\nstate_id: 3\n')
            trace = root / 'trace.jsonl'
            environment = dict(ODA_ONLINE_CONTEXT=str(context), ODA_ONLINE_TRACE=str(trace),
                               ODA_ONLINE_SITE_COUNT='1')
            with patch.dict(os.environ, environment):
                runtime = ctypes.CDLL(str(library))
                runtime.oda_online_typed_stub_state.argtypes = [ctypes.c_uint, ctypes.c_void_p,
                                                                 ctypes.c_size_t, ctypes.c_int]
                runtime.oda_online_typed_stub_state.restype = ctypes.c_uint
                self.assertEqual(runtime.oda_online_typed_stub_state(0, ctypes.c_void_p(2), 0, 0), 0)
            self.assertEqual(json.loads(trace.read_text())['decision'], 'stale_context')

    def test_renamed_commit_dependency_and_original_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('parse_amount', 'convert_digits'):
                source = root / name
                source.mkdir()
                (source / 'dependency.c').write_text(DEPENDENCY.replace('parse_amount', name))
                (source / 'target.c').write_text(TARGET.replace('parse_amount', name))
                functions, candidates = discover(source, ['target.c', 'dependency.c'],
                                                 'target.c::process', {'target.c': [10]}, typed=True)
                self.assertEqual([candidate['name'] for candidate in candidates], [name])
                self.assertEqual(candidates[0]['parameters'],
                                 ['value_out', 'bytes', 'size', 'tail', 'radix'])
                policy = root / (name + '-policy')
                instrument(source, ['target.c', 'dependency.c'], candidates, policy, typed=True)
                patched = (policy / 'dependency.c').read_text()
                self.assertIn('oda_online_typed_stub_state(0u, bytes, size, radix)', patched)
                self.assertIn('oda_online_typed_stub_eval(oda_slot - 1u, value_out, bytes, size, tail, radix', patched)
                self.assertIn('oda_online_stub_used(0u)', patched)
                self.assertIn('value = value * 10', patched)
                self.assertEqual((source / 'dependency.c').read_text(), DEPENDENCY.replace('parse_amount', name))
                _, skipped = discover(source, ['target.c', 'dependency.c'], 'target.c::process',
                                      {'target.c': [10]}, protected_files=['dependency.c'], typed=True)
                self.assertEqual(skipped, [])
                self.assertEqual(len(functions), 3)

    def test_scalar_output_read_is_not_summarized_without_memory_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            fixture = Path(__file__).resolve().parents[1] / 'examples/online_summary/stub_fixture'
            for name in ('target.c', 'dependency.c'):
                shutil.copyfile(fixture / name, source / name)
            dependency = source / 'dependency.c'
            dependency.write_text(dependency.read_text().replace(
                'return (int)(input & 1u);', 'return (int)(*output);'))
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [8]},
                                     typed=True, compiled_c=True)
            self.assertEqual(candidates, [])

    def test_void_scalar_output_read_is_not_summarized(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            fixture = Path(__file__).resolve().parents[1] / 'examples/online_summary/stub_fixture'
            target = (fixture / 'target.c').read_text().replace(
                'int complex_update(', 'void complex_update(').replace(
                'int status = complex_update(input, &output);',
                'complex_update(input, &output);').replace('status == 0 && ', '')
            dependency = (fixture / 'dependency.c').read_text().replace(
                'int complex_update(', 'void complex_update(').replace(
                '*output = count_low_bits(input);',
                '*output += count_low_bits(input);').replace(
                'return (int)(input & 1u);', 'return;')
            (source / 'target.c').write_text(target)
            (source / 'dependency.c').write_text(dependency)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [8]},
                                     typed=True, compiled_c=True)
            self.assertEqual(candidates, [])

    def test_scalar_output_marks_hidden_callee_effects_speculative(self):
        fixture = Path(__file__).resolve().parents[1] / 'examples/online_summary/stub_fixture'
        for effect in ('global_write', 'external_call'):
            with self.subTest(effect=effect), tempfile.TemporaryDirectory() as directory:
                source = Path(directory)
                (source / 'target.c').write_text((fixture / 'target.c').read_text())
                dependency = (fixture / 'dependency.c').read_text()
                if effect == 'global_write':
                    dependency = ('static unsigned hidden_state;\n' + dependency.replace(
                        'unsigned count = 0;', 'unsigned count = 0;\n    hidden_state = input;'))
                else:
                    dependency = ('extern void hidden_effect(unsigned);\n' + dependency.replace(
                        'unsigned count = 0;', 'unsigned count = 0;\n    hidden_effect(input);'))
                (source / 'dependency.c').write_text(dependency)
                _, candidates = discover(source, ['target.c', 'dependency.c'],
                                         'target.c::process', {'target.c': [8]},
                                         typed=True, compiled_c=True)
                self.assertEqual([candidate['key'] for candidate in candidates],
                                 ['dependency.c::complex_update'])
                self.assertEqual(candidates[0]['summary_mode'], 'speculative_unbound_state')
                self.assertTrue(candidates[0]['unbound_state'])

    def test_parser_marks_hidden_callee_effects_speculative(self):
        for effect in ('global_write', 'external_call'):
            with self.subTest(effect=effect), tempfile.TemporaryDirectory() as directory:
                source = Path(directory)
                dependency = DEPENDENCY
                if effect == 'global_write':
                    dependency = ('static int hidden_state;\n' + dependency.replace(
                        "{ return digit >= '0' && digit <= '9'; }",
                        "{ hidden_state = digit; return digit >= '0' && digit <= '9'; }"))
                else:
                    dependency = ('extern void hidden_effect(char);\n' + dependency.replace(
                        "{ return digit >= '0' && digit <= '9'; }",
                        "{ hidden_effect(digit); return digit >= '0' && digit <= '9'; }"))
                (source / 'dependency.c').write_text(dependency)
                (source / 'target.c').write_text(TARGET)
                _, candidates = discover(source, ['target.c', 'dependency.c'],
                                         'target.c::process', {'target.c': [10]},
                                         typed=True, compiled_c=True)
                self.assertEqual([candidate['key'] for candidate in candidates],
                                 ['dependency.c::parse_amount'])
                self.assertEqual(candidates[0]['summary_mode'], 'speculative_unbound_state')

    def test_typed_candidates_mark_hidden_global_reads_speculative(self):
        fixture = Path(__file__).resolve().parents[1] / 'examples/online_summary/stub_fixture'
        cases = (
            ((fixture / 'target.c').read_text(),
             'static unsigned hidden_state = 1;\n' +
             (fixture / 'dependency.c').read_text().replace(
                 'return count;', 'return count + hidden_state;'), 8),
            (TARGET,
             "static char hidden_digit = '1';\n" + DEPENDENCY.replace(
                 "digit >= '0'", 'digit >= hidden_digit'), 10),
        )
        for target, dependency, changed_line in cases:
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory)
                (source / 'target.c').write_text(target)
                (source / 'dependency.c').write_text(dependency)
                _, candidates = discover(source, ['target.c', 'dependency.c'],
                                         'target.c::process', {'target.c': [changed_line]},
                                         typed=True, compiled_c=True)
                self.assertEqual(len(candidates), 1)
                self.assertEqual(candidates[0]['summary_mode'], 'speculative_unbound_state')
                self.assertTrue(any(row['kind'] == 'nonlocal_reference'
                                    for row in candidates[0]['unbound_state']))
                references = [symbol for row in candidates[0]['unbound_state']
                              for symbol in row.get('symbols', [])]
                self.assertTrue(any(symbol['name'] in ('hidden_state', 'hidden_digit') and
                                    symbol['declaration'] for symbol in references))

    @unittest.skipUnless(Path('/tmp/oda-klee-build/bin/klee').exists(), 'Patched KLEE required')
    def test_selection_audit_marks_hidden_callee_effect_speculative(self):
        for effect in ('write', 'read'):
            with self.subTest(effect=effect), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / 'repo'
                repo.mkdir()
                fixture = Path(__file__).resolve().parents[1] / 'examples/online_summary/stub_fixture'
                for name in ('target.c', 'dependency.c', 'harness.c'):
                    shutil.copyfile(fixture / name, repo / name)
                dependency = repo / 'dependency.c'
                if effect == 'write':
                    dependency.write_text('static unsigned hidden_state;\n' +
                                          dependency.read_text().replace(
                                              'unsigned count = 0;',
                                              'unsigned count = 0;\n    hidden_state = input;'))
                else:
                    dependency.write_text('static unsigned hidden_state = 1;\n' +
                                          dependency.read_text().replace(
                                              'return count;', 'return count + hidden_state;'))
                target = repo / 'target.c'
                updated = target.read_text()
                target.write_text(updated.replace('output == 3', 'output == 2'))
                for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                                ['git', 'config', 'user.email', 'test@example.invalid'],
                                ['git', 'add', '.'], ['git', 'commit', '-qm', 'parent']):
                    subprocess.run(command, cwd=repo, check=True, capture_output=True)
                target.write_text(updated)
                subprocess.run(['git', 'add', 'target.c'], cwd=repo, check=True)
                subprocess.run(['git', 'commit', '-qm', 'changed predicate'], cwd=repo, check=True)
                commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo,
                                                 text=True).strip()
                report = experiment(root / 'result', 15, str(repo), commit,
                                    ['target.c', 'dependency.c', 'harness.c'],
                                    state_aware_klee=Path('/tmp/oda-klee-build/bin/klee'),
                                    typed=True, compiled_c=True)
                self.assertEqual(report['candidates'], ['dependency.c::complex_update'])
                self.assertTrue(any(row['key'] == 'dependency.c::complex_update' and
                                    row['reason'] == 'selected' and
                                    row['summary_mode'] == 'speculative_unbound_state' and
                                    row['unbound_state'] for row in report['selection_audit']))

    def test_live_request_uses_inventory_and_compiles_generic_stub(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.mkdir()
            (source / 'dependency.c').write_text(DEPENDENCY)
            (source / 'target.c').write_text(TARGET)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [10]}, typed=True)
            candidate = candidates[0]
            candidate.update(target_source=TARGET, target_predicate='10: return 7;',
                             target_goals=[dict(condition='status == 0', required_outcome='true',
                                                output_requirements=[dict(kind='return', expression='status',
                                                                          operator='==', value='0')])])
            inventory = root / 'inventory.json'
            inventory.write_text(json.dumps(candidates))
            context = root / 'context.txt'
            context.write_text('export_sequence: 1\nstate_id: 3\narguments: 0 pointer size radix\n'
                               'input_binding: complete_object\ninput_byte[0]: (Read w8 0 bytes)\n'
                               'constraints (KQuery):\n(query [] false)\n')
            harness = root / 'harness.c'
            harness.write_text('int main(void) { return 0; }')
            environment = dict(ODA_ONLINE_INVENTORY=str(inventory), ODA_ONLINE_EVENT_DIR=str(root / 'events'),
                               ODA_ONLINE_CONTEXT=str(context), ODA_ONLINE_HARNESS=str(harness),
                               ODA_ONLINE_VARIANT='0')
            with (patch.dict(os.environ, environment),
                  patch('examples.online_summary.typed_request.load_llm_config_from_env',
                        return_value=LLMConfig(api_key='unused', model='mock')),
                  patch('examples.online_summary.typed_request.OpenAICompatLLM.generate',
                        return_value=STUB)):
                self.assertEqual(request_site(0), 1)
            event = json.loads((root / 'events/site-0-variant-0.json').read_text())
            self.assertTrue(event['adopted'])
            self.assertEqual(event['state_id'], '3')
            self.assertGreater(event['program_words'], 0)
            self.assertTrue((root / 'events/stub-0.txt').exists())
            self.assertTrue((root / 'events/prompt-0-variant-0.txt').exists())
            prompt = (root / 'events/prompt-0-variant-0.txt').read_text()
            self.assertIn('"output_requirements"', prompt)
            self.assertIn('"value": "0"', prompt)
            self.assertIn('intermediate_sources', prompt)
            self.assertIn('not automatically the candidate return', prompt)
            self.assertIn('Predicate-to-input backward context', prompt)
            self.assertIn('reason backward from the required target output predicate', prompt)
            self.assertIn('Never set a return or output merely to satisfy a coverage goal', prompt)
            self.assertIn('OUTPUT CONTRACT: Define exactly parse_amount', prompt)
            self.assertEqual(event['caller_context'], candidate['caller_context'])
            self.assertEqual(event['backward_predicate_context']['goals'][0]['target_condition'],
                             'status == 0')
            with (patch.dict(os.environ, dict(environment, ODA_ONLINE_VARIANT='2')),
                  patch('examples.online_summary.typed_request.load_llm_config_from_env',
                        return_value=LLMConfig(api_key='unused', model='mock')),
                  patch('examples.online_summary.typed_request.OpenAICompatLLM.generate',
                        side_effect=['int wrong(void) { return 0; }', STUB]) as generate):
                self.assertEqual(request_site(0), 1)
                self.assertEqual(generate.call_count, 2)
            repaired = json.loads((root / 'events/site-0-variant-2.json').read_text())
            self.assertEqual([attempt['accepted'] for attempt in repaired['attempts']],
                             [False, True])
            context.write_text('export_sequence: 2\nstate_id: 4\ninput_binding: partial_object\n'
                               'constraints (KQuery):\n(query [] false)\n')
            with (patch.dict(os.environ, dict(environment, ODA_ONLINE_VARIANT='1')),
                  patch('examples.online_summary.typed_request.OpenAICompatLLM.generate') as generate):
                self.assertEqual(request_site(0), 0)
                generate.assert_not_called()
            failed = json.loads((root / 'events/site-0-variant-1.json').read_text())
            self.assertFalse(failed['adopted'])
            self.assertFalse((root / 'events/stub-1.txt').exists())

    @unittest.skipUnless(Path('/tmp/oda-klee-build/bin/klee').exists(), 'Patched KLEE required')
    def test_running_klee_requests_and_replays_on_original_commit(self):
        live_model = os.environ.get('ODA_ONLINE_REAL_MODEL_SMOKE') == '1'
        class ModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers['Content-Length'])
                request = json.loads(self.rfile.read(length))
                prompt = request['messages'][-1]['content']
                self.server.prompts.append(prompt)
                response = {'id': 'mock', 'object': 'chat.completion', 'created': 0, 'model': 'mock',
                            'choices': [{'index': 0, 'finish_reason': 'stop',
                                         'message': {'role': 'assistant', 'content': STUB}}]}
                encoded = json.dumps(response).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), ModelHandler)
        server.prompts = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / 'repo'
                repo.mkdir()
                (repo / 'dependency.c').write_text(DEPENDENCY)
                (repo / 'target.c').write_text(TARGET.replace('return 7;', 'return 6;'))
                (repo / 'harness.c').write_text('''#include "oda_harness.h"
int process(const char *, size_t);
int main(void)
{
    char bytes[2];
    klee_make_symbolic(bytes, sizeof(bytes), "bytes");
    klee_assume(bytes[0] == '1');
    klee_assume(bytes[1] >= '0' && bytes[1] <= '2');
    int result;
    if (bytes[1] == '1')
        result = process(bytes, sizeof(bytes));
    else
        result = process(bytes, sizeof(bytes));
    oda_observe(&result, sizeof(result));
    return 0;
}
''')
                for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                                ['git', 'config', 'user.email', 'test@example.invalid'],
                                ['git', 'add', '.'], ['git', 'commit', '-qm', 'parent']):
                    subprocess.run(command, cwd=repo, check=True, capture_output=True)
                (repo / 'target.c').write_text(TARGET)
                subprocess.run(['git', 'add', 'target.c'], cwd=repo, check=True)
                subprocess.run(['git', 'commit', '-qm', 'changed predicate'], cwd=repo, check=True)
                commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
                environment = {} if live_model else dict(
                    ODA_LLM_API_KEY='test', ODA_LLM_MODEL='mock',
                    ODA_LLM_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                    ODA_LLM_DISABLE_RESPONSES='1')
                with patch.dict(os.environ, environment):
                    report = experiment(root / 'evidence', 120 if live_model else 30, str(repo), commit,
                                        ['target.c', 'dependency.c', 'harness.c'],
                                        state_aware_klee=Path('/tmp/oda-klee-build/bin/klee'), typed=True)
                self.assertEqual(report['candidates'], ['dependency.c::parse_amount'])
                self.assertEqual(report['runtime_selection']['requested_sites'], [0, 0])
                if not live_model:
                    self.assertEqual(report['runtime_selection']['adopted_sites'], [0, 0])
                    self.assertGreater(report['runtime_selection']['stub_uses'], 0)
                    self.assertEqual(report['groups']['policy']['invalid_replays'], 0)
                self.assertGreater(report['groups']['policy']['real_replays'], 0)
                if live_model:
                    self.assertEqual(server.prompts, [])
                    print('LIVE_TYPED_SMOKE=' + json.dumps(dict(
                        status=report['status'], events=[dict(
                            state_id=event['state_id'], variant=event['variant'],
                            adopted=event['adopted'], failure=event.get('failure'))
                            for event in report['events']],
                        coverage={name: group['coverage']['changed_lines_hit']
                                  for name, group in report['groups'].items()})))
                else:
                    self.assertEqual(len(server.prompts), 2)
                    self.assertTrue(all('constraints (KQuery):' in prompt and
                                        'input_byte[1]:' in prompt for prompt in server.prompts))
                self.assertEqual(len({event['state_id'] for event in report['events']}), 2)
                self.assertEqual({event['variant'] for event in report['events']}, {0, 1})
                self.assertEqual(len({event['export_sequence'] for event in report['events']}), 2)
                self.assertEqual(len({event['context'].split('constraints (KQuery):', 1)[1]
                                      for event in report['events']}), 2)
                self.assertEqual(report['groups']['baseline']['coverage']['changed_lines_total'], 1)
                self.assertEqual(report['groups']['baseline']['coverage']['changed_lines_hit'], 1)
                if not live_model:
                    self.assertEqual(report['groups']['policy']['coverage']['changed_lines_hit'], 1)
                    with patch.dict(os.environ, environment):
                        compiled = experiment(root / 'compiled-c', 30, str(repo), commit,
                                              ['target.c', 'dependency.c', 'harness.c'],
                                              state_aware_klee=Path('/tmp/oda-klee-build/bin/klee'),
                                              typed=True, compiled_c=True)
                    self.assertEqual(compiled['status'], 'provisional')
                    self.assertEqual(compiled['runtime_selection']['stub_uses'], 2)
                    self.assertEqual(compiled['groups']['policy']['invalid_replays'], 0)
                    self.assertEqual(compiled['groups']['policy']['coverage']['changed_lines_hit'], 1)
                    self.assertEqual(len(server.prompts), 4)
                (repo / 'dependency.c').write_text(DEPENDENCY.replace(
                    'is_decimal(bytes[index])', "(bytes[index] >= '0' && bytes[index] <= '9')"))
                (repo / 'target.c').write_text(TARGET.replace('return 7;', 'return 8;'))
                subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
                subprocess.run(['git', 'commit', '-qm', 'changed dependency and target'], cwd=repo, check=True)
                next_commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
                without_candidate = experiment(root / 'no-candidate', 30, str(repo), next_commit,
                                               ['target.c', 'dependency.c', 'harness.c'],
                                               state_aware_klee=Path('/tmp/oda-klee-build/bin/klee'), typed=True)
                self.assertEqual(without_candidate['status'], 'no_candidate')
                self.assertEqual(without_candidate['candidates'], [])
                self.assertEqual(without_candidate['runtime_selection']['requested_sites'], [])
                self.assertTrue(any(row['reason'] == 'modified dependency subtree'
                                    for row in without_candidate['selection_audit']))
                self.assertGreater(without_candidate['groups']['baseline']['real_replays'], 0)
                evidence_path = os.environ.get('ODA_ONLINE_REAL_MODEL_EVIDENCE')
                if live_model and evidence_path:
                    shutil.copytree(root, Path(evidence_path))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()


if __name__ == '__main__':
    unittest.main()
