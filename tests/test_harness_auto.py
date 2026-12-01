"""Harness guards and real KLEE/replay repair tests; fixtures are not LLM evidence."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_auto import (HarnessBuilder, assemble, build_thread_model, check_ast, check_candidate,
                          changed_region_focus, context_source_order, fixture_inventory,
                          parse_reply, prioritize_headers, prompt_context, related_test_files,
                          target_test_examples,
                          repairable_allocator_model_error,
                          verify_generation, zero_return_observed)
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
    def test_zero_return_requires_first_observed_target_result(self):
        context = dict(CONTEXT, target=dict(name='process'), require_zero_return=True)
        check_candidate(candidate(), context)
        wrong_observation = candidate()
        wrong_observation['observation_code'] = (
            'oda_observe(&input, sizeof(input)); oda_observe(&result, sizeof(result));')
        with self.assertRaisesRegex(ValueError, 'first observation'):
            check_candidate(wrong_observation, context)
        self.assertFalse(zero_return_observed([dict(valid=True, stdout='ODA:ffffffff\n')]))
        self.assertFalse(zero_return_observed([dict(valid=False, stdout='ODA:00000000\n')]))
        self.assertTrue(zero_return_observed([dict(valid=True, stdout='ODA:ffffffff\n'),
                                              dict(valid=True, stdout='ODA:00000000\n')]))

    @unittest.skipUnless(shutil.which('clang-13') and shutil.which('llvm-profdata-13') and
                         shutil.which('llvm-cov-13'), 'LLVM 13 profile tools required')
    def test_native_coverage_reset_excludes_seed_call(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'sample.c'
            source.write_text('''#include "oda_harness.h"
int process(int input) {
    if (input) return 7;
    return 0;
}
int main(void) {
    process(1);
    oda_harness_measure_begin();
    return process(0);
}
''')
            executable = root / 'sample'
            subprocess.run(['clang-13', '-DODA_NATIVE', '-fprofile-instr-generate',
                            '-fcoverage-mapping', '-I' + str(ROOT / 'include'),
                            '-I/snap/klee/current/usr/local/include', str(source),
                            '-o', str(executable)], check=True)
            raw = root / 'sample.profraw'
            subprocess.run([str(executable)], check=True,
                           env=dict(os.environ, LLVM_PROFILE_FILE=str(raw)))
            merged = root / 'sample.profdata'
            subprocess.run(['llvm-profdata-13', 'merge', str(raw), '-o', str(merged)], check=True)
            exported = subprocess.run(['llvm-cov-13', 'export', str(executable),
                                       '-instr-profile=' + str(merged)], check=True,
                                      text=True, capture_output=True)
            files = json.loads(exported.stdout)['data'][0]['files']
            segments = next(item['segments'] for item in files
                            if item['filename'] == str(source))
            self.assertTrue(any(segment[0] == 3 and segment[2] == 0 for segment in segments))
            self.assertTrue(any(segment[0] == 4 and segment[2] == 1 for segment in segments))

    def test_static_callback_helper_keeps_one_measured_target_call(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'callback.h').write_text(
                'int process(unsigned input, int (*callback)(unsigned, void *), void *payload);\n')
            value = candidate()
            value['includes'] = ['callback.h']
            value['helper_code'] = ('static int oda_harness_count(unsigned value, void *payload) '
                                    '{ *(unsigned *)payload += value; return 0; }')
            value['setup_code'] = 'unsigned input; unsigned count = 0; int result;'
            value['call_code'] = 'result = process(input, oda_harness_count, &count);'
            value['observation_code'] = ('oda_observe(&result, sizeof(result)); '
                                         'oda_observe(&count, sizeof(count));')
            value['source_evidence'] = [dict(file='callback.h',
                quote='int process(unsigned input, int (*callback)(unsigned, void *), void *payload);',
                reason='Source callback signature')]
            check_candidate(value, dict(files={'callback.h': dict(text=(root / 'callback.h').read_text())}))
            code = assemble(value, 8)
            (root / 'harness.c').write_text(code)
            ast = subprocess.run(['clang-13', '-I' + str(ROOT / 'include'),
                                  '-I/snap/klee/current/usr/local/include', '-I' + str(root),
                                  '-Xclang', '-ast-dump=json', '-fsyntax-only',
                                  str(root / 'harness.c')], check=True, text=True,
                                 capture_output=True)
            check_ast(json.loads(ast.stdout), root / 'harness.c', 'process', {'process'})
            value['helper_code'] = value['helper_code'].replace('return 0;',
                'process(value, 0, payload); return 0;')
            (root / 'harness.c').write_text(assemble(value, 8))
            ast = subprocess.run(['clang-13', '-I' + str(ROOT / 'include'),
                                  '-I/snap/klee/current/usr/local/include', '-I' + str(root),
                                  '-Xclang', '-ast-dump=json', '-fsyntax-only',
                                  str(root / 'harness.c')], check=True, text=True,
                                 capture_output=True)
            with self.assertRaisesRegex(ValueError, 'unsupported or target call'):
                check_ast(json.loads(ast.stdout), root / 'harness.c', 'process', {'process'})

    def test_concrete_seed_is_before_symbolic_measured_call(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'project.h').write_text('int process(unsigned input);\n')
            value = candidate()
            value['seed_code'] = 'if (input != 0) result = process(7u);'
            value['setup_code'] = 'unsigned input = 1; int result;'
            value['source_evidence'].append(dict(file='tests/process.c',
                quote='process(7u);', reason='Test seeds state with the target.'))
            context = dict(target=dict(name='process'), files={
                'project.h': dict(text='int process(unsigned input);', role='header_or_caller'),
                'tests/process.c': dict(text='process(7u);', role='test_or_fixture')})
            check_candidate(value, context)
            (root / 'harness.c').write_text(assemble(value, 8))
            ast = subprocess.run(['clang-13', '-I' + str(ROOT / 'include'),
                                  '-I/snap/klee/current/usr/local/include', '-I' + str(root),
                                  '-Xclang', '-ast-dump=json', '-fsyntax-only',
                                  str(root / 'harness.c')], check=True, text=True,
                                 capture_output=True)
            check_ast(json.loads(ast.stdout), root / 'harness.c', 'process', {'process'})
            value['seed_code'] = 'result = process(oda_input[0]);'
            with self.assertRaisesRegex(ValueError, 'concrete'):
                check_candidate(value, context)

    def test_allocator_model_limit_is_repairable_but_source_fault_is_not(self):
        self.assertTrue(repairable_allocator_model_error(
            'src/util/allocators/stdalloc.c', 'Error: concretized symbolic size'))
        self.assertFalse(repairable_allocator_model_error(
            'src/libgit2/index.c', 'Error: concretized symbolic size'))
        self.assertFalse(repairable_allocator_model_error(
            'src/util/allocators/stdalloc.c', 'Error: out of bound pointer'))

    def test_header_priority_follows_direct_and_transitive_includes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'target.c').write_text('#include "outer.h"\n')
            (root / 'outer.h').write_text('#include "state.h"\n')
            (root / 'state.h').write_text('struct state { int value; };\n')
            (root / 'other.h').write_text('int other;\n')
            names = ['other.h', 'outer.h', 'state.h']
            self.assertEqual(prioritize_headers(root / 'target.c', names, root),
                             ['outer.h', 'state.h', 'other.h'])

    def test_target_test_examples_preserve_repeated_calls(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'test.c').write_text('void test_overwrite(void) {\n  process(1);\n  process(2);\n}\n')
            examples = target_test_examples(root, ['test.c'], 'process')
            self.assertEqual(len(examples), 2)
            self.assertIn('process(2)', examples[0]['excerpt'])
            self.assertEqual(examples[0]['test_case'], 'test_overwrite')
            self.assertEqual(examples[0]['calls_in_test_case'], 2)

    def test_prompt_context_omits_redundant_function_inventory(self):
        context = dict(target={'source': 'int process(void) { return 0; }'},
                       functions=[{'source': 'unrelated'}], caller_functions=[], files={})
        packed = prompt_context(context)
        self.assertEqual(packed['target'], context['target'])
        self.assertNotIn('functions', packed)
        self.assertNotIn('caller_functions', packed)

    def test_prompt_context_keeps_reachable_code_and_real_constructor(self):
        functions = [dict(key='target.c::process', name='process', file='target.c', source='int process(void) { return read(); }',
                          edges=['dep.c::read'], first_line=1),
                     dict(key='dep.c::read', name='read', file='dep.c', source='int read(void) { return 1; }',
                          edges=[], first_line=1),
                     dict(key='dep.c::object_alloc', name='object_alloc', file='dep.c', source='int object_alloc(void) { return 0; }',
                          edges=[], first_line=2),
                     dict(key='dep.c::unrelated', name='unrelated', file='dep.c', source='int unrelated(void) { return 0; }',
                          edges=[], first_line=3),
                     dict(key='dep.c::caller', name='caller', file='dep.c',
                          source='int caller(void) { return process(); }', edges=[], first_line=4)]
        context = dict(target=functions[0], functions=functions, caller_functions=[functions[4]], files={
            'target.c': dict(role='translation_unit', text='\n'.join(f['source'] for f in functions[:1])),
            'dep.c': dict(role='translation_unit', text='\n'.join(f['source'] for f in functions[1:])),
            'dep.h': dict(role='header_or_caller', text='int read(void);')})
        packed = prompt_context(context)
        self.assertIn('int read(void)', packed['files']['dep.c']['text'])
        self.assertIn('int object_alloc(void)', packed['files']['dep.c']['text'])
        self.assertIn('int caller(void)', packed['files']['dep.c']['text'])
        self.assertNotIn('unrelated', packed['files']['dep.c']['text'])
        self.assertEqual(packed['files']['dep.h']['text'], 'int read(void);')
        value = candidate()
        value['source_evidence'] = [dict(file='dep.c', quote='int unrelated(void)', reason='Hidden code')]
        with self.assertRaisesRegex(ValueError, 'not present') as error:
            check_candidate(value, context)
        self.assertIn('int unrelated(void)', str(error.exception))

    def test_prompt_context_keeps_allocator_initial_state(self):
        source = '/* allocations fail before init */\nint allocator = 0;\nint allocator_global_init(void) { return 1; }\n'
        function = dict(key='alloc.c::allocator_global_init', name='allocator_global_init',
                        file='alloc.c', source='int allocator_global_init(void) { return 1; }',
                        begin=source.index('int allocator_global_init'), first_line=3, edges=[])
        packed = prompt_context(dict(target={}, functions=[function], files={
            'alloc.c': dict(role='translation_unit', text=source)}))
        self.assertIn('allocations fail before init', packed['files']['alloc.c']['text'])
        self.assertIn('allocator_global_init', packed['files']['alloc.c']['text'])

    def test_generated_feature_header_identifies_no_thread_tls(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'git2_features.h'
            path.write_text('/* #undef GIT_THREADS */\n/* #undef GIT_THREADS_PTHREADS */\n')
            result = build_thread_model(['-I' + temp])
            self.assertEqual(result['threads'], 'disabled')
            self.assertEqual(result['evidence_line'], '/* #undef GIT_THREADS */')
            path.write_text('#define GIT_THREADS 1\n')
            self.assertEqual(build_thread_model(['-I' + temp])['threads'], 'enabled')

    def test_condition_dependency_sources_precede_unrelated_sources(self):
        target = dict(file='target.c', condition_edges=['pack.c::read'])
        self.assertEqual(context_source_order(target, ['target.c', 'other.c', 'pack.c']),
                         (['pack.c'], ['other.c']))
        functions = [dict(key='pack.c::read', edges=['window.c::open'])]
        self.assertEqual(context_source_order(target,
            ['target.c', 'other.c', 'pack.c', 'window.c'], functions),
            (['pack.c', 'window.c'], ['other.c']))

    def test_related_tests_supply_only_existing_fixture_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            test = root / 'tests/libgit2/pack/limits.c'
            test.parent.mkdir(parents=True)
            test.write_text('cl_fixture("sample.pack"); cl_fixture("missing.pack");')
            resource = root / 'tests/resources/sample.pack'
            resource.parent.mkdir(parents=True)
            resource.write_bytes(b'PACK')
            (resource.parent / 'sample.idx').write_bytes(b'INDX')
            selected = related_test_files(root, ['src/libgit2/pack.c'], [], 2)
            self.assertEqual(selected, ['tests/libgit2/pack/limits.c'])
            self.assertEqual(fixture_inventory(root, selected), [dict(
                path='tests/resources/sample.pack', bytes=4, prefix_hex='5041434b',
                companions=['tests/resources/sample.idx'],
                companion_metadata=[dict(path='tests/resources/sample.idx', bytes=4)],
                cited_by='tests/libgit2/pack/limits.c')])

    def test_related_tests_match_separator_variants_of_source_stem(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            test = root / 'tests/libgit2/graph/commitgraph.c'
            test.parent.mkdir(parents=True)
            test.write_text('cl_fixture("testrepo.git");')
            self.assertEqual(related_test_files(
                root, ['src/libgit2/commit_graph.c'], [], 2),
                ['tests/libgit2/graph/commitgraph.c'])

    def test_related_tests_find_static_parser_by_source_component_and_changed_name(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / 'tests/libgit2/config'
            directory.mkdir(parents=True)
            (directory / 'read.c').write_text('void test_config_read__multiline_quotes(void) { cl_fixture("config/config22"); }')
            (directory / 'other.c').write_text('void test_config_other(void) {}')
            selected = related_test_files(root, ['src/libgit2/config_parse.c'], [], 1,
                                          ['parse_multiline_variable'])
            self.assertEqual(selected, ['tests/libgit2/config/read.c'])

    def test_paired_fixture_precedes_unpaired_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            test = root / 'tests/pack.c'
            test.parent.mkdir(parents=True)
            test.write_text('"single.pack" "paired.idx"')
            resources = root / 'tests/resources'
            resources.mkdir()
            (resources / 'single.pack').write_bytes(b'PACK')
            (resources / 'paired.idx').write_bytes(b'INDEX')
            (resources / 'paired.pack').write_bytes(b'PACK')
            selected = fixture_inventory(root, ['tests/pack.c'], 1)
            self.assertEqual(selected[0]['path'], 'tests/resources/paired.idx')
            self.assertEqual(selected[0]['companions'], ['tests/resources/paired.pack'])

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

    def test_constructor_propagates_symbolic_input_into_pointer_argument(self):
        value = candidate()
        value['setup_code'] = 'struct Holder holder; unsigned char data[1]; int result;'
        value['input_code'] = 'data[0] = oda_input[0]; initialize(&holder, data);'
        value['call_code'] = 'result = process(&holder);'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'harness.c'
            code = assemble(value, 1).replace('#include "oda_harness.h"', '''
typedef unsigned long size_t;
struct Holder { const unsigned char *data; };
void klee_make_symbolic(void *, size_t, const char *);
void oda_observe(const void *, size_t);
void initialize(struct Holder *, const unsigned char *);
int process(struct Holder *);''').replace('#include "project.h"', '')
            path.write_text(code)
            tree = json.loads(subprocess.check_output(
                ['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(path)]))
            check_ast(tree, path, 'process', {'process', 'initialize'})

    def test_flexible_array_structure_on_stack_is_rejected(self):
        value = candidate()
        value['setup_code'] = 'struct Flex object; unsigned input; int result;'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'harness.c'
            code = assemble(value, 1).replace('#include "oda_harness.h"', '''
typedef unsigned long size_t;
struct Flex { int length; char data[]; };
void klee_make_symbolic(void *, size_t, const char *);
void oda_observe(const void *, size_t);
int process(unsigned);''').replace('#include "project.h"', '')
            path.write_text(code)
            tree = json.loads(subprocess.check_output(
                ['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(path)]))
            with self.assertRaisesRegex(ValueError, 'Flexible-array'):
                check_ast(tree, path, 'process', {'process'})

    def test_raw_heap_allocation_of_flexible_array_is_rejected(self):
        value = candidate()
        value['setup_code'] = 'struct Flex *object; unsigned input; int result;'
        value['input_code'] = 'object = calloc(1, sizeof(struct Flex) + 1); input = oda_input[0];'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'harness.c'
            code = assemble(value, 1).replace('#include "oda_harness.h"', '''
typedef unsigned long size_t;
struct Flex { int length; char data[]; };
void *calloc(size_t, size_t);
void klee_make_symbolic(void *, size_t, const char *);
void oda_observe(const void *, size_t);
int process(unsigned);''').replace('#include "project.h"', '')
            path.write_text(code)
            tree = json.loads(subprocess.check_output(
                ['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(path)]))
            with self.assertRaisesRegex(ValueError, 'real constructor'):
                check_ast(tree, path, 'process', {'process'})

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

    def test_context_budget_keeps_direct_test_and_startup_order(self):
        root = Path(self.temp.name) / 'context-priority'
        manifest = create(root / 'project', 90)
        repo = root / 'project'
        (repo / 'project.h').write_text('int process(unsigned input);\n' + '/* extra */\n' * 1000)
        test = repo / 'tests/process.c'
        test.parent.mkdir()
        test.write_text('int check_process(void) { return process(12); }\n')
        startup = repo / 'src/libgit2/libgit2.c'
        startup.parent.mkdir(parents=True)
        startup.write_text('/* startup order: git_runtime_init(init_fns, 2) */\n')
        subprocess.check_call(['git', '-C', str(repo), 'add', '.'])
        subprocess.check_call(['git', '-C', str(repo), 'commit', '--amend', '--no-edit', '-q'])
        config = load(manifest)
        config['commit'] = subprocess.check_output(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
        config['harness_options'] = dict(context_chars=2000)
        save(manifest, config)
        builder = HarnessBuilder(root / 'harness')
        builder.prepare(manifest, {})
        context = builder.context()
        self.assertIn('tests/process.c', prompt_context(context)['files'])
        self.assertIn('src/libgit2/libgit2.c', prompt_context(context)['files'])
        self.assertEqual(context['files']['src/libgit2/libgit2.c']['role'], 'startup_reference')
        self.assertIn('project.h', context['omitted_context_files'])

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

    def test_valid_harness_with_one_test_and_no_changed_probe_lines_can_continue(self):
        builder = self.make_builder('short-probe-headroom')
        self.install_fixture(candidate(), builder)
        original_tests = builder.runner.tests
        with patch.object(builder.runner, 'tests', side_effect=lambda probe: original_tests(probe)[:1]), \
             patch.object(builder.runner, 'coverage', return_value=dict(
                 target_lines_hit=1, changed_lines_hit=0, changed_lines_total=2,
                 all_dependencies_real=True)):
            self.assertEqual(builder.validate(), 0)
        self.assertEqual(builder.state['validation']['concrete_inputs'], 1)
        self.assertEqual(builder.state['validation']['coverage']['changed_lines_hit'], 0)

    def test_required_changed_line_rejects_shallow_harness_then_accepts_repair(self):
        builder = self.make_builder('required-reachability')
        line = builder.context()['changed_region']['actionable_lines'][0]
        builder.state['options']['required_changed_lines'] = [line]
        self.install_fixture(candidate(), builder)
        shallow = dict(target_lines_hit=1, changed_lines_hit=0,
                       changed_lines_total=1, changed_lines_covered=[], all_dependencies_real=True)
        with patch.object(builder.runner, 'coverage', return_value=shallow):
            self.assertEqual(builder.validate(), 2)
        self.assertIn(str(line), builder.state['feedback']['reason'])
        self.assertEqual(builder.state['stage'], 'needs_repair')
        self.install_fixture(candidate(), builder)
        reached = dict(shallow, changed_lines_hit=1, changed_lines_covered=[line])
        with patch.object(builder.runner, 'coverage', return_value=reached):
            self.assertEqual(builder.validate(), 0)
        self.assertEqual(builder.state['validation']['required_changed_lines'], [line])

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

    def test_pre_symbolic_setup_error_allows_harness_repair(self):
        builder = self.make_builder('setup-error')
        value = candidate()
        value['setup_code'] = 'volatile int *bad = 0; int unused = *bad; unsigned input; int result;'
        self.install_fixture(value, builder)
        self.assertEqual(builder.validate(), 2)
        self.assertEqual(builder.state['stage'], 'needs_repair')
        self.assertFalse(builder.state['feedback']['automatic_repair_stopped_for_real_source_error'])
        self.assertEqual(builder.state['feedback']['klee_errors'][0]['input_objects'], [])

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
