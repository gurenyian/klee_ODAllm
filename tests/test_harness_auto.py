"""Harness guards and real KLEE/replay repair tests; fixtures are not LLM evidence."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_auto import (HarnessBuilder, assemble, check_ast, check_candidate,
                          changed_region_focus, parse_reply, verify_generation)
from oda_commit import ROOT, Runner, digest, load, save
from examples.simple_commit.create_demo import create


def candidate():
    return dict(includes=['project.h'], setup_code='unsigned input; int result;',
        input_code='input = oda_input[0] & 15u;', call_code='result = process(input);',
        observation_code='oda_observe(&result, sizeof(result));', cleanup_code='',
        input_contract='Input low four bits, 0..15; observe real process return.',
        source_evidence=[dict(file='project.h', quote='int process(unsigned input);',
                              reason='Real target signature.')], unknowns=[])


CONTEXT = dict(files={'project.h': dict(text='int process(unsigned input);\n')})


class HarnessContractTests(unittest.TestCase):
    def test_changed_region_focus_marks_only_actual_changed_lines(self):
        target = dict(first_line=10, source='int process(void)\n{\n    /* reason */\n    if (ready)\n        return 1;\n    return 0;\n}\n')
        focus = changed_region_focus(target, [12, 13, 40], radius=1)
        self.assertEqual(focus['changed_lines'], [12, 13])
        self.assertEqual(focus['actionable_lines'], [13])
        self.assertEqual([(row['line'], row['changed']) for row in focus['excerpt']],
                         [(11, False), (12, True), (13, True), (14, False)])
        self.assertFalse(focus['truncated'])

    def test_changed_region_focus_ignores_multiline_comments_but_not_strings(self):
        target = dict(first_line=20, source='int process(void)\n{\n    /* note\n       continued */\n    if (name == "/* data */")\n        return 1;\n}\n')
        focus = changed_region_focus(target, [22, 23, 24, 25])
        self.assertEqual(focus['actionable_lines'], [24, 25])

    def test_probe_external_warning_requires_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as temp:
            runner = Runner(temp)
            runner.state['config'] = dict(klee='klee', libc='klee', max_tests=1)
            runner.command = lambda *args, **kwargs: dict(
                stdout='KLEE: WARNING ONCE: calling external: example()\n', stderr='',
                watchdog_timeout=False, exit_code=0)
            with self.assertRaisesRegex(RuntimeError, 'Invalid KLEE execution'):
                runner.klee('program.bc', 'strict-probe', 1)
            allowed = runner.klee('program.bc', 'allowed-probe', 1,
                                  allow_external_calls=True)
            self.assertEqual(allowed['external_calls'], ['example'])

    def test_unknowns_and_bad_initialization_report_all_feedback(self):
        value = candidate()
        value.update(setup_code='unsigned input = oda_input[0];', input_code='', unknowns=['missing constructor'])
        with self.assertRaises(ValueError) as error:
            check_candidate(value, CONTEXT)
        self.assertIn('missing constructor', str(error.exception))
        self.assertIn('BEFORE oda_input', str(error.exception))
        self.assertIn('input_code must', str(error.exception))

    def test_fabricated_evidence_and_early_exits_are_rejected(self):
        value = candidate()
        value['source_evidence'][0]['quote'] = 'nonexistent constructor'
        with self.assertRaisesRegex(ValueError, 'not present'):
            check_candidate(value, CONTEXT)
        for code in ['klee_assume(input == 1);', 'return 0;', 'if(input) abort();', '#define process(x) 0']:
            value = candidate()
            value['input_code'] += code
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, 'Forbidden'):
                check_candidate(value, CONTEXT)

    def test_validated_policy_cannot_change_input_or_observations(self):
        value = candidate()
        frozen = check_candidate(value, CONTEXT)
        for field, text in [('input_code', 'input = oda_input[0] & 1u;'),
                            ('call_code', 'result = process(0);'), ('observation_code', ''),
                            ('input_contract', 'Only one input.')]:
            edited = copy.deepcopy(value)
            edited[field] = text
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'frozen'):
                check_candidate(edited, CONTEXT, frozen)

    def test_non_object_response_rejected(self):
        with self.assertRaisesRegex(ValueError, 'JSON object'):
            parse_reply('[]')


@unittest.skipUnless(shutil.which('clang-13'), 'clang-13 required')
class HarnessASTTests(unittest.TestCase):
    def analyze(self, value, trailer=''):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'harness.c'
            # Standalone declarations avoid needing KLEE for AST-only tests.
            code = assemble(value, 1).replace('#include "oda_harness.h"', '''
typedef unsigned long size_t;
void klee_make_symbolic(void *, size_t, const char *);
void oda_observe(const void *, size_t);
int process(unsigned);''').replace('#include "project.h"', '')
            path.write_text(code + trailer)
            tree = json.loads(subprocess.check_output(['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(path)]))
            check_ast(tree, path, 'process', {'process'})

    def test_valid_direct_call_with_assigned_observed_return(self):
        self.analyze(candidate())

    def test_constant_target_arguments_rejected(self):
        value = candidate()
        value['call_code'] = 'result = process(0);'
        with self.assertRaisesRegex(ValueError, 'dataflow'):
            self.analyze(value)

    def test_symbolic_assignment_after_target_is_not_input_evidence(self):
        value = candidate()
        value['setup_code'] = 'unsigned input = 0; int result;'
        value['input_code'] = ''
        value['cleanup_code'] = 'input = oda_input[0];'
        with self.assertRaisesRegex(ValueError, 'dataflow'):
            self.analyze(value)

    def test_conditional_and_short_circuit_target_rejected(self):
        for code in ['if(input) result = process(input);', 'input && (result = process(input));']:
            value = candidate()
            value['call_code'] = code
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, 'unconditionally'):
                self.analyze(value)

    def test_discarded_or_unobserved_return_rejected(self):
        for field, code in [('call_code', 'process(input);'),
                            ('observation_code', 'oda_observe(&input, sizeof(input));')]:
            value = candidate()
            value[field] = code
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'return'):
                self.analyze(value)

    def test_observation_before_target_rejected(self):
        value = candidate()
        value['input_code'] += 'oda_observe(&input, sizeof(input));'
        with self.assertRaisesRegex(ValueError, 'follow'):
            self.analyze(value)

    def test_replacement_function_rejected(self):
        with self.assertRaisesRegex(ValueError, 'only main'):
            self.analyze(candidate(), '\nint injected(void){return 0;}\n')


@unittest.skipUnless(Path('/snap/bin/klee').exists() and shutil.which('clang-13'), 'WSL KLEE/LLVM required')
class HarnessPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT / 'evidence').mkdir(exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(prefix='oda-harness-test-', dir=ROOT / 'evidence')
        root = Path(cls.temp.name)
        cls.manifest = create(root / 'project', 90)
        config = load(cls.manifest)
        config.update(harness='auto', max_candidates=0, input_contract=None,
                      harness_options=dict(max_input_bytes=1, max_attempts=3, budget_seconds=60, probe_seconds=2))
        save(cls.manifest, config)
        cls.builder = HarnessBuilder(root / 'harness')
        cls.builder.prepare(cls.manifest, {})

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def install_fixture(self, value, builder=None):
        builder = builder or self.builder
        attempt = builder.state['attempts'] + 1
        directory = builder.out / 'attempts' / str(attempt)
        raw, prompt = json.dumps(value), 'TEST FIXTURE: not a model request'
        save(directory / 'candidate.json', value)
        (directory / 'response.txt').write_text(raw)
        (directory / 'prompt.txt').write_text(prompt)
        save(directory / 'receipt.json', dict(fresh_request=False, test_fixture=True, failure=None,
            response_id='test-fixture', response_sha256=digest(raw), prompt_sha256=digest(prompt)))
        builder.state.update(attempts=attempt, stage='candidate_ready')
        builder.runner.checkpoint()

    def test_context_repair_real_validation_and_provenance_guards(self):
        builder = self.builder
        context = builder.context()
        self.assertTrue(context['changed_region']['changed_lines'])
        self.assertTrue(any(row['changed'] for row in context['changed_region']['excerpt']))
        self.assertIn('project.h', context['files'])
        self.assertIn('project.h', [p for p in context['files'] if context['files'][p]['role'] == 'header_or_caller'])
        value = candidate()
        value['setup_code'] = 'unknown_type input; int result;'
        self.install_fixture(value)
        self.assertEqual(builder.validate(), 2)
        self.assertEqual(builder.state['stage'], 'needs_repair')
        self.assertNotIn('frozen_policy', builder.state)
        self.assertTrue(builder.state['feedback']['recent_stderr'])
        self.assertFalse((builder.out / 'generated-experiment.json').exists())
        self.install_fixture(candidate())
        self.assertEqual(builder.validate(), 0)
        result = load(builder.out / 'summary.json')
        self.assertEqual(builder.state['frozen_policy'], check_candidate(candidate(), context))
        self.assertGreater(result['validation']['concrete_inputs'], 0)
        self.assertTrue(result['validation']['coverage']['all_dependencies_real'])
        config = load(builder.out / 'generated-experiment.json')
        # Controlled responses must never be presented as real model provenance.
        with self.assertRaisesRegex(ValueError, 'receipt/provenance'):
            verify_generation(config['harness_generation'], builder.out / 'harness.c', config)
        saved_context = (builder.out / 'context.json').read_bytes()
        try:
            (builder.out / 'context.json').write_bytes(saved_context + b' ')
            with self.assertRaisesRegex(ValueError, 'context changed'):
                builder.context()
        finally:
            (builder.out / 'context.json').write_bytes(saved_context)

    def make_builder(self, name, manifest=None):
        root = Path(self.temp.name)
        config = load(manifest or self.manifest)
        config['harness_options']['max_input_bytes'] = 8
        config_path = root / (name + '.json')
        save(config_path, config)
        builder = HarnessBuilder(root / name)
        builder.prepare(config_path, {})
        return builder

    def test_runtime_out_of_bounds_mapping_is_repairable_before_freeze(self):
        builder = self.make_builder('runtime-repair')
        value = candidate()
        value['setup_code'] = 'unsigned input; int result; unsigned n, i; unsigned char payload[8] = {0};'
        value['input_code'] = '''n = oda_input[0] % 9u;
for (i = 0; i < n; ++i) payload[i] = oda_input[1 + i];
input = payload[0] & 15u;'''
        self.install_fixture(value, builder)
        self.assertEqual(builder.validate(), 2)
        self.assertNotIn('frozen_policy', builder.state)
        feedback = builder.state['feedback']
        self.assertIn('out of bound', feedback['klee_errors'][0]['text'])
        self.assertTrue(feedback['klee_errors'][0]['input_objects'])
        self.assertIn('oda_input[1 + i]', feedback['numbered_harness'])
        self.assertFalse(feedback['automatic_repair_stopped_for_real_source_error'])
        value['input_code'] = '''for (i = 0; i < 8; ++i) payload[i] = oda_input[i];
input = payload[0] & 15u;'''
        self.install_fixture(value, builder)
        self.assertEqual(builder.validate(), 0)
        self.assertEqual(builder.state['frozen_policy']['input_code'], value['input_code'])
        self.assertTrue(builder.state['validation']['coverage']['all_dependencies_real'])

    def test_error_in_real_target_stops_automatic_mapping_repairs(self):
        root = Path(self.temp.name)
        manifest = create(root / 'target-error-project', 90)
        config = load(manifest)
        repo = Path(config['repo'])
        path = repo / 'target.c'
        path.write_text(path.read_text().replace('    int discarded',
            '    if (input == 0) { volatile int *p = 0; return *p; }\n    int discarded'))
        subprocess.check_call(['git', '-C', str(repo), 'add', 'target.c'])
        subprocess.check_call(['git', '-C', str(repo), 'commit', '-qm', 'Controlled real-source failure fixture'])
        config.update(commit=subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip(),
            harness='auto', max_candidates=0, input_contract=None,
            harness_options=dict(max_input_bytes=8, max_attempts=3, budget_seconds=60, probe_seconds=2))
        save(manifest, config)
        builder = self.make_builder('target-error', manifest)
        self.install_fixture(candidate(), builder)
        self.assertEqual(builder.validate(), 1)
        self.assertEqual(builder.state['stage'], 'failed')
        self.assertTrue(builder.state['feedback']['automatic_repair_stopped_for_real_source_error'])
        self.assertIn('target.c', builder.state['feedback']['klee_errors'][0]['text'])
        self.assertFalse((builder.out / 'generated-experiment.json').exists())

    def test_budget_and_attempt_limits_prevent_new_requests(self):
        builder = HarnessBuilder(self.builder.out.parent / 'limits')
        builder.runner.state = dict(stage='needs_repair', seconds=60, attempts=0,
                                   options=dict(budget_seconds=60, max_attempts=3))
        with self.assertRaisesRegex(ValueError, 'budget/attempt'):
            builder.generate()
        builder.state.update(seconds=0, attempts=3)
        with self.assertRaisesRegex(ValueError, 'budget/attempt'):
            builder.generate()


if __name__ == '__main__':
    unittest.main()
