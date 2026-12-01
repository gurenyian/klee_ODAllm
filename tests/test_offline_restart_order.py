"""Dispatch regression only: mocked tools, no model or real KLEE execution."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from examples.online_summary.direct_link import run_direct


class OfflineRestartOrderTests(unittest.TestCase):
    def test_probe_generate_link_run_exit_check_then_repair_without_checkpoint(self):
        self.exercise_restart()

    def test_separate_generation_and_main_klee_budgets_preserve_restart_order(self):
        self.exercise_restart(total_budget=12000, main_klee_budget=400, postcheck_budget=300)

    def test_false_guard_repairs_after_exit_even_with_no_errors_or_tests(self):
        self.exercise_restart(guard_failure=True)

    def test_prepare_diagnostics_repair_then_freeze_without_baseline(self):
        self.exercise_restart(guard_failure=True, preparing=True)

    def test_shared_query_logging_options_are_not_duplicated_or_overridden(self):
        self.exercise_restart(guard_failure=True, preparing=True, extra_klee_args=(
            '--write-kqueries', '--use-query-log=all:kquery',
            '--min-query-time-to-log=250ms', '--log-timed-out-queries=false',
            '--search=random-path', '--search=nurs:covnew'))

    def test_failed_klee_startup_does_not_trigger_semantic_repair(self):
        self.exercise_restart(preparing=True, startup_failure=True)

    def exercise_restart(self, total_budget=100, main_klee_budget=None, postcheck_budget=30, guard_failure=False, preparing=False, extra_klee_args=(), startup_failure=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'harness.c').write_text('int main(void);')
            (root/'klee').mkdir()
            previous_failure=root/'previous-failure.ktest'
            previous_failure.write_bytes(b'mocked KTest artifact')
            events = []
            candidate = dict(id=0, key='unit.c::dependency', name='dependency',
                             signature='int dependency(int value)',
                             original_body='{ int copy = value; return copy; }')

            def probe(*args, **kwargs):
                events.append('probe_exited')
                return dict(status='captured', seconds=0.1, entries={})

            def generate(*args, **kwargs):
                self.assertIn('verification', kwargs)
                self.assertEqual(kwargs['verification']['validation_mode'], 'ktest_paths')
                self.assertNotIn('baseline_tests', kwargs['verification'])
                if main_klee_budget is not None:
                    self.assertGreater(kwargs['verification']['budget'], 0)
                    self.assertLessEqual(kwargs['verification']['budget'], min(3600, total_budget / 2))
                number = 1 + events.count('generated_provisional')
                self.assertEqual(events[-1], 'probe_exited' if number == 1
                                 else 'ktests_checked')
                if number==2 and guard_failure:
                    blocked=args[2]['guard_domain_failure']['blocked_calls'][0]
                    self.assertEqual(blocked['reads']['value'],'3')
                    self.assertEqual(blocked['scenario']['expression'],'2')
                    self.assertEqual(blocked['classification'],'guard_false_before_assume')
                elif number==2:
                    repair=args[0]['structured_relation_report']['last_feedback']
                    self.assertEqual(repair['phase'],'post_ktest')
                    self.assertEqual(repair['counterexamples'][0]['detail'],str(previous_failure))
                    self.assertEqual(args[2]['kind'],'validation_rejection')
                    self.assertEqual(args[2]['effect_validation']['counterexamples'][0]['detail'],str(previous_failure))
                    self.assertEqual(args[2]['rejected_body'],'{ return value; }')
                events.append('generated_provisional')
                body = '{ return value; }' if number == 1 else '{ return 0 + value; }'
                return body, 0.1, None

            def build(*args, **kwargs):
                self.assertEqual(events[-1], 'ktests_checked' if preparing and args[5]==3 else 'generated_provisional')
                (root/'policy.bc').write_bytes(b'compiled summary')
                events.append('linked_' + str(args[5]))

            def execute(output, build_dir, group, *args, **kwargs):
                if main_klee_budget is not None:
                    self.assertEqual(args[0],400 if group=='baseline' else 200)
                if group != 'baseline':
                    self.assertEqual(events[-1], 'linked_' + group.rsplit('-', 1)[-1])
                    self.assertEqual(kwargs['bitcode_group'], 'policy')
                    options = kwargs['extra_args']
                    keys = [arg.split('=', 1)[0] for arg in options]
                    for key in ('--write-kqueries', '--use-query-log',
                                '--min-query-time-to-log', '--log-timed-out-queries'):
                        self.assertEqual(keys.count(key), 1)
                    if extra_klee_args:
                        self.assertEqual(tuple(options), extra_klee_args)
                (root/'klee'/group).mkdir()
                trace = ('ODA_TRACE_STATE 1 scenario fixture:2\n'
                         'ODA_TRACE_STATE 1 enter unit.c::dependency:1\n'
                         'ODA_TRACE_STATE 1 read unit.c::dependency value:3\n'
                         'ODA_TRACE_STATE 1 guard unit.c::dependency:0\n'
                         if guard_failure and group=='direct-policy-1' else '')
                (root/'klee'/(group+'.stderr')).write_text('ODA site=0 arg=value:1\n'+trace)
                events.append(group + '_exited')
                return dict(seconds=0.1, errors=[], exit_code=1 if startup_failure else 0, tests=0,
                            budget_exhausted=not guard_failure and group in ('baseline', 'direct-policy-1'))

            def check(*args, **kwargs):
                self.assertEqual(kwargs['budget'],postcheck_budget)
                self.assertTrue(events[-1].endswith('_exited'))
                events.append('ktests_checked')
                if guard_failure:
                    return dict(status='unverified',seconds=0.1,tests=[],accepted_tests=[],checked_fast_keys=[])
                if events.count('ktests_checked')==1:
                    return dict(status='rejected',seconds=0.1,accepted_tests=[],checked_fast_keys=[],
                        rejected_tests=[str(previous_failure)],tests=[dict(status='rejected',ktest=str(previous_failure),
                            mismatch=dict(original_input=3,original=3,summary=88))])
                self.assertIn(previous_failure,args[5])
                return dict(status='path_checked',seconds=0.1,tests=[],accepted_tests=[],checked_fast_keys=[])

            feedback = dict(errors=[], measured_call_edges=[], entry_expressions=[],
                            solver_measurement={'klee_stats': None}, klee_budget_exhausted=True)
            module = 'examples.online_summary.direct_link.'
            with ExitStack() as stack:
                replacements = dict(
                    collect_entry_contracts=probe, generate=generate, build_policy=build,
                    execute_klee=execute,
                    validate_ktests=check,
                    collect_feedback=lambda *a, **k: feedback,
                    original_feedback=lambda *a, **k: {'seconds': 0.0},
                    load_llm_config_from_env=lambda: SimpleNamespace(retries=0, timeout_s=10, max_tokens=6000))
                for name, replacement in replacements.items():
                    stack.enter_context(patch(module + name, side_effect=replacement))
                if not guard_failure:
                    stack.enter_context(patch(module+'implicated',return_value=True))
                stack.enter_context(patch(module + 'OpenAICompatLLM'))
                checkpoint = stack.enter_context(patch(module + 'CheckpointKleeRun'))
                broad_check = stack.enter_context(patch(module + 'validate_effects'))
                template = stack.enter_context(patch(module + 'synthesize_input_relation'))
                runner = stack.enter_context(patch(module + 'Runner'))
                runner.return_value.tests.return_value = []
                stack.enter_context(patch('examples.online_summary.run_dynamic.compare_coverage', return_value={}))
                def run():
                    return run_direct(root, root, root, [candidate], [], 'harness.c',
                    'target', {'key': 'target'}, [], 'commit', total_budget, 2, 'klee', 'clang',
                    root, [], {}, {}, [], checkpoint_entry=False, live_entry_summary=False,
                    main_klee_budget=main_klee_budget,postcheck_budget=postcheck_budget,
                    baseline_result={} if preparing else None, prepare_only=preparing,
                    prepare_diagnostic_seconds=10 if preparing else 0,
                    extra_klee_args=extra_klee_args)
                if startup_failure:
                    with self.assertRaisesRegex(RuntimeError, 'KLEE did not initialize'):
                        run()
                    self.assertEqual(events, ['probe_exited', 'generated_provisional',
                        'linked_1', 'direct-policy-1_exited'])
                    self.assertTrue((root/'offline/direct-round-1/klee-startup-failure.json').exists())
                    return
                report = run()
                checkpoint.assert_not_called()
                broad_check.assert_not_called()
                template.assert_not_called()
            self.assertEqual(events, ([] if preparing else ['baseline_exited'])+['probe_exited', 'generated_provisional',
                'linked_1', 'direct-policy-1_exited', 'ktests_checked', 'generated_provisional',
                'linked_2', 'direct-policy-2_exited', 'ktests_checked']+(['linked_3'] if preparing else []))
            if preparing:
                self.assertEqual(report['offline_direct_link']['prepared_keys'],[candidate['key']])
                self.assertTrue((root/'prepared-summaries.json').exists())
            self.assertFalse(report['offline_direct_link']['baseline_ktest_required'])
            self.assertEqual(report['offline_direct_link']['pre_generation_witness'], 'disabled')
            self.assertFalse(report['offline_direct_link']['checkpoint_entry'])
            self.assertFalse(report['offline_direct_link']['live_entry_summary'])
            for row in report['offline_direct_link']['iterations']:
                self.assertIsNone(row['events'][0]['live_entry_process_id'])


if __name__ == '__main__':
    unittest.main()
