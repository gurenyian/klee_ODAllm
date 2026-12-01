"""Direct offline replacement preserves C declarations beyond generic ABI v1."""

from pathlib import Path
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from examples.online_summary.direct_link import (body_changed, build_policy, clean_body,
    collect_feedback, candidate_feedback, generate, implicated, measured_call_edges,
    budget_costly_callee, checkpoint_function_name, query_payload,
    parse_generated_body, timed_out_callees,
    validation_rejection_feedback, summary_lifecycle)
from examples.online_summary.dynamic import dependency_context
from examples.online_summary.direct_effects import validate_effects


class DirectLinkTest(unittest.TestCase):
    @staticmethod
    def original_fallback(output, build, group, *args, **kwargs):
        directory=output/'klee'/group
        directory.mkdir(parents=True)
        (directory.parent/(group+'.stderr')).write_text('')
        return dict(seconds=1,errors=[],exit_code=0,tests=0,budget_exhausted=False)

    def test_summary_lifecycle_requires_actual_fast_path(self):
        c=dict(key='unit.c::f',name='f',structured_relation_report=dict(status='verified',lifecycle=dict(generated=True)))
        row=summary_lifecycle([c])[c['key']]
        self.assertEqual(row['status'],'verified_not_submitted')
        row=summary_lifecycle([c],'ODA checkpoint loaded f from policy.bc\n',{c['key']:'body'})[c['key']]
        self.assertTrue(row['loaded']);self.assertFalse(row['effective_summary_used'])
        row=summary_lifecycle([c],'ODA_RELATION_FAST unit.c::f:1\n',{c['key']:'body'})[c['key']]
        self.assertTrue(row['effective_summary_used'])
        row=summary_lifecycle([c],'ODA_RELATION_FAST unit.c::foo:1\n',{c['key']:'body'})[c['key']]
        self.assertFalse(row['fast_path_executed'])
        row=summary_lifecycle([c],'ODA checkpoint loaded f from baseline.bc\n')[c['key']]
        self.assertFalse(row['loaded']);self.assertFalse(row['effective_summary_used'])
        row=summary_lifecycle([c],'ODA checkpoint loaded f from /run/baseline.bc\n',{c['key']:'stale body'})[c['key']]
        self.assertFalse(row['loaded'])
    def test_checkpoint_feedback_uses_round_deltas_and_original_function_name(self):
        self.assertEqual(checkpoint_function_name('oda_checkpoint_dependency_round_1'),
                         'dependency')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            klee = root / 'klee'
            for group, queries, solver_time in (
                    ('direct-policy-1', 4, 1000000),
                    ('direct-policy-2', 7, 1750000)):
                directory = klee / group
                directory.mkdir(parents=True)
                with sqlite3.connect(directory / 'run.stats') as database:
                    database.execute('CREATE TABLE stats (Queries INTEGER, '
                        'SolverQueries INTEGER, QueryTime INTEGER, SolverTime INTEGER, '
                        'QueryCacheHits INTEGER, QueryCacheMisses INTEGER, '
                        'Instructions INTEGER, ExternalCalls INTEGER)')
                    database.execute('INSERT INTO stats VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                                     (queries, queries, solver_time, solver_time,
                                      0, queries, queries * 2, 0))
                (klee / (group + '.stderr')).write_text('', encoding='utf-8')
            error = klee / 'direct-policy-2' / 'test000001.ptr.err'
            error.write_text('Stack:\n#0 in oda_checkpoint_dependency_round_1()\n',
                             encoding='utf-8')
            feedback = collect_feedback(root, 'direct-policy-2', dict(
                errors=[error.name], seconds=1,
                checkpoint_previous_group='direct-policy-1'))
            stats = feedback['solver_measurement']['klee_stats']
            self.assertEqual(stats['queries'], 3)
            self.assertEqual(stats['solver_seconds'], 0.75)
            self.assertEqual(feedback['errors'][0]['stack_functions'], ['dependency'])

    def test_checkpoint_mode_resumes_repair_without_second_klee_launch(self):
        from examples.online_summary.direct_link import run_direct
        module = 'examples.online_summary.direct_link.'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'harness.c').write_text('int main(void);', encoding='utf-8')
            (root / 'klee').mkdir()
            candidate = dict(id=0, key='unit.c::dependency', name='dependency',
                             signature='int dependency(int value)',
                             original_body='{ return value + 1; }')
            def result(group):
                (root / 'klee' / group).mkdir()
                (root / 'klee' / (group + '.stderr')).write_text(
                    'ODA site=0 arg=value:1\n', encoding='utf-8')
                return dict(seconds=1.0, errors=[], exit_code=0,
                            budget_exhausted=True, tests=1, entry_paused=True)
            def start(group, live_entry=False):
                self.assertTrue(live_entry)
                (root / 'entry-contracts/captures/entry-1.txt').write_text('fixture')
                return result(group)
            feedback = dict(errors=[], measured_call_edges=[],
                            solver_measurement={'klee_stats': None},
                            klee_budget_exhausted=True, entry_expressions=[])
            with patch(module + 'load_llm_config_from_env', return_value=SimpleNamespace(
                    retries=0, timeout_s=10, max_tokens=100)), \
                    patch(module + 'OpenAICompatLLM'), \
                    patch(module + 'generate', side_effect=[
                        ('{ return value + 1; }', 0.1, None),
                        ('{ return value + 2; }', 0.1, None)]), \
                    patch(module + 'validate_effects', return_value={'status': 'passed'}), \
                    patch(module + 'build_policy'), \
                    patch(module + 'capture_body', return_value='{ return value + 1; }'), \
                    patch(module + 'parse_capture', return_value={'checkpoint_origin': 1}), \
                    patch(module + 'collect_feedback', return_value=feedback), \
                    patch(module + 'implicated', return_value=True), \
                    patch(module + 'execute_klee', return_value=dict(
                        seconds=1.0, errors=[], exit_code=0,
                        budget_exhausted=False, tests=1)) as fresh_klee, \
                    patch(module + 'CheckpointKleeRun') as checkpoint, \
                    patch(module + 'Runner') as runner, \
                    patch('examples.online_summary.run_dynamic.compare_coverage',
                          return_value={}):
                checkpoint.return_value.live = root / 'klee' / 'checkpoint-live'
                checkpoint.return_value.start.side_effect = start
                checkpoint.return_value.process.pid = 123
                checkpoint.return_value.resume.side_effect = lambda _, group, __: result(group)
                checkpoint.return_value.stop.return_value = 0
                runner.return_value.tests.return_value = []
                report = run_direct(root, root, root, [candidate], [], 'harness.c',
                                    'target', {'key': 'target'}, [], 'commit',
                                    100, 2, 'klee', 'clang', root, [], {}, {}, [],
                                    checkpoint_entry=True, live_entry_summary=True)
            self.assertEqual(checkpoint.return_value.start.call_count, 1)
            self.assertEqual(checkpoint.return_value.resume.call_count, 2)
            self.assertEqual(fresh_klee.call_count, 1)  # original baseline only
            self.assertTrue(report['offline_direct_link']['checkpoint_entry'])
            self.assertEqual(report['offline_direct_link']['effective_summary_keys'],
                             [candidate['key']])

    @unittest.skipUnless(shutil.which('clang-13'), 'clang-13 required')
    def test_native_effect_validator_rejects_memory_and_tls_omissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / 'source'
            source.mkdir()
            files = {
                'unit.c': ('#include <stdint.h>\n#include "git2/errors.h"\n'
                           'int outer(int32_t *out, const char *value) '
                           '{ if (value && value[0] == \'1\') { *out = 7; return 0; } '
                           'git_error_set(2, "bad"); return -1; }\n'),
                'src/util/alloc.c': '\n',
                'src/util/allocators/stdalloc.c': 'int git_allocator_global_init(void) { return 0; }\n',
                'src/util/runtime.c': ('#include "runtime.h"\n'
                                       'int git_runtime_init(git_runtime_init_fn *f, size_t n) '
                                       '{ size_t i; for (i=0; i<n; i++) if (f[i]()) return -1; return 1; }\n'
                                       'void git_runtime_shutdown(void) {}\n'),
                'src/util/errors.c': ('#include "git2/errors.h"\n'
                                      'static git_error e = { "no error", 0 };\n'
                                      'int git_error_global_init(void) { return 0; }\n'
                                      'void git_error_clear(void) { e.message="no error"; e.klass=0; }\n'
                                      'void git_error_set(int k, const char *m) '
                                      '{ e.message=m; e.klass=k; }\n'
                                      'const git_error *git_error_last(void) { return &e; }\n'),
                'src/util/runtime.h': ('#include <stddef.h>\n'
                                       'typedef int (*git_runtime_init_fn)(void);\n'
                                       'int git_runtime_init(git_runtime_init_fn *, size_t);\n'
                                       'void git_runtime_shutdown(void);\n'),
                'src/util/alloc.h': 'int git_allocator_global_init(void);\n',
                'src/util/errors.h': 'int git_error_global_init(void);\n',
                'include/git2/errors.h': ('typedef struct { const char *message; int klass; } git_error;\n'
                                          '#define GIT_ERROR_INVALID 3\n'
                                          'void git_error_clear(void);\n'
                                          'void git_error_set(int, const char *);\n'
                                          'const git_error *git_error_last(void);\n')}
            for name, data in files.items():
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data, encoding='utf-8')
            original = files['unit.c']
            begin = original.index('{')
            end = original.index('}', original.index('return -1;')) + 1
            candidate = dict(name='outer', key='unit.c::outer', file='unit.c',
                             body_begin=begin, body_end=end,
                             parameter_declarations=[dict(c_type='int32_t *'),
                                                     dict(c_type='const char *')])
            names = [name for name in files if name.endswith('.c')]
            bodies = [
                '{ if (value && value[0] == \'1\') { *out = 7; return 0; } '
                'git_error_set(2, "bad"); return -1; }',
                '{ if (value && value[0] == \'1\') return 0; '
                'git_error_set(2, "bad"); return -1; }',
                '{ if (value && value[0] == \'1\') { *out = 7; return 0; } '
                '*out = 0; git_error_set(2, "bad"); return -1; }',
                '{ if (value && value[0] == \'1\') { *out = 7; return 0; } return -1; }']
            statuses = []
            for index, body in enumerate(bodies):
                result = validate_effects(candidate, body, source, names,
                    Path(temporary) / str(index), 'clang-13', [], None)
                statuses.append(result['status'])
                if index:
                    self.assertTrue(result.get('counterexamples'), result)
            self.assertEqual(statuses, ['passed', 'rejected', 'rejected', 'rejected'])

            # The five-argument ABI must compare end-pointer effects as well.
            source_code = ('#include <stddef.h>\n#include <stdint.h>\n#include "git2/errors.h"\n'
                'int outer(int64_t *out, const char *value, size_t len, const char **end, int base) '
                '{ if (len && value[0] == \'1\') { *out = 7; if (end) *end = value + 1; return 0; } '
                'git_error_set(2, "bad"); return -1; }\n')
            (source / 'unit.c').write_text(source_code)
            begin = source_code.index('{')
            candidate.update(body_begin=begin, body_end=source_code.rindex('}') + 1,
                parameter_declarations=[dict(c_type=t) for t in
                    ('int64_t *', 'const char *', 'size_t', 'const char **', 'int')])
            exact = source_code[begin:source_code.rindex('}') + 1]
            for index, body in enumerate((exact, exact.replace('if (end) *end = value + 1;', ''))):
                result = validate_effects(candidate, body, source, names,
                    Path(temporary) / ('bounded-' + str(index)), 'clang-13', [], None)
                self.assertEqual(result['status'], 'passed' if index == 0 else 'rejected', result)
                self.assertGreater(result.get('cases', 0), 1000)
                if index:
                    self.assertIn('value', result['counterexamples'][0]['input'])
                    self.assertIn('base', result['counterexamples'][0]['input'])

    def test_measured_calls_may_remain_in_guarded_fallback(self):
        candidate = dict(key='unit.c::outer', name='outer',
                         source='int outer(int x) { return slow(x); }',
                         original_body='{ return slow(x); }')
        result = dict(body='{ return slow(x); }',
                      call_costs=[dict(callee='slow', risk='high', reason='model guess')])
        self.assertEqual(parse_generated_body(json.dumps(result), candidate), result['body'])
        self.assertNotIn('must_simplify_calls', candidate)
        candidate['must_simplify_calls'] = ['slow']
        result['body'] = '{ if (x == 0) return 1; return slow(x); }'
        self.assertEqual(parse_generated_body(json.dumps(result), candidate), result['body'])
        result['body'] = '{ return x; }'
        self.assertEqual(parse_generated_body(json.dumps(result), candidate), result['body'])
        result['body'] = '{ int (*f)(int) = slow; return f(x); }'
        self.assertEqual(parse_generated_body(json.dumps(result), candidate), result['body'])
        result['body'] = '{ if (x == 0) return 1; return outer(x); }'
        with self.assertRaisesRegex(ValueError, 'own symbol'):
            parse_generated_body(json.dumps(result), candidate)

    def test_real_allocator_effects_can_be_retained_after_measured_timeout(self):
        candidate = dict(key='unit.c::outer', name='outer',
                         source='int outer(void) { return git__allocator.gmalloc(1, 0, 0) != 0; }')
        result = dict(body='{ return git__allocator.gmalloc(1, 0, 0) != 0; }',
                      call_costs=[dict(callee='git__allocator.gmalloc', risk='medium',
                                       reason='model guess')])
        self.assertEqual(parse_generated_body(json.dumps(result), candidate), result['body'])
        candidate['must_simplify_calls'] = ['git__allocator.gmalloc']
        self.assertEqual(parse_generated_body(json.dumps(result), candidate), result['body'])

    def test_transitive_sources_are_context_only_and_bounded(self):
        functions = {'root': dict(key='root', edges=['helper'], source='root'),
                     'helper': dict(key='helper', edges=['inner'], source='helper'),
                     'inner': dict(key='inner', edges=['root'], source='inner')}
        result = dependency_context(functions['root'], functions, character_limit=6)
        self.assertEqual(result['sources'], {'helper': 'helper'})
        self.assertEqual(result['omitted_sources'], ['inner'])
        self.assertEqual(result['graph']['helper'], ['inner'])

    def test_failed_generation_reports_original_fallback_without_summary(self):
        module = 'examples.online_summary.direct_link.'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'harness.c').write_text('int main(void);', encoding='utf-8')
            from examples.online_summary.direct_link import run_direct
            with patch(module + 'load_llm_config_from_env', return_value=SimpleNamespace(
                    retries=0, timeout_s=10, max_tokens=100)), \
                    patch(module + 'OpenAICompatLLM'), \
                    patch(module + 'generate', return_value=(None, 0.1, 'No simplification generated')), \
                    patch(module + 'build_policy') as build, \
                    patch(module + 'execute_klee',side_effect=self.original_fallback) as klee, \
                    patch(module + 'Runner') as runner, \
                    patch('examples.online_summary.run_dynamic.compare_coverage',return_value={}):
                runner.return_value.tests.return_value=[]
                report = run_direct(root, root, root,
                                    [dict(id=0, key='outer', name='outer', original_body='{return 0;}')],
                                    [], 'harness.c', 'target', {'key': 'target'}, [], 'commit',
                                    100, 2, 'klee', 'clang', root, [], {}, {}, [])
            self.assertTrue(report['groups']['policy']['klee']['original_fallback'])
            self.assertEqual(report['offline_direct_link']['executed_keys'], [])
            build.assert_not_called()
            self.assertEqual(klee.call_count,2)

    def test_rejected_body_measured_cost_and_tls_effects_reach_next_round(self):
        module = 'examples.online_summary.direct_link.'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'harness.c').write_text('int main(void);', encoding='utf-8')
            candidate = dict(id=0, key='unit.c::outer', name='outer',
                             original_body='{ git_error_set(1, "x"); return -1; }',
                             dependency_context=dict(sources={
                                 'errors.c::git_error_vset': 'threadstate_get();',
                                 'errors.c::set_error_from_buffer':
                                     'error->message = buf->ptr; error->klass = klass; '
                                     'threadstate->last = error;',
                                 'errors.c::threadstate_get':
                                     'git_tlsdata_get(tls_key); git_tlsdata_set(tls_key, state);'}))
            rejected = '{ git_error_set(1, "x"); return -1; }'
            response = dict(body=rejected)
            candidate['must_simplify_calls'] = ['git_error_set']
            candidate['measured_cost'] = dict(solver=dict(logged_solver_seconds=3.5),
                                              timeout_stacks=[dict(functions=['git_error_set',
                                                                              'outer'])])
            def attempt(*args, **kwargs):
                self.assertIn('verification',kwargs)
                site_dir = args[3]
                if attempt.calls == 0:
                    site_dir.joinpath('response.txt').write_text(json.dumps(response),
                                                                 encoding='utf-8')
                    attempt.calls += 1
                    return None, 0.1, 'ValueError: Retained measured costly call reference: git_error_set'
                self.assertEqual(args[2]['rejected_body'], rejected)
                self.assertEqual(args[2]['violating_calls'], ['git_error_set'])
                self.assertEqual(args[2]['measured_cost']['solver']['logged_solver_seconds'], 3.5)
                self.assertIn('error.klass', ' '.join(args[2]['required_state_effects']))
                self.assertIn('errors.c::threadstate_get', args[2]['state_effect_source_keys'])
                attempt.calls += 1
                return None, 0.1, 'ValueError: No simplification generated: missing state binding'
            attempt.calls = 0
            from examples.online_summary.direct_link import run_direct
            with patch(module + 'load_llm_config_from_env', return_value=SimpleNamespace(
                    retries=0, timeout_s=10, max_tokens=100)), \
                    patch(module + 'OpenAICompatLLM'), \
                    patch(module + 'generate', side_effect=attempt), \
                    patch(module + 'build_policy') as build, \
                    patch(module + 'execute_klee',side_effect=self.original_fallback) as klee, \
                    patch(module + 'Runner') as runner, \
                    patch('examples.online_summary.run_dynamic.compare_coverage',return_value={}):
                runner.return_value.tests.return_value=[]
                report = run_direct(root, root, root, [candidate], [], 'harness.c',
                                    'target', {'key': 'target'}, [], 'commit',
                                    100, 2, 'klee', 'clang', root, [], {}, {}, [])
            self.assertEqual(attempt.calls, 2)
            self.assertTrue(report['groups']['policy']['klee']['original_fallback'])
            build.assert_not_called()
            self.assertEqual(klee.call_count,2)

    def test_validation_rejection_prompt_includes_rejected_code_and_effects(self):
        class Model:
            def generate(self, prompt, system):
                self.prompt = prompt
                return json.dumps(dict(body=None, reason='cannot bind TLS state'))
        model = Model()
        candidate = dict(key='unit.c::outer', name='outer',
                         source='int outer(void) { git_error_set(1, "x"); return -1; }',
                         support_sources={}, must_simplify_calls=['git_error_set'],
                         measured_cost=dict(solver=dict(logged_solver_seconds=3.5)))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'response.txt').write_text(json.dumps(dict(
                body='{ git_error_set(1, "x"); return -1; }')),
                encoding='utf-8')
            feedback = validation_rejection_feedback(candidate,
                'ValueError: Retained measured costly call reference: git_error_set', root)
            next_dir = root / 'next'
            next_dir.mkdir()
            _, _, failure = generate(candidate, 'int main(void);', feedback, next_dir, model)
            self.assertIn('No simplification generated', failure)
            self.assertIn('PREVIOUS VALIDATION REJECTION', model.prompt)
            self.assertIn('{ git_error_set(1, \\"x\\"); return -1; }', model.prompt)
            self.assertIn('TLS effect source evidence is incomplete', model.prompt)
            self.assertIn('logged_solver_seconds', model.prompt)

    def test_unchanged_repair_does_not_rerun_klee_or_regenerate_other_sites(self):
        module = 'examples.online_summary.direct_link.'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'harness.c').write_text('int main(void);', encoding='utf-8')
            candidates = [dict(id=i, key=name, name=name, original_body='{ return 0; }')
                          for i, name in enumerate(('expensive', 'unrelated'))]
            def execute(output, build, group, *args, **kwargs):
                directory = output / 'klee' / group
                directory.mkdir(parents=True)
                (directory.parent / (group + '.stderr')).write_text(
                    'ODA site=0 arg=x:1\nODA site=1 arg=x:1\n', encoding='utf-8')
                errors = [] if group == 'baseline' else ['test000001.solver.err']
                if errors:
                    (directory / errors[0]).write_text(
                        'Error: Query timed out (fork).\nState: 1\n'
                        'Stack:\n #001 in expensive(1)\n', encoding='utf-8')
                return dict(errors=errors, seconds=1.0, exit_code=0, budget_exhausted=bool(errors))
            from examples.online_summary.direct_link import run_direct
            with patch(module + 'load_llm_config_from_env', return_value=SimpleNamespace(
                    retries=0, timeout_s=10, max_tokens=100)), \
                    patch(module + 'OpenAICompatLLM'), \
                    patch(module + 'generate', return_value=('{ return 1; }', 0.1, None)) as model, \
                    patch(module + 'build_policy'), \
                    patch(module + 'execute_klee', side_effect=execute) as klee, \
                    patch(module + 'validate_ktests',return_value=dict(status='unverified',seconds=0,
                        tests=[],accepted_tests=[],checked_fast_keys=[])), \
                    patch(module + 'Runner') as runner, \
                    patch('examples.online_summary.run_dynamic.compare_coverage', return_value={}):
                runner.return_value.tests.return_value = []
                report = run_direct(root, root, root, candidates, [], 'harness.c', 'target',
                                    {'key': 'target'}, [], 'commit', 100, 3, 'klee', 'clang',
                                    root, [], {}, {}, [])
            self.assertEqual([call.args[0]['name'] for call in model.call_args_list],
                             ['expensive', 'unrelated', 'expensive'])
            self.assertEqual([call.args[2] for call in klee.call_args_list],
                             ['baseline', 'direct-policy-1'])
            self.assertIn('No body changed', report['offline_direct_link']['iterations'][1]['repair_stop_reason'])
            self.assertEqual(report['offline_direct_link']['executed_keys'], ['expensive', 'unrelated'])

    def test_error_matched_constraints_and_actual_failed_query(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            logs = root / 'klee' / 'policy'
            logs.mkdir(parents=True)
            (logs.parent / 'policy.stderr').write_text(
                'ODA site=0 arg=p:123\nODA site=1 arg=x:7\n', encoding='utf-8')
            (logs / 'test000001.kquery').write_text('unrelated first test', encoding='utf-8')
            (logs / 'test000023.kquery').write_text(
                'array input[1] : w32 -> w8 = symbolic\n(query [] false)', encoding='utf-8')
            (logs / 'test000023.solver.err').write_text(
                'Error: Query timed out (fork).\nState: 111\n'
                'Stack:\n #00001 in expensive(1)\n #00002 in outer(1)\n', encoding='utf-8')
            failed = ('# Query 99 -- Type: Validity, Instructions: 100\n'
                      'array input[1] : w32 -> w8 = symbolic\n'
                      '(query [] (Eq 1 (Read w8 0 input)))\n'
                      '#   FAIL -- Elapsed: 10s\n#   Failure reason: Timeout\n')
            (logs / 'all-queries.kquery').write_text(
                '# Query 98 -- Type: Truth\n(query [] false)\n#   OK\n' + failed,
                encoding='utf-8')
            feedback = collect_feedback(root, 'policy', dict(errors=['test000023.solver.err']))
            self.assertEqual(feedback['errors'][0]['state_id'], 111)
            self.assertNotIn('unrelated', json.dumps(feedback))
            self.assertTrue(feedback['errors'][0]['path_constraints']['complete'])
            self.assertEqual(feedback['failed_solver_queries'][0]['text'], failed)
            self.assertIn('no state ID', feedback['solver_query_association'])
            self.assertEqual(feedback['solver_measurement']['logged_query_count'], 2)
            self.assertEqual(feedback['solver_measurement']['timed_query_count'], 1)
            self.assertEqual(feedback['solver_measurement']['logged_solver_seconds'], 10)
            self.assertEqual(feedback['solver_measurement']['failed_logged_query_count'], 1)
            candidate = dict(id=0, name='outer',key='outer')
            self.assertTrue(implicated(candidate, feedback))
            self.assertFalse(implicated(dict(name='unrelated',key='unrelated'), feedback))
            self.assertEqual(timed_out_callees(candidate, feedback), ['expensive'])
            self.assertEqual(timed_out_callees(dict(name='unrelated'), feedback), [])
            scoped = candidate_feedback(candidate, feedback)
            self.assertEqual(scoped['entry_expressions'], ['ODA site=0 arg=p:123'])
            scoped['errors'][0]['detail'] = 'Error: a non-solver issue'
            self.assertEqual(timed_out_callees(candidate, scoped), [])
            (logs / 'test000023.kquery').unlink()
            (logs / 'all-queries.kquery').unlink()
            missing = collect_feedback(root, 'policy', dict(errors=['test000023.solver.err']))
            self.assertIsNone(missing['errors'][0]['path_constraints'])
            self.assertEqual(missing['failed_solver_queries'], [])

    def test_large_query_is_omitted_not_cut_into_invalid_formula(self):
        query = query_payload(Path('test.kquery'), '(query [] false)', limit=5)
        self.assertFalse(query['complete'])
        self.assertIsNone(query['text'])
        self.assertEqual(len(query['sha256']), 64)

    def test_klee_stats_measure_even_without_slow_query_log(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'klee' / 'policy'
            directory.mkdir(parents=True)
            (root / 'klee' / 'policy.stderr').write_text('', encoding='utf-8')
            with sqlite3.connect(directory / 'run.stats') as connection:
                connection.execute('CREATE TABLE stats (Queries INTEGER, SolverQueries INTEGER, '
                                   'QueryTime INTEGER, SolverTime INTEGER, QueryCacheHits INTEGER, '
                                   'QueryCacheMisses INTEGER, Instructions INTEGER, ExternalCalls INTEGER)')
                connection.execute('INSERT INTO stats VALUES (120, 20, 1500000, 1900000, '
                                   '100, 20, 500, 2)')
            measurement = collect_feedback(root, 'policy',
                                           dict(errors=[], seconds=2.5))['solver_measurement']
            self.assertEqual(measurement['logged_query_count'], 0)
            self.assertEqual(measurement['klee_wall_seconds'], 2.5)
            self.assertEqual(measurement['klee_stats']['queries'], 120)
            self.assertEqual(measurement['klee_stats']['query_seconds'], 1.5)
            self.assertEqual(measurement['klee_stats']['solver_seconds'], 1.9)

    def test_call_edge_cost_uses_klee_istats_not_model_label(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'run.istats'
            path.write_text('events: I Q Qtime\nfl=/build/src/config.c\n'
                'fn=outer\ncfn=parse_int64\ncalls=4 1 20\n'
                '10 20 9 7 12500000\n'
                'cfn=git_error_set\ncalls=2 1 30\n11 30 2 0 0\n',
                encoding='utf-8')
            edges = measured_call_edges(path)
            candidate = dict(id=0, name='outer', file='src/config.c')
            feedback = dict(errors=[], entry_expressions=[], measured_call_edges=edges,
                            klee_budget_exhausted=True,
                            solver_measurement=dict(klee_stats=dict(query_seconds=24)))
            scoped = candidate_feedback(candidate, feedback)
            self.assertEqual(scoped['measured_call_edges'][0]['query_seconds'], 12.5)
            self.assertEqual(budget_costly_callee(candidate, scoped), ['parse_int64'])
            self.assertEqual(scoped['measured_call_edges'][1]['query_seconds'], 0)
            feedback['klee_budget_exhausted'] = False
            self.assertEqual(budget_costly_callee(candidate,
                candidate_feedback(candidate, feedback)), [])

    def test_measured_cost_reaches_deeper_parser_and_rejection_keeps_constraints(self):
        candidate = dict(id=0, key='src/config.c::parse32', name='parse32',
            file='src/config.c', source='int parse32(void) { return parse64(); }',
            support_sources={}, original_body='{ return parse64(); }',
            dependency_context=dict(graph={'src/config.c::parse64': ['src/util.c::scan'],
                                           'src/util.c::scan': []}, sources={}),
            must_simplify_calls=['parse64'])
        feedback = dict(errors=[dict(stack_functions=['scan', 'parse64', 'parse32'],
                                     path_constraints=dict(complete=True,
                                                           text='(query [(Eq x 1)] false)'))],
            entry_expressions=['ODA site=0 arg=x:1'],
            measured_call_edges=[dict(caller='parse32', caller_file='src/config.c',
                callee='parse64', query_seconds=5.0),
                dict(caller='parse64', caller_file='src/config.c',
                     callee='scan', query_seconds=4.5)],
            klee_budget_exhausted=True,
            solver_measurement=dict(klee_stats=dict(query_seconds=10)))
        scoped = candidate_feedback(candidate, feedback)
        self.assertEqual(budget_costly_callee(candidate, scoped), ['parse64', 'scan'])
        with tempfile.TemporaryDirectory() as temporary:
            rejection = validation_rejection_feedback(candidate,
                'ValueError: Retained measured costly call reference: scan',
                Path(temporary), runtime_feedback=scoped)
        self.assertIn('(query [(Eq x 1)] false)', json.dumps(rejection))
        self.assertEqual(rejection['violating_calls'], ['scan'])

    def test_repair_prompt_includes_previous_body_and_scoped_predicate(self):
        class Model:
            def generate(self, prompt, system):
                self.prompt = prompt
                return json.dumps(dict(body='{ return x; }'))
        model = Model()
        candidate = dict(key='unit.c::outer', source='int outer(int x) { return x; }',
                         support_sources={},
                         caller_context={'call_sites': [dict(expression='outer(x)')]},
                         target_goals=[dict(condition='outer(x) == 0', required_outcome='false')])
        with tempfile.TemporaryDirectory() as temporary:
            body, _, failure = generate(candidate, 'int main(void);',
                                        {'predicate': '(query [] false)'}, Path(temporary),
                                        model, '{ return x + 0; }')
            self.assertIsNone(failure)
            self.assertEqual(body, '{ return x; }')
            self.assertIn('PREVIOUS REPLACEMENT BODY:\n{ return x + 0; }', model.prompt)
            self.assertIn('(query [] false)', model.prompt)
            self.assertIn('NOT universal', model.prompt)
            self.assertIn('semantics-preserving fallback', model.prompt)
            self.assertNotIn('If uncertain, retain a real helper call', model.prompt)
            self.assertIn('Measured optimization call targets',
                          model.prompt)
            self.assertIn('Model this function only', model.prompt)
            self.assertIn('BOTH the true and false outcomes', model.prompt)
            self.assertIn('not assumed function-entry constraints', model.prompt)
            self.assertIn('outer(x) == 0', model.prompt)
            self.assertIn('R(input, entry_memory, return_value, exit_memory)', model.prompt)
            self.assertIn('alias_and_order', model.prompt)
            self.assertIn('klee_assume and klee_make_symbolic ARE ALLOWED', model.prompt)
            self.assertIn('input_totality', model.prompt)
            self.assertNotIn('Do not add KLEE assumptions', model.prompt)
            self.assertIn('MAY retain measured costly helper calls', model.prompt)
            self.assertNotIn('return the original compound body exactly', model.prompt)
            self.assertNotIn('call_costs', model.prompt)

    def test_body_contract(self):
        self.assertEqual(clean_body('```c\n{ return p; }\n```'), '{ return p; }')
        with self.assertRaisesRegex(ValueError, 'compound'):
            clean_body('int *choose(int *p) { return p; }')
        relation = '{ int r; klee_make_symbolic(&r, sizeof(r), "oda_summary_r"); klee_assume(r == x + 1); return r; }'
        self.assertEqual(clean_body(relation), relation)
        with self.assertRaisesRegex(ValueError, 'symbolic'):
            clean_body('{ return klee_get_value_i32(x); }')
        with self.assertRaisesRegex(ValueError, 'discard'):
            clean_body('{ klee_silent_exit(0); }')
        self.assertFalse(body_changed('{ /* note */ return p; }', '{return p;}'))
        self.assertTrue(body_changed('{ return 0; }', '{return p;}'))

    def test_full_definition_requires_identical_declaration(self):
        candidate = dict(key='unit.c::f', source='int f(int *out)\n{ *out = 1; return 0; }',
                         original_body='{ *out = 1; return 0; }')
        self.assertEqual(parse_generated_body(json.dumps(dict(
            body='int f(int *out)\n{ *out = 2; return 0; }')), candidate),
            '{ *out = 2; return 0; }')
        with self.assertRaisesRegex(ValueError, 'compound'):
            parse_generated_body(json.dumps(dict(
                body='int f(long *out)\n{ *out = 2; return 0; }')), candidate)

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                             ('clang-13', 'llvm-link-13', 'opt-13', 'llvm-dis-13')),
                         'LLVM 13 tools required')
    def test_pointer_return_and_variadic_same_signature_link(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / 'source'
            source.mkdir()
            code = ('#include <stdarg.h>\n'
                    'int *choose(int *p, int flag) { return flag ? p : 0; }\n'
                    'int count(int n, ...) { return n + 1; }\n'
                    'int main(void) { int x = 1; return choose(&x, 1) != 0 && count(1, 2) == 1; }\n')
            (source / 'program.c').write_text(code, encoding='utf-8')
            candidates = []
            for index, name in enumerate(('choose', 'count')):
                begin = code.index('{', code.index(name + '('))
                end = code.index('}', begin) + 1
                candidates.append(dict(id=index, key=name, file='program.c',
                                       body_begin=begin, body_end=end,
                                       trace_parameters=['p', 'flag'] if name == 'choose' else ['n']))
            build = Path(temporary) / 'build'
            build.mkdir()
            bitcode = build_policy(source, build, ['program.c'], candidates,
                                   {'choose': '{ return p; }', 'count': '{ return n; }'},
                                   1, 'clang-13', Path(temporary), (), None)
            ir = subprocess.run(['llvm-dis-13', '-o', '-', str(bitcode)],
                                capture_output=True, text=True, check=True).stdout
            self.assertIn('define internal i32* @choose(i32*', ir)
            self.assertIn('define internal i32 @count(i32', ir)
            self.assertIn('...', ir)
            self.assertIn('klee_print_expr', ir)

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                             ('clang-13', 'llvm-link-13', 'opt-13', 'llvm-dis-13')),
                         'LLVM 13 tools required')
    def test_compiled_wrapper_cost_is_audited_without_banning_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / 'source'
            source.mkdir()
            code = ('int slow(int x) { return x + 1; }\n'
                    'int wrapper(int x) { return slow(x); }\n'
                    'int outer(int x) { return slow(x); }\n'
                    'int main(void) { return outer(2); }\n')
            (source / 'program.c').write_text(code, encoding='utf-8')
            begin = code.index('{', code.index('outer('))
            candidate = dict(id=0, key='outer', name='outer', file='program.c',
                             body_begin=begin, body_end=code.index('}', begin) + 1,
                             trace_parameters=['x'], must_simplify_calls=['slow'])
            build = Path(temporary) / 'build'
            build.mkdir()
            build_policy(source, build, ['program.c'], [candidate],
                         {'outer': '{ if (x == 0) return 1; return wrapper(x); }'}, 1,
                         'clang-13', Path(temporary), (), None)
            audit = json.loads((build / 'direct-round-1' / 'measured-call-audit.json').read_text())
            self.assertEqual(audit[0]['retained'], ['slow'])
            self.assertTrue(audit[0]['retention_allowed'])
            bitcode = build_policy(source, build, ['program.c'], [candidate],
                                   {'outer': '{ return x + 1; }'}, 2,
                                   'clang-13', Path(temporary), (), None)
            self.assertTrue(bitcode.is_file())

    def test_own_body_cost_triggers_repair_without_descendant_or_error(self):
        candidate = dict(name='parse', file='parse.c',key='parse.c::parse')
        feedback = dict(errors=[], entry_expressions=[], klee_budget_exhausted=True,
                        solver_measurement=dict(klee_stats=dict(query_seconds=20)),
                        measured_call_edges=[dict(caller='target', caller_file='target.c',
                                                 callee='parse', query_seconds=12)])
        self.assertTrue(implicated(candidate, feedback))
        scoped = candidate_feedback(candidate, feedback)
        self.assertEqual(scoped['measured_call_edges'], [])
        self.assertEqual(scoped['measured_entry_edges'][0]['query_seconds'], 12)
        feedback['measured_call_edges'][0]['query_seconds'] = 0.2
        self.assertFalse(implicated(candidate, feedback))
        feedback['measured_call_edges'][0]['query_seconds'] = 12
        feedback['klee_budget_exhausted'] = False
        self.assertFalse(implicated(candidate, feedback))

    def test_identity_generation_gets_repair_feedback_not_a_policy_run(self):
        class Model:
            def generate(self, prompt, system):
                return json.dumps(dict(body='{ /* cosmetic */ return x; }'))
        candidate = dict(key='unit.c::outer', source='int outer(int x) { return x; }',
                         original_body='{ return x; }', support_sources={})
        with tempfile.TemporaryDirectory() as temporary:
            body, _, failure = generate(candidate, '', None, Path(temporary), Model())
        self.assertIsNone(body)
        self.assertIn('Unchanged body', failure)


if __name__ == '__main__':
    unittest.main()
