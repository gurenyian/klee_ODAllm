"""Checks C-stub branch/store semantics and conservative proof rejection."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import json
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.online_summary.dynamic import discover, instrument
from examples.online_summary.run import execute_klee
from examples.online_summary.run_dynamic import demo_checkout, experiment
from examples.online_summary.stub_request import compile_stub, prove_stub
from oda_commit import Runner, changed_lines


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class StubTests(unittest.TestCase):
    def test_complex_demo_has_multiple_changed_lines_and_two_internal_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            demo_checkout(source, stub=True, complex_demo=True)
            diff = subprocess.run(['git', 'diff', '--unified=0', 'HEAD^', 'HEAD', '--', 'target.c'],
                                  cwd=source, text=True, capture_output=True, check=True).stdout
            changed = changed_lines(diff)
            self.assertGreater(len(changed), 8)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': changed}, stub=True)
            self.assertEqual([candidate['key'] for candidate in candidates],
                             ['dependency.c::complex_update'])
            self.assertEqual(set(candidates[0]['internal_callees']),
                             {'dependency.c::count_low_bits', 'dependency.c::mask_low'})

    def test_changed_return_line_ignores_uncovered_region(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source' / 'target.c'
            source.parent.mkdir()
            source.write_text('int process(void) {\n  if (0)\n    return 100;\n  return 0;\n}\n')
            profiles = root / 'replay' / 'baseline'
            profiles.mkdir(parents=True)
            (profiles / '0.profraw').write_bytes(b'profile')
            runner = Runner(root)
            runner.state = {'config': {'llvm_profdata': 'llvm-profdata-13',
                                       'llvm_cov': 'llvm-cov-13', 'target': 'process'},
                            'target_key': 'target.c::process',
                            'functions': [{'key': 'target.c::process', 'file': 'target.c',
                                           'first_line': 1, 'last_line': 5}],
                            'changes': {'target.c': [3]}}
            exported = {'data': [{'files': [{'filename': str(source),
                                             'segments': [], 'branches': []}]}]}
            shown = 'process:\n    2|      1|  if (0)\n    3|      0|    return 100;\n'
            with patch.object(runner, 'command', side_effect=[{}, {'stdout': json.dumps(exported)},
                                                              {'stdout': shown}]):
                coverage = runner.coverage(root / 'native', 'baseline')
            self.assertEqual(coverage['changed_lines'], [3])
            self.assertEqual(coverage['changed_lines_hit'], 0)

    def test_llvm_show_keeps_else_line_in_same_denominator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source' / 'target.c'
            source.parent.mkdir()
            source.write_text('int process(void) {\n if (0) return 1;\n else return 2;\n}\n')
            runner = Runner(root)
            runner.state = {'config': {'llvm_profdata': 'llvm-profdata-13',
                                       'llvm_cov': 'llvm-cov-13', 'target': 'process'},
                            'target_key': 'target.c::process',
                            'functions': [{'key': 'target.c::process', 'file': 'target.c',
                                           'first_line': 1, 'last_line': 4}],
                            'changes': {'target.c': [3]}}
            exported = {'data': [{'files': [{'filename': str(source), 'branches': []}]}]}
            hits = []
            for label, count in (('baseline', 0), ('policy', 1)):
                profiles = root / 'replay' / label
                profiles.mkdir(parents=True)
                (profiles / '0.profraw').write_bytes(b'profile')
                shown = f'process:\n    3|      {count}| else return 2;\n'
                with patch.object(runner, 'command', side_effect=[{}, {'stdout': json.dumps(exported)},
                                                                  {'stdout': shown}]):
                    coverage = runner.coverage(root / 'native', label)
                self.assertEqual(coverage['changed_lines_total'], 1)
                hits.append(coverage['changed_lines_hit'])
            self.assertEqual(hits, [0, 1])

    def candidate(self, directory):
        source = directory / 'source'
        source.mkdir()
        for name in ('target.c', 'dependency.c'):
            shutil.copyfile(ROOT / 'examples/online_summary/stub_fixture' / name, source / name)
        functions, candidates = discover(source, ['target.c', 'dependency.c'],
                                         'target.c::process', {'target.c': [9]}, stub=True)
        leaf = next(row for row in functions if row['key'] == 'dependency.c::leaf_update')
        self.assertTrue(leaf['reachable'])
        self.assertTrue(leaf['relevant_reasons'])
        self.assertFalse(leaf['protected'])
        self.assertTrue(leaf['leaf'])
        self.assertEqual(leaf['signature'], 'int (unsigned int, unsigned int *)')
        self.assertEqual([row['name'] for row in candidates], ['complex_update'])
        self.assertEqual(candidates[0]['internal_callees'], ['dependency.c::count_low_bits'])
        self.assertIn('count_low_bits', candidates[0]['support_sources']['dependency.c::count_low_bits'])
        return source, candidates[0]

    def test_leaf_is_not_selected_and_changed_helper_is_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            source, candidate = self.candidate(Path(directory))
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [9]}, stub=True)
            self.assertEqual([row['key'] for row in candidates], [candidate['key']])
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [9], 'dependency.c': [7]}, stub=True)
            self.assertEqual(candidates, [])

    def test_external_only_call_is_not_an_internal_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _ = self.candidate(Path(directory))
            dependency = source / 'dependency.c'
            dependency.write_text('extern unsigned external_bits(unsigned input);\n' +
                                  'int leaf_update(unsigned input, unsigned *output)\n'
                                  '{ *output = input; return 0; }\n' +
                                  'int complex_update(unsigned input, unsigned *output)\n'
                                  '{ *output = external_bits(input); return (int)(input & 1u); }\n')
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [9]}, stub=True)
            self.assertEqual(candidates, [])

    def test_branch_and_memory_write_prove_for_all_symbolic_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, candidate = self.candidate(root)
            body = '''int complex_update(unsigned input, unsigned *output) {
    if (input & 8u) *output = ((input >> 3) & 1u) + ((input >> 2) & 1u) +
                             ((input >> 1) & 1u) + (input & 1u);
    else *output = ((input >> 3) & 1u) + ((input >> 2) & 1u) +
                   ((input >> 1) & 1u) + (input & 1u);
    return (int)(input & 1u);
}'''
            program = compile_stub(body, candidate)
            self.assertIn(22, [value >> 32 for value in program])
            self.assertIn(20, [value >> 32 for value in program])
            policy = root / 'policy'
            instrument(source, ['dependency.c'], [candidate], policy, True, False, True)
            self.assertIn('oda_online_stub_eval(0u, input, output',
                          (policy / 'dependency.c').read_text())
            if Path('/tmp/oda-klee-build/bin/klee').exists():
                with patch.dict('os.environ', ODA_STATE_AWARE_KLEE='/tmp/oda-klee-build/bin/klee'):
                    self.assertTrue(prove_stub(candidate, program, 15)['complete'])

    def test_wrong_memory_effect_and_unsafe_stub_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            _, candidate = self.candidate(Path(directory))
            wrong = 'int complex_update(unsigned input, unsigned *output) { *output = 0; return (int)(input & 1u); }'
            program = compile_stub(wrong, candidate)
            if Path('/tmp/oda-klee-build/bin/klee').exists():
                with patch.dict('os.environ', ODA_STATE_AWARE_KLEE='/tmp/oda-klee-build/bin/klee'):
                    with self.assertRaisesRegex(ValueError, 'equivalence proof'):
                        prove_stub(candidate, program, 15)
            with self.assertRaises(ValueError):
                compile_stub('int complex_update(unsigned input, unsigned *output) { '
                             'output[1] = input; return 0; }', candidate)

    def test_zero_tests_after_watchdog_are_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'build').mkdir()
            with patch('examples.online_summary.run.subprocess.run', side_effect=
                       subprocess.TimeoutExpired(['klee'], 1, stderr=b'path explosion')):
                result = execute_klee(root, root / 'build', 'baseline', 1, 'klee', {})
            self.assertTrue(result['budget_exhausted'])
            self.assertEqual(result['tests'], 0)
            self.assertEqual(result['exit_code'], -1)
            self.assertIn('path explosion', (root / 'klee/baseline.stderr').read_text())

    @unittest.skipUnless(shutil.which('llvm-link-13') and
                         Path('/snap/klee/current/usr/local/bin/klee').exists(), 'KLEE required')
    def test_censored_baseline_does_not_prevent_policy_and_report(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'run'

            def group_execution(root, build, group, budget, klee, environment):
                if group == 'baseline':
                    return dict(started=0, finished=30, seconds=30, exit_code=-1, errors=[],
                                tests=0, command=['klee'], watchdog_timeout=True,
                                budget_exhausted=True)
                return execute_klee(root, build, group, budget, klee, environment)

            with patch('examples.online_summary.run_dynamic.execute_klee', side_effect=group_execution):
                report = experiment(output, 30, min_hits=64)
            self.assertEqual(report['status'], 'partial')
            self.assertEqual(report['groups']['baseline']['termination'], 'budget_exhausted')
            self.assertTrue(report['groups']['baseline']['censored'])
            self.assertEqual(report['groups']['baseline']['coverage']['changed_lines_hit'], 0)
            self.assertGreater(report['groups']['policy']['real_replays'], 0)


if __name__ == '__main__':
    unittest.main()
