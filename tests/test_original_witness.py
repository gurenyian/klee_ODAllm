"""A single proposed input is evidence only after original-code replay."""

import json
from pathlib import Path
import struct
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oda_commit import read_ktest
from examples.online_summary.witness import (confirm, propose_inputs, output_matches,
                                             check_proposal, local_call_pairs,
                                             check_proposal_goal, WitnessProposalError)
from examples.online_summary.direct_link import parse_generated_body
from examples.online_summary.direct_link import build_policy
from examples.online_summary.dynamic import discover
from examples.online_summary.ktest_validation import validate


def make_ktest(path, objects):
    word = lambda value: struct.pack('>I', value)
    blob = lambda value: word(len(value)) + value
    path.write_bytes(b'KTEST' + word(3) + word(0) + word(0) + word(0) +
                     word(len(objects)) + b''.join(blob(name.encode()) + blob(value)
                                                    for name, value in objects.items()))


class WitnessTests(unittest.TestCase):
    def test_local_proposal_needs_outputs_not_a_target_direction(self):
        check_proposal(dict(expected_observations=[dict(name='oda_path_result',operator='==',value=12)]))
        for proposal, kind in [({'error':'No actual call'}, 'witness_not_proposed'),
                               ({'expected_observations':[]}, 'invalid_witness_schema')]:
            with self.assertRaises(WitnessProposalError) as raised:
                check_proposal(proposal)
            self.assertEqual(raised.exception.kind, kind)

    def test_local_pairs_preserve_invocations_and_reject_incomplete_traces(self):
        entry=lambda value:dict(candidate='u::dep',phase='entry',values=[dict(name='x',value=value)])
        exit=lambda value:dict(candidate='u::dep',phase='exit',values=[dict(name='result',value=value)])
        trace=[entry(3),exit(4),entry(8),exit(9)]
        pairs=local_call_pairs(trace,'u::dep')
        self.assertEqual([(p['entry']['values'][0]['value'],p['exit']['values'][0]['value'])
                          for p in pairs],[(3,4),(8,9)])
        for bad in ([exit(4)], [entry(3)], [dict(entry(3),candidate='u::other')]):
            with self.assertRaises(ValueError): local_call_pairs(bad,'u::dep')

    def test_integer_witness_uses_observed_type_not_proposed_sign(self):
        negative=dict(name='result',operator='<',value=0)
        for width,spelling in ((8,'signed char'),(32,'int'),(64,'long int')):
            actual=[dict(name='result',value=(1<<width)-1,width=str(width),c_type=spelling)]
            self.assertTrue(output_matches(negative,actual))
            self.assertTrue(output_matches(dict(negative,operator='==',value=-1),actual))
        actual=[dict(name='result',value=0xffffffff,width='32',c_type='unsigned int')]
        self.assertFalse(output_matches(negative,actual))
        self.assertTrue(output_matches(dict(negative,operator='==',value=0xffffffff),actual))
        actual[0].pop('c_type')
        self.assertFalse(output_matches(negative,actual))

    def test_nullness_observation_aliases_preserve_boolean_semantics(self):
        for null in (False, True):
            actual = [dict(name='result', pointer=None) if null else dict(name='result', object=0)]
            for expected in (dict(name='result', is_null=null),
                             dict(name='result', operator='is_null', value=null)):
                self.assertTrue(output_matches(expected, actual))
                self.assertFalse(output_matches(dict(expected, is_null=not null), actual))
        self.assertFalse(output_matches(dict(name='result',operator='is_null',value=0),
                                        [dict(name='result',object=0)]))

    def test_model_error_missing_schema_and_wrong_goal_are_distinct(self):
        goals = [dict(line=10, outcome='true')]
        for proposal, kind in [({'error':'Harness cannot call this dependency'}, 'witness_not_proposed'),
                               ({'objects':{}}, 'invalid_witness_schema'),
                               ({'target_line':10,'outcome':'false'}, 'witness_goal_not_uncovered')]:
            with self.assertRaises(WitnessProposalError) as raised:
                check_proposal_goal(proposal, goals)
            self.assertEqual(raised.exception.kind, kind)
        check_proposal_goal(dict(target_line=10,outcome='true'),goals)

    def test_proposal_changes_only_existing_complete_harness_objects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base = root / 'test000001.ktest'
            make_ktest(base, {'input': b'abc', 'other': b'xy'})
            proposal = json.dumps(dict(base_ktest=base.name, objects={'input': '78797a'},
                                       target_line=1, outcome='true'))
            _, result = propose_inputs(proposal, [base], root / 'witness')
            self.assertEqual(read_ktest(result), [('input', '78797a'), ('other', '7879')])
            for objects in ({'unknown': '78'}, {'input': '78'}):
                with self.assertRaises(ValueError):
                    propose_inputs(json.dumps(dict(base_ktest=base.name,objects=objects)),
                                   [base],root/'invalid')

    def test_original_replay_must_observe_proposed_dependency_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'target.c').write_text('if (x) return 1;\n')
            base = root / 'test000001.ktest'
            make_ktest(base, {'input': b'\0'})
            candidate = dict(key='dep.c::dep', target_goals=[dict(line=1,condition='dep(x)==4',required_outcome='either')])
            candidate['caller_context']=dict(call_chains=[['target.c::target','dep.c::dep']])
            proposal = json.dumps(dict(base_ktest=base.name, objects={'input':'01'},
                                       expected_observations=[
                                           dict(name='oda_path_result',operator='==',value=4)]))
            def replay(*args, **kwargs):
                directory = Path(args[6])
                trace = directory / 'original' / '0' / 'trace.json'
                trace.parent.mkdir(parents=True)
                trace.write_text(json.dumps([dict(candidate='dep.c::dep',phase='entry',values=[
                    dict(name='x',value=3,width='32')]),
                    dict(candidate='dep.c::dep',phase='exit',values=[
                        dict(name='oda_path_result',value=4,width='32')])]))
                # Local evidence does not require target markers or source-call bindings.
                return dict(tests=[dict(status='path_checked')],
                    witness_call_sites=[dict(id=0,caller='target.c::target',callee='dep.c::dep',expression='dep(x)')],
                    branch_instrumentation=dict(conditions=[dict(start=4,line=1,switch=False)]))
            with patch('examples.online_summary.witness.validate',side_effect=replay) as validation:
                result = confirm(candidate,proposal,[base],root,root,['dep.c'],root/'ok',
                    'clang','klee',root,[],{}, {},dict(file='target.c'),10)
                self.assertEqual(result['status'],'confirmed',result)
                self.assertTrue(validation.call_args.kwargs['original_only'])
                self.assertIsNone(validation.call_args.kwargs['target'])
                self.assertFalse(result['target_binding_checked'])
                missed = json.loads(proposal); missed['expected_observations'][0]['value']=5
                result = confirm(candidate,json.dumps(missed),[base],root,root,['dep.c'],
                    root/'missed','clang','klee',root,[],{}, {},dict(file='target.c'),10)
                self.assertEqual(result['status'],'unverified',result)

    def test_init_call_and_wrong_target_invocation_cannot_supply_witness(self):
        from examples.online_summary.witness_trace import bind
        c=dict(caller_context=dict(call_chains=[['unit.c::target','unit.c::dep']]),
               target_goals=[dict(line=2,condition='dep(n)==4')])
        sites=[dict(id=0,caller='unit.c::target',callee='unit.c::dep',expression='dep(n)')]
        conditions=[dict(start=10,line=2,switch=False)]
        proposal=dict(target_line=2,outcome='true')
        trace=[dict(phase='entry'),dict(phase='exit')]
        init='ODA_WITNESS_BOUNDARY: 1000002\nODA_WITNESS_BOUNDARY: 1000003\n'
        target='ODA_WITNESS_TARGET_ENTER: 1\nODA_TARGET_BRANCH 10: 1\n'
        self.assertEqual(bind(init+target,trace,c,sites,conditions,proposal),[])
        called=('ODA_WITNESS_TARGET_ENTER: 1\nODA_WITNESS_SITE_BEGIN: 0\n'+init+
                'ODA_WITNESS_SITE_END: 0\n')
        self.assertEqual(bind(called+target,trace,c,sites,conditions,proposal),[])
        self.assertEqual(len(bind(called+'ODA_TARGET_BRANCH 10: 1\n',trace,c,sites,conditions,proposal)),1)
        sites.append(dict(id=1,caller='unit.c::target',callee='unit.c::dep',expression='dep(3)'))
        unrelated=called.replace('SITE_BEGIN: 0','SITE_BEGIN: 1').replace('SITE_END: 0','SITE_END: 1')
        self.assertEqual(bind(unrelated+'ODA_TARGET_BRANCH 10: 1\n',trace,c,sites,conditions,proposal),[])

    def test_switch_case_outcome_is_observed_from_actual_selector(self):
        from examples.online_summary.witness_trace import bind
        candidate=dict(caller_context=dict(call_chains=[['u::target','u::dep']]),
                       target_goals=[dict(line=3,condition='dep(n) == 7')])
        sites=[dict(id=0,caller='u::target',callee='u::dep',expression='dep(n)')]
        conditions=[dict(start=10,line=2,switch=True,cases=[dict(offset=30,line=3,expression='7')])]
        log=('ODA_WITNESS_TARGET_ENTER: 1\nODA_WITNESS_SITE_BEGIN: 0\n'
             'ODA_WITNESS_BOUNDARY: 1000002\nODA_WITNESS_BOUNDARY: 1000003\n'
             'ODA_WITNESS_SITE_END: 0\nODA_TARGET_BRANCH 10: 7\nODA_WITNESS_CASE 30: 1\n')
        trace=[dict(phase='entry'),dict(phase='exit')]
        proposal=dict(target_line=3,outcome='true')
        self.assertEqual(len(bind(log,trace,candidate,sites,conditions,proposal)),1)
        self.assertEqual(bind(log.replace('CASE 30: 1','CASE 30: 0'),trace,candidate,sites,conditions,proposal),[])

    def test_confirmed_witness_restricts_domain_without_original_fallback(self):
        candidate = dict(key='unit.c::dep', name='dep',original_body='{ return x + 1; }',
                         confirmed_witness=dict(status='confirmed'),target_goals=[],
                         effect_inventory={})
        response = dict(body='{ return 4; }',relation=dict(cases=[dict(when='x == 3',
            **{'return':'4'},writes={},source_evidence=['x == 3'])]))
        result = parse_generated_body(json.dumps(response),candidate,direct_c=True)
        self.assertIn('= !!((x == 3));',result)
        self.assertIn('ODA_WITNESS_FAST unit.c::dep',result)
        self.assertNotIn('return x + 1;',result)
        response['relation']['cases'][0]['when']='1'
        with self.assertRaisesRegex(ValueError,'unconditional'):
            parse_generated_body(json.dumps(response),candidate,direct_c=True)

    @unittest.skipUnless(shutil.which('clang-13') and Path(
        '/home/codexklee/klee-checkpoint-build-make/bin/klee').exists(), 'KLEE/Clang required')
    def test_real_negative_return_witness_retains_signed_type(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);runtime=Path('/snap/klee/current/usr/local')
            klee='/home/codexklee/klee-checkpoint-build-make/bin/klee'
            code=('#include <klee/klee.h>\nint dep(int x) { return x - 1; }\n'
                  'int target(int n) { if (dep(n)<0) return 1; return 0; }\n'
                  'int main(void) { int n; klee_make_symbolic(&n,4,"input"); return target(n); }\n')
            (root/'unit.c').write_text(code)
            _,candidates=discover(root,['unit.c'],'unit.c::target',{'unit.c':{3}},
                typed=True,compiled_c=True,direct_link=True,cflags=['-I'+str(runtime/'include')])
            candidate=next(c for c in candidates if c['name']=='dep')
            candidate['target_goals']=[dict(line=3,condition='dep(n)<0',required_outcome='true')]
            subprocess.run(['clang-13','-O0','-g','-emit-llvm','-c','-I'+str(runtime/'include'),
                            root/'unit.c','-o',root/'baseline-0.bc'],check=True)
            test=root/'input.ktest';make_ktest(test,{'input':bytes(4)})
            proposal=json.dumps(dict(base_ktest=test.name,objects={'input':'00000000'},
                target_line=3,outcome='true',expected_observations=[
                    dict(name='oda_path_result',operator='<',value=0)]))
            env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(runtime/'lib/klee/runtime'))
            result=confirm(candidate,proposal,[test],root,root,['unit.c'],root/'witness',
                'clang-13',klee,runtime,['-I'+str(runtime/'include')],{},env,
                dict(name='target',file='unit.c',first_line=3,last_line=3),30)
            self.assertEqual(result['status'],'confirmed',result)
            output=next(v for v in result['matched_call']['exit']['values'] if v['name']=='oda_path_result')
            self.assertEqual(output['value'],0xffffffff)
            self.assertEqual(output['c_type'],'int')

    @unittest.skipUnless(shutil.which('clang-13') and Path(
        '/home/codexklee/klee-checkpoint-build-make/bin/klee').exists(), 'KLEE/Clang required')
    def test_real_original_replay_confirms_one_dependency_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            runtime=Path('/snap/klee/current/usr/local')
            klee='/home/codexklee/klee-checkpoint-build-make/bin/klee'
            code=('#include <klee/klee.h>\n'
                  'int dep(int x) { return x + 1; }\n'
                  'int target(int n) { if (dep(n)==4) return 0; return 1; }\n'
                  'int main(void) { int n; klee_make_symbolic(&n,4,"input");'
                  ' (void)dep(3); return target(n); }\n')
            (root/'unit.c').write_text(code)
            _,candidates=discover(root,['unit.c'],'unit.c::target',{'unit.c':{3}},
                typed=True,compiled_c=True,direct_link=True,
                cflags=['-I'+str(runtime/'include')])
            candidate=next(c for c in candidates if c['name']=='dep')
            candidate['target_goals']=[dict(line=3,condition='dep(n)==4',required_outcome='true')]
            subprocess.run(['clang-13','-O0','-g','-emit-llvm','-c',
                '-I'+str(runtime/'include'),root/'unit.c','-o',root/'baseline-0.bc'],check=True)
            env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(runtime/'lib/klee/runtime'))
            subprocess.run([klee,'--output-dir='+str(root/'baseline'),'--max-time=5s',
                root/'baseline-0.bc'],env=env,capture_output=True,check=True,timeout=15)
            tests=list((root/'baseline').glob('*.ktest'))
            self.assertTrue(tests)
            proposal=json.dumps(dict(base_ktest=tests[0].name,objects={
                'input':(3).to_bytes(4,'little').hex()},target_line=3,outcome='true',
                expected_observations=[dict(name='oda_path_result',operator='==',value=4)]))
            result=confirm(candidate,proposal,tests,root,root,['unit.c'],root/'witness',
                'clang-13',klee,runtime,['-I'+str(runtime/'include')],{},env,
                dict(name='target',file='unit.c',first_line=3,last_line=3),30)
            self.assertEqual(result['status'],'confirmed',result)
            replay=json.loads((root/'witness/original-replay/report.json').read_text())
            self.assertEqual(replay['mode'],'original_witness_replay')
            self.assertFalse((root/'witness/original-replay/summary').exists())
            self.assertEqual(len(replay['tests']),1)
            self.assertIn('--max-time=30s',replay['tests'][0]['original_command'])
            self.assertIn('--max-solver-time=30s',replay['tests'][0]['original_command'])
            wrong=json.loads(proposal);wrong['objects']['input']=(4).to_bytes(4,'little').hex()
            local=confirm(candidate,json.dumps(wrong),tests,root,root,['unit.c'],root/'local-witness',
                'clang-13',klee,runtime,['-I'+str(runtime/'include')],{},env,
                dict(name='target',file='unit.c',first_line=3,last_line=3),30)
            self.assertEqual(local['status'],'confirmed',local)
            self.assertFalse(local['target_binding_checked'])
            wrong['expected_observations'][0]['value']=99
            missed=confirm(candidate,json.dumps(wrong),tests,root,root,['unit.c'],root/'wrong-witness',
                'clang-13',klee,runtime,['-I'+str(runtime/'include')],{},env,
                dict(name='target',file='unit.c',first_line=3,last_line=3),30)
            self.assertEqual(missed['status'],'unverified',missed)
            self.assertIn('No complete candidate call',missed['reason'])
            candidate['confirmed_witness']=result
            candidate['c_stub_report']=dict(status='provisional',lifecycle=dict(generated=True))
            from examples.online_summary.direction_models import direction_obligations
            directions=direction_obligations(candidate)
            body=parse_generated_body(json.dumps(dict(relation=dict(
                cases=[dict(when='x == 3',body='{ return 4; }',direction_ids=[directions[0]['id']],
                            **{'return':'4'},writes={},
                            source_evidence=['x + 1'])]))),candidate,direct_c=True)
            module=build_policy(root,root,['unit.c'],[candidate],{candidate['key']:body},1,
                'clang-13',runtime,['-I'+str(runtime/'include')],{})
            subprocess.run([klee,'--silent-klee-assume','--output-dir='+str(root/'policy'),'--max-time=5s',module],
                env=env,capture_output=True,check=True,timeout=15)
            policy_tests=list((root/'policy').glob('*.ktest'))
            self.assertTrue(policy_tests)
            checked=validate(root,root,[candidate],['unit.c'],{candidate['key']:body},
                policy_tests,root/'checked','clang-13',klee,runtime,
                ['-I'+str(runtime/'include')],{},env,budget=30,
                target=dict(name='target',file='unit.c',first_line=3,last_line=3))
            self.assertIn(candidate['key'],checked['checked_summary_keys'],checked)


if __name__ == '__main__':
    unittest.main()
