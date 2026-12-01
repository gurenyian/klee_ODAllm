"""Regression checks for frozen preparation and clock-independent timing."""
from contextlib import ExitStack
import errno
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from examples.online_summary.frozen_ab import coverage_cost_comparison
from unittest.mock import patch


class CoverageCostTests(unittest.TestCase):
    def test_early_pruning_cannot_masquerade_as_equal_coverage_speedup(self):
        arms = {arm:dict(execution={'seconds':seconds}, cost={}, coverage={
            'first_lines':lines, 'first_branches':{}}) for arm,seconds,lines in (
                ('A',400,{'f:1':20,'f:2':100}), ('B',2,{'f:1':1}))}
        report=coverage_cost_comparison(arms,{'lines':['f:2']})
        self.assertFalse(report['coverage_preserved_on_observed_tests'])
        self.assertIsNone(report['coverage']['lines']['time_to_A_set']['B'])
        self.assertEqual(report['coverage']['lines']['lost_in_B'],['f:2'])
        self.assertIsNone(report['coverage']['lines']['time_to_reference']['B'])

from examples.online_summary.run import execute_klee
from examples.online_summary.direct_link import run_direct


class FrozenRunTests(unittest.TestCase):
    def test_transient_growing_trace_read_does_not_abort_klee(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_open = Path.open
            failed = []
            def open_trace(path, mode='r', *args, **kwargs):
                if path.name == 'main.stderr' and mode == 'r' and not failed:
                    failed.append(True)
                    raise OSError(getattr(errno, 'ENODATA', 61), 'No data available')
                return real_open(path, mode, *args, **kwargs)
            def start_process(*args, **kwargs):
                kwargs['stderr'].write('ODA_TRACE_STATE 1 target_enter target:1\n')
                kwargs['stderr'].flush()
                process = SimpleNamespace(returncode=0)
                from unittest.mock import Mock
                process.poll = Mock(side_effect=[None, 0])
                return process
            with patch.object(Path, 'open', open_trace), \
                 patch('examples.online_summary.run.subprocess.Popen', side_effect=start_process), \
                 patch('examples.online_summary.run.time.sleep'):
                result = execute_klee(root, root, 'main', 10, 'klee', {}, record_test_times=True)
            import json
            trace = json.loads((root/'klee/main.trace-times.json').read_text())
            self.assertEqual(result['exit_code'], 0)
            self.assertEqual(len(failed), 1)
            self.assertEqual([e['event'] for e in trace['events']],
                ['ODA_TRACE_STATE 1 target_enter target:1'])

    def test_wall_clock_jump_does_not_change_elapsed_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch('examples.online_summary.run.time.time',side_effect=[100,28100]), \
                 patch('examples.online_summary.run.time.monotonic',side_effect=[10,12]), \
                 patch('examples.online_summary.run.subprocess.run',return_value=SimpleNamespace(
                     stdout='',stderr='',returncode=0)):
                result=execute_klee(root,root,'main',400,'klee',{})
            self.assertEqual(result['seconds'],2)
            self.assertEqual(result['wall_clock_seconds'],28000)

    def test_prepare_only_never_runs_policy_even_when_generation_fails(self):
        for succeeds in (False,True):
            with self.subTest(succeeds=succeeds),tempfile.TemporaryDirectory() as tmp,ExitStack() as stack:
                root=Path(tmp);(root/'harness.c').write_text('int main(void);')
                (root/'baseline.bc').write_bytes(b'original')
                candidate=dict(id=0,key='unit.c::dep',name='dep',original_body='{ return x; }')
                prefix='examples.online_summary.direct_link.'
                execute=stack.enter_context(patch(prefix+'execute_klee',side_effect=AssertionError('No formal process before freeze')))
                stack.enter_context(patch(prefix+'collect_entry_contracts',return_value=dict(seconds=0,status='captured')))
                stack.enter_context(patch(prefix+'load_llm_config_from_env',return_value=SimpleNamespace()))
                stack.enter_context(patch(prefix+'OpenAICompatLLM'))
                stack.enter_context(patch(prefix+'interface_error',return_value=None))
                stack.enter_context(patch(prefix+'generate',return_value=(
                    '{ return x+0; }' if succeeds else None,0,None if succeeds else 'model declined')))
                stack.enter_context(patch(prefix+'validation_rejection_feedback',return_value={}))
                stack.enter_context(patch(prefix+'build_policy',side_effect=lambda *a,**k:(root/'policy.bc').write_bytes(b'summary')))
                result=run_direct(root,root,root,[candidate],[],'harness.c','target',{'key':'target'},
                    {},'commit',100,1,'klee','clang',root,[],{},{},[],baseline_result={},
                    main_klee_budget=400,postcheck_budget=30,prepare_only=True)
                execute.assert_not_called()
                self.assertEqual(result['offline_direct_link']['klee_seconds'],0)
                self.assertFalse(result['offline_direct_link']['baseline_ktest_required'])
                self.assertEqual(result['offline_direct_link']['pre_generation_witness'], 'disabled')
                self.assertEqual((root/'policy.bc').read_bytes(),b'summary' if succeeds else b'original')


if __name__=='__main__':unittest.main()
