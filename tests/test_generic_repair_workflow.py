"""Generic repair routing with controlled model faults and real C/KLEE proofs."""
import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from examples.online_summary.structured_relations import synthesize, repair_route, control_json, RequestFailure
from examples.online_summary.relation_verify import verify
from tests.test_structured_relations import candidate, KLEE, RUNTIME


class RepairRoutingTests(unittest.TestCase):
    def test_planning_allows_slow_response_but_respects_remaining_budget(self):
        for budget, overrides, cap, succeeds in (
                (110, {}, 60, True), (20, {}, 19, False),
                (110, {'planning_budget': 75}, 75, True)):
            with self.subTest(budget=budget, overrides=overrides), tempfile.TemporaryDirectory() as temporary:
                c=candidate('int f(int x){return x;}','f','int',[('x','int')])
                c['compiler_active_source']=c['source'];root=Path(temporary);clock=[0.0];calls=[]
                def request(model,prompt,timeout):
                    calls.append(timeout)
                    clock[0]+=min(35,timeout)
                    if timeout<35:raise TimeoutError('Simulated planning deadline')
                    return json.dumps(dict(kind='relation_plan',partitions=[]))
                with patch('examples.online_summary.structured_relations.time.monotonic',side_effect=lambda:clock[0]):
                    synthesize(c,'',{},root,root,[],root/'run',None,
                        'clang-13',KLEE,RUNTIME,budget=budget,requester=request,
                        max_attempts=0,repair_attempts=0,**overrides)
                report=c['structured_relation_report']
                self.assertEqual(calls,[cap])
                self.assertEqual(report['planning_request_budget_seconds'],cap)
                self.assertEqual('semantic_plan' in report,succeeds)
                self.assertEqual(report['planning_seconds'],min(35,cap))

    def test_service_failure_during_control_stages_stops(self):
        for stage in ('replan','diagnosis'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as temporary:
                c=candidate('int f(int x){return x;}','f','int',[('x','int')])
                c['compiler_active_source']=c['source'];calls=[]
                feedback=dict(failure_kind='unsupported_relation',reason='unsupported') if stage=='replan' else dict(
                    failure_kind='behavior_or_safety_error',counterexamples=[{'x':1}])
                c['structured_relation_report']=dict(last_feedback=feedback)
                def request(*args):
                    calls.append(args)
                    if len(calls)==1:return json.dumps(dict(kind='relation_plan',partitions=[]))
                    raise RequestFailure('HTTP 402 insufficient balance')
                root=Path(temporary)
                body,_,error=synthesize(c,'',{},root,root,[],root/'run',None,
                    'clang-13',KLEE,RUNTIME,requester=request)
                self.assertIsNone(body);self.assertIn('402',error);self.assertEqual(len(calls),2)
                self.assertEqual(c['structured_relation_report']['stop_reason'],'stop_service')

    def test_service_failure_stops_without_repeated_requests(self):
        with tempfile.TemporaryDirectory() as temporary:
            c=candidate('int f(int x){return x;}','f','int',[('x','int')])
            c['compiler_active_source']=c['source'];calls=[]
            def request(*args):
                calls.append(args);raise RequestFailure('HTTP 402 insufficient balance')
            root=Path(temporary)
            body,_,error=synthesize(c,'',{},root,root,[],root/'run',None,
                'clang-13',KLEE,RUNTIME,requester=request)
            self.assertIsNone(body);self.assertIn('402',error);self.assertEqual(len(calls),1)
            self.assertEqual(c['structured_relation_report']['stop_reason'],'stop_service')

    def test_exhausted_budget_does_not_start_requests(self):
        with tempfile.TemporaryDirectory() as temporary:
            c=candidate('int f(int x){return x;}','f','int',[('x','int')])
            c['compiler_active_source']=c['source'];root=Path(temporary)
            def request(*args):self.fail('No budget for a request')
            body,_,_=synthesize(c,'',{},root,root,[],root/'run',None,
                'clang-13',KLEE,RUNTIME,budget=0,requester=request)
            self.assertIsNone(body)
            self.assertEqual(c['structured_relation_report']['stop_reason'],'budget_exhausted')

    def test_routes_are_stage_based(self):
        for kind,action in [('schema_error','repair_schema'),('compile_error','repair_schema'),
                            ('empty_guard','change_partition'),('unsupported_relation','change_partition'),
                            ('unsupported_effect','change_partition'),('solver_timeout','simplify_proof'),
                            ('counterexample_artifact_error','stop_infrastructure'),
                            ('behavior_or_safety_error','repair_relation')]:
            self.assertEqual(repair_route(dict(failure_kind=kind))[0],action)
        self.assertEqual(repair_route(dict(failure_kind='request_error',reason='HTTP 402'))[0],'stop_service')
        self.assertEqual(repair_route(dict(failure_kind='json_syntax',format_exhausted=True))[0],'replan')

    def test_control_aliases_and_conflicts(self):
        for kind in ('relation_plan','repair_diagnosis'):
            value,alias=control_json(json.dumps(dict(type=kind,partitions=[],target_paths=[])),kind)
            self.assertTrue(alias);self.assertEqual(value['kind'],kind)
            with self.assertRaises(ValueError):
                control_json(json.dumps(dict(kind=kind,type='conflict',partitions=[])),kind)


@unittest.skipUnless(Path(KLEE).exists() and shutil.which('clang-13'),'KLEE/Clang required')
class GenericRepairIntegration(unittest.TestCase):
    def run_case(self,text,name,result,params,spec):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);(root/'unit.c').write_text(text)
            c=candidate(text,name,result,params)
            wrong=copy.deepcopy(spec);wrong['result']=['+',spec['result'],1]
            schema=copy.deepcopy(spec);schema['result']='unknown_binding'
            responses=iter([schema,wrong,spec]);calls=[]
            def request(model,prompt,timeout):
                calls.append(prompt)
                if prompt.startswith('Analyze the candidate SOURCE'):
                    return '{"kind":"relation_plan","partitions":'
                if prompt.startswith('Repair the control JSON'):
                    if 'repair_diagnosis' in prompt.split('RAW RESPONSE:')[-1]:
                        return json.dumps(dict(type='repair_diagnosis',target_paths=['/result']))
                    return json.dumps(dict(type='relation_plan',partitions=[{'runtime_guard':'derived by candidate'}]))
                if prompt.startswith('Diagnose the failed relation'):
                    return '{"kind":"repair_diagnosis","target_paths":'
                return json.dumps(next(responses))
            body,_,error=synthesize(c,'',{},root,root,['unit.c'],root/'run',None,
                'clang-13',KLEE,RUNTIME,budget=100,max_attempts=1,repair_attempts=2,requester=request)
            self.assertIsNone(error);self.assertIsNotNone(body)
            report=c['structured_relation_report']
            self.assertEqual(report['accepted_attempt'],3)
            self.assertEqual([x['action'] for x in report['transitions']],['generate','repair_schema','repair_relation'])
            self.assertTrue(report['attempts'][2]['repair_reserve'])
            self.assertTrue(report['counterexample_history'])
            self.assertEqual([x['phase'] for x in c['input_relation_verification']['stages']],['guard','regression','full'])
            self.assertTrue((root/'run/plan-protocol/repair-1-response.txt').exists())
            self.assertTrue((root/'run/attempt-3/diagnosis-protocol/repair-1-response.txt').exists())

    def test_scalar_schema_counterexample_repair(self):
        self.run_case('unsigned int shift(unsigned int n){return n+2;}','shift','unsigned int',
            [('n','unsigned int')],dict(version=1,scalars={'n':dict(min=0,max=8)},result=['+','n',2]))

    def test_array_schema_counterexample_repair(self):
        self.run_case('int count(const unsigned char *p){int n=0;for(int i=0;i<2;i++)if(p[i])n++;return n;}',
            'count','int',[('p','const unsigned char *')],dict(version=1,memory={'p':dict(max=2,extent=2)},
                result=['+',['!=',['load','p',0],0],['!=',['load','p',1],0]]))

    def test_pointer_schema_counterexample_repair(self):
        self.run_case('#include <stddef.h>\nint advance(const char*p,size_t n,const char**e){*e=p+n;return 0;}',
            'advance','int',[('p','const char *'),('n','size_t'),('e','const char **')],
            dict(version=1,scalars={'n':dict(min=1,max=4)},memory={
                'p':dict(max=4,extent='n'),'e':dict(max=1,extent=1,points_to='p')},
                writes=[dict(pointer='e',value=['ptr','p','n'])],result=0))

    def test_format_stagnation_replans_without_losing_the_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);text='int identity(int x){return x;}'
            (root/'unit.c').write_text(text)
            c=candidate(text,'identity','int',[('x','int')]);plans=[]
            bad='{"version":1,"result":undefined}'
            def request(model,prompt,timeout):
                if prompt.startswith('Analyze the candidate SOURCE'):
                    plans.append(prompt)
                    return json.dumps(dict(kind='relation_plan',partitions=[{'description':'identity partition'}]))
                if len(plans)==1:return bad
                return json.dumps(dict(version=1,result='x'))
            body,_,error=synthesize(c,'',{},root,root,['unit.c'],root/'run',None,
                'clang-13',KLEE,RUNTIME,budget=70,max_attempts=1,requester=request)
            self.assertIsNone(error);self.assertIsNotNone(body)
            self.assertEqual(c['structured_relation_report']['accepted_attempt'],2)
            self.assertEqual(c['structured_relation_report']['transitions'][1]['action'],'replan')
            self.assertTrue((root/'run/attempt-1/format-2/response.txt').exists())

    def test_solver_error_is_not_added_to_counterexamples(self):
        import subprocess
        real_run=subprocess.run
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);text='int identity(int x){return x;}'
            (root/'unit.c').write_text(text)
            c=candidate(text,'identity','int',[('x','int')])
            def run(args,**kwargs):
                if args[0]!=KLEE:return real_run(args,**kwargs)
                output=Path(next(x.split('=',1)[1] for x in args if x.startswith('--output-dir=')))
                output.mkdir();(output/'test000001.solver.err').write_text('Query timed out (fork).')
                (output/'test000001.ktest').write_bytes(b'not a counterexample')
                return SimpleNamespace(returncode=1,stdout='',stderr='Query timed out (fork).')
            with patch('examples.online_summary.relation_verify.subprocess.run',side_effect=run):
                report=verify(c,dict(version=1,result='x'),root,root,['unit.c'],root/'proof',
                              'clang-13',KLEE,RUNTIME)
            self.assertEqual(report['status'],'unverified')
            self.assertEqual(report['failure_kind'],'solver_timeout')
            self.assertEqual(report['counterexamples'],[])
            self.assertEqual(report['counterexample_read_errors'],[])


if __name__=='__main__':unittest.main()
