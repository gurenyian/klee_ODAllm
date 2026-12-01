"""Actual compiled relation checks, including automatic counterexample repair."""
import copy
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch

from examples.online_summary.relation_spec import Compiler, SpecError, repair_json_punctuation
from examples.online_summary.relation_verify import verify, instrument_effects
from examples.online_summary.structured_relations import synthesize, repair_feedback, semantic_changes, _request_worker

KLEE = '/home/codexklee/klee-checkpoint-build-make/bin/klee'
RUNTIME = Path('/snap/klee/current/usr/local')


def candidate(text, name, result, parameters):
    begin=text.index('{'); end=text.rindex('}')+1
    return dict(key='unit.c::'+name,file='unit.c',name=name,source=text,
        signature=result+' ('+', '.join(t for n,t in parameters)+')',return_type=result,
        parameters=[n for n,t in parameters],
        parameter_declarations=[dict(name=n,c_type=t) for n,t in parameters],
        original_body=text[begin:end],body_begin=begin,body_end=end,support_sources={})


class RelationSchemaTests(unittest.TestCase):
    def test_local_syntax_repair_only_inserts_unique_punctuation(self):
        bad='{"version":1,"result":["+",1,2}'
        repair=repair_json_punctuation(bad)
        self.assertEqual(repair['inserted'],']')
        self.assertEqual(json.loads(repair['response'])['result'],['+',1,2])
        self.assertIsNone(repair_json_punctuation('{"version":1,"result": undefined}'))
        self.assertIsNone(repair_json_punctuation('{"version":1,"result":"unterminated}'))

    def test_saved_extra_bracket_response_is_repaired_without_value_changes(self):
        text=(Path(__file__).parent/'fixtures/relation-extra-bracket.json.txt').read_text()
        repair=repair_json_punctuation(text)
        self.assertEqual(repair['offset'],859)
        self.assertEqual(repair['deleted'],']')
        self.assertEqual(repair['inserted'],'')
        self.assertEqual(repair['response'],text.strip()[:859]+text.strip()[860:])
        self.assertEqual(json.loads(repair['response'])['version'],1)

    def test_delimiter_edits_do_not_modify_values_or_string_contents(self):
        from examples.online_summary.relation_spec import apply_json_delimiter_edits
        text='{"version":1,"result":[1,2'
        self.assertEqual(json.loads(apply_json_delimiter_edits(text,{'edits':[
            dict(offset=len(text),delete='',insert=']}')]}))['result'],[1,2])
        for document,edit in [('{"x":1}',dict(offset=5,delete='1',insert='2')),
                              ('{"x":"]"}',dict(offset=6,delete=']',insert=''))]:
            with self.assertRaises(ValueError):
                apply_json_delimiter_edits(document,{'edits':[edit]})

    def test_repeated_format_response_switches_to_edits(self):
        from examples.online_summary.structured_relations import parse_candidate_response
        text='{"version":1,"result":["+",1,2'
        prompts=[]
        def request(model,prompt,timeout):
            prompts.append(prompt)
            if len(prompts)==1:return text
            return json.dumps({'edits':[dict(offset=len(text),delete='',insert=']}')]})
        with tempfile.TemporaryDirectory() as directory:
            row={}
            parsed=parse_candidate_response(text,Path(directory),row,{'parameter_declarations':[]},
                                            request,None,lambda:60)
            self.assertEqual(parsed['result'],['+',1,2])
            self.assertEqual([x['strategy'] for x in row['format_repairs']],['reserialize','delimiter_edits'])
            self.assertIn('identical invalid text',prompts[1])

    def test_unrepairable_format_stops_instead_of_repeating_semantic_attempts(self):
        from examples.online_summary.structured_relations import parse_candidate_response
        text='{"version":1,"result":undefined}'
        calls=[]
        def request(model,prompt,timeout):
            calls.append(prompt);return text
        with tempfile.TemporaryDirectory() as directory:
            row={}
            with self.assertRaises(json.JSONDecodeError):
                parse_candidate_response(text,Path(directory),row,{'parameter_declarations':[]},
                                         request,None,lambda:60)
            self.assertEqual(len(calls),2)
            self.assertTrue(row['format_exhausted'])
    def test_json_transport_falls_back_only_on_explicit_capability_rejection(self):
        class Connection:
            def send(self,value):self.message=value
            def close(self):pass
        class Model:
            def __init__(self,error):self.error=error;self.modes=[]
            def generate(self,prompt,system=None):
                self.modes.append(os.environ.get('ODA_LLM_JSON'))
                if len(self.modes)==1:raise ValueError(self.error)
                return '{}'
        with patch.dict(os.environ):
            model=Model('response_format is not supported');connection=Connection()
            _request_worker(connection,model,'json')
            self.assertEqual(model.modes,['1','0'])
            self.assertEqual(connection.message[0],'ok')
            self.assertTrue(connection.message[2]['fallback'])
            model=Model('HTTP 402 balance exhausted');connection=Connection()
            _request_worker(connection,model,'json')
            self.assertEqual(model.modes,['1'])
            self.assertEqual(connection.message[0],'error')
    def test_semantic_diff_ignores_prose_but_names_changed_node(self):
        self.assertEqual(semantic_changes({'result':1,'reason':'old'},{'result':1,'reason':'new'}),[])
        self.assertEqual(semantic_changes({'lets':[{'value':1}]},{'lets':[{'value':2}]}),['/lets/0/value'])
    def test_raw_c_and_unknown_variables_are_rejected(self):
        c=candidate('int f(int x) {return x;}','f','int',[('x','int')])
        for expression in ('x; system("bad")','missing',['call','f','x']):
            with self.assertRaises(SpecError):
                Compiler(c,dict(version=1,result=expression)).compile()

    def test_all_effects_staged_before_writes_and_original_retained(self):
        c=candidate('void f(int *p) {p[1]=p[0];}','f','void',[('p','int *')])
        spec=dict(version=1,memory={'p':dict(max=2,extent=2)},writes=[
            dict(pointer='p',index=1,value=['load','p',0])])
        body=Compiler(c,spec).compile()
        self.assertIn(c['original_body'],body)
        self.assertLess(body.index('goto oda_rel_fallback'),body.index('] = oda_rel_wv'))

    def test_effect_instrumentation_blocks_unknown_and_mutable_state(self):
        ir='@count = global i32 0\ndefine i32 @f() {\n  store i32 1, i32* @count\n  call void @opaque()\n  ret i32 0\n}\n'
        code,sites=instrument_effects(ir)
        self.assertEqual(len(sites),2)
        self.assertEqual(code.count('call void @oda_rel_unsupported_effect()'),2)

    def test_repair_feedback_keeps_counterexample_not_build_noise(self):
        feedback=repair_feedback(dict(status='unverified', failure_kind='unsupported_effect',
            commands=['large compile command'],effect_checks=[dict(reason='unexecuted')],
            counterexamples=[dict(decoded=[dict(name='input_x',unsigned=1)],detail='actual failure')]))
        self.assertNotIn('commands',feedback)
        self.assertNotIn('effect_checks',feedback)
        self.assertEqual(feedback['counterexamples'][0]['decoded'][0]['unsigned'],1)
        self.assertTrue(feedback['repair_obligations'])


@unittest.skipUnless(shutil.which('clang-13') and Path(KLEE).is_file(), 'Compiled KLEE verifier required')
class CompiledRelationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()
    def check(self,c,spec,label='proof',**options):
        (self.root/'unit.c').write_text(c['source'])
        return verify(c,spec,self.root,self.root,['unit.c'],self.root/label,
            'clang-13',KLEE,RUNTIME,budget=35,**options)

    def test_guard_witness_is_not_equivalence(self):
        c,spec=self.arithmetic();spec['result']=99
        guard=self.check(c,spec,'guard',phase='guard')
        self.assertEqual(guard['status'],'reachable',guard)
        self.assertTrue(guard['witnesses'][0]['objects'])
        self.assertEqual(self.check(c,spec,'full')['status'],'rejected')

    def test_unreadable_counterexample_is_unverified_and_retained(self):
        c,spec=self.arithmetic()
        with patch('oda_commit.read_ktest',side_effect=struct.error('truncated KTest')):
            report=self.check(c,spec,phase='guard')
        self.assertEqual(report['status'],'unverified')
        self.assertEqual(report['failure_kind'],'counterexample_artifact_error')
        self.assertTrue(report['counterexample_read_errors'])
        self.assertTrue((self.root/'proof/verification.json').is_file())

    def test_empty_guard_has_condition_evidence(self):
        c,spec=self.arithmetic();spec['guard']=['>', 'n',5];spec['requires']=['<','n',3]
        report=self.check(c,spec,phase='guard')
        self.assertEqual(report['failure_kind'],'empty_guard',report)
        self.assertTrue(report['rejected_checks'])
        self.assertEqual(report['guard_specification']['requires'],spec['requires'])

    def test_history_regression_checks_old_input_not_old_observations(self):
        c,spec=self.arithmetic();wrong=copy.deepcopy(spec);wrong['result']=['+',spec['result'],1]
        old=self.check(c,wrong,'old')['counterexamples']
        self.assertEqual(self.check(c,wrong,'still-wrong',phase='regression',replay_cases=old)['status'],'rejected')
        self.assertEqual(self.check(c,spec,'fixed',phase='regression',replay_cases=old)['status'],'regression_passed')
        excluded=copy.deepcopy(spec);excluded['guard']=False
        self.assertEqual(self.check(c,excluded,'excluded',phase='regression',replay_cases=old)['status'],'regression_passed')
        self.assertEqual(self.check(c,excluded,'empty',phase='guard')['failure_kind'],'empty_guard')

    def test_invalid_json_is_repaired_from_complete_raw_response(self):
        c,spec=self.arithmetic();(self.root/'unit.c').write_text(c['source'])
        malformed=json.dumps(spec)[:-2];prompts=[]
        def request(model,prompt,timeout):
            if prompt.startswith('Analyze the candidate SOURCE'):
                return json.dumps(dict(type='relation_plan',partitions=['test']))
            prompts.append(prompt)
            return malformed if len(prompts)==1 else json.dumps(spec)
        body,_,error=synthesize(c,'',{},self.root,self.root,['unit.c'],self.root/'format',None,
            'clang-13',KLEE,RUNTIME,budget=80,requester=request)
        self.assertIsNone(error)
        self.assertIn(malformed,prompts[1])
        self.assertTrue(prompts[1].startswith('Repair ONLY'))
        self.assertIn('offset',prompts[1])
        self.assertEqual([s['phase'] for s in c['input_relation_verification']['stages']],['guard','full'])
        self.assertFalse(c['structured_relation_report']['lifecycle']['loaded'])
        self.assertEqual(c['structured_relation_report']['accepted_attempt'],1)
        self.assertEqual(c['structured_relation_report']['plan_normalization']['alias'],'type -> kind')
        self.assertEqual(c['relation_plan']['partitions'],['test'])

    def test_claimed_repair_must_change_diagnosed_node(self):
        c,spec=self.arithmetic();(self.root/'unit.c').write_text(c['source'])
        wrong=copy.deepcopy(spec);wrong['result']=['+',spec['result'],1]
        irrelevant=copy.deepcopy(wrong);irrelevant['guard']=True
        responses=iter([wrong,irrelevant,spec])
        def request(model,prompt,timeout):
            if prompt.startswith('Analyze the candidate SOURCE'):
                return json.dumps(dict(kind='relation_plan',partitions=['first','alternative']))
            if prompt.startswith('Diagnose the failed relation'):
                return json.dumps(dict(kind='repair_diagnosis',target_paths=['/result']))
            return json.dumps(next(responses))
        _,_,error=synthesize(c,'',{},self.root,self.root,['unit.c'],self.root/'targeted',None,
            'clang-13',KLEE,RUNTIME,budget=80,requester=request)
        self.assertIsNone(error)
        rows=c['structured_relation_report']['attempts']
        self.assertEqual(rows[1]['status'],'repair_not_applied')
        self.assertEqual(rows[1]['repair_target_changes'],{'/result':False})
        self.assertEqual(rows[2]['repair_target_changes'],{'/result':True})

    def test_repeated_failed_spec_switches_partition_before_next_request(self):
        c,spec=self.arithmetic();(self.root/'unit.c').write_text(c['source'])
        wrong=copy.deepcopy(spec);wrong['guard']=False;prompts=[]
        def request(model,prompt,timeout):
            if prompt.startswith('Analyze the candidate SOURCE'):
                return json.dumps(dict(kind='relation_plan',partitions=['first partition','second partition']))
            prompts.append(prompt)
            return json.dumps(wrong if len(prompts)<3 else spec)
        body,_,error=synthesize(c,'',{},self.root,self.root,['unit.c'],self.root/'switch',None,
            'clang-13',KLEE,RUNTIME,budget=80,requester=request)
        self.assertIsNone(error)
        self.assertTrue(c['structured_relation_report']['partition_switches'])
        self.assertIn('second partition',prompts[2])
        self.assertEqual(c['structured_relation_report']['attempts'][0]['verification']['stages'][0]['phase'],'guard')
    def arithmetic(self):
        c=candidate('unsigned int f(unsigned int n) {unsigned int v=0; for(unsigned int i=0;i<n;++i) v+=i; return v;}',
                    'f','unsigned int',[('n','unsigned int')])
        spec=dict(version=1,scalars={'n':dict(min=0,max=12)},result=['/', ['*','n',['-','n',1]],2])
        return c,spec
    def test_algebraic_loop_summary_verified(self):
        c,spec=self.arithmetic(); report=self.check(c,spec)
        self.assertEqual(report['status'],'verified',report)
        self.assertGreater(report['fast_path_hits'],0)
    def test_wrong_result_has_real_counterexample(self):
        c,spec=self.arithmetic(); spec['result']=['+',spec['result'],1]
        report=self.check(c,spec)
        self.assertEqual(report['status'],'rejected',report)
        self.assertTrue(report['counterexamples'])
        values={v['name']:v['unsigned'] for v in report['counterexamples'][0]['decoded']}
        self.assertNotEqual(values['observed_original'],values['observed_summary'])
    def test_array_branch_reduction_verified(self):
        c=candidate('#include <stddef.h>\nint f(const unsigned char *p, size_t n) {int v=0; for(size_t i=0;i<n;++i) if(p[i]) ++v; return v;}',
                    'f','int',[('p','const unsigned char *'),('n','size_t')])
        spec=dict(version=1,scalars={'n':dict(min=1,max=3)},memory={'p':dict(max=3,extent='n')},
            result=['fold',dict(index='i',acc='v',type='int',start=0,end='n',limit=3,initial=0,
                                step=['+','v',['!=',['load','p','i'],0]])])
        report=self.check(c,spec)
        self.assertEqual(report['status'],'verified',report)
    def test_output_pointer_and_unchanged_memory_verified(self):
        c=candidate('int f(int *p, int x) {p[0]=x; return 0;}','f','int',[('p','int *'),('x','int')])
        spec=dict(version=1,memory={'p':dict(max=2,extent=2)},writes=[dict(pointer='p',index=0,value='x')],result=0)
        report=self.check(c,spec)
        self.assertEqual(report['status'],'verified',report)
        broken=copy.deepcopy(spec); broken['writes'].append(dict(pointer='p',index=1,value=0))
        self.assertEqual(self.check(c,broken,'bad')['status'],'rejected')
    def test_empty_guard_is_rejected(self):
        c,spec=self.arithmetic(); spec['guard']=False
        report=self.check(c,spec)
        self.assertEqual(report['status'],'rejected',report)
        self.assertIn('Empty',report['reason'])
    def test_end_pointer_has_unrestricted_prior_bits(self):
        c=candidate('#include <stddef.h>\nint f(const char *p,size_t n,const char **e) {*e=p+n;return 0;}',
                    'f','int',[('p','const char *'),('n','size_t'),('e','const char **')])
        spec=dict(version=1,scalars={'n':dict(min=1,max=2)},memory={
            'p':dict(max=2,extent='n'),'e':dict(max=1,extent=1,points_to='p')},
            writes=[dict(pointer='e',value=['ptr','p','n'])],result=0)
        report=self.check(c,spec)
        self.assertEqual(report['status'],'verified',report)
        del spec['memory']['e']['points_to']
        self.assertEqual(self.check(c,spec,'inferred')['status'],'verified')
        self.assertNotIn('points_to',spec['memory']['e'])
        spec['writes']=[]
        self.assertEqual(self.check(c,spec,'missing-write')['status'],'rejected')
    def test_mutable_global_effect_cannot_pass(self):
        c=candidate('static int count; int f(int x) {++count; return x;}','f','int',[('x','int')])
        report=self.check(c,dict(version=1,result='x'))
        self.assertEqual(report['status'],'unverified',report)
        self.assertEqual(report['failure_kind'],'unsupported_effect')
        self.assertTrue(any('global' in e['reason'] for e in report['effect_checks']))

    def test_guarded_partition_bypasses_unsupported_effect(self):
        c=candidate('static int error; int f(int x) {if(x<0) {error=1;return -1;} return x;}',
                    'f','int',[('x','int')])
        spec=dict(version=1,guard=['>=','x',0],result='x')
        self.assertEqual(self.check(c,spec)['status'],'verified')
        self.assertIn(c['original_body'],Compiler(c,spec).compile())
        spec['result']=['^','x',1]
        self.assertEqual(self.check(c,spec,'wrong')['status'],'rejected')

    def test_effect_counterexample_repairs_applicability(self):
        c=candidate('static int error; int f(int x) {if(x<0) {error=1;return -1;} return x;}',
                    'f','int',[('x','int')])
        (self.root/'unit.c').write_text(c['source'])
        prompts=[]
        def request(model,prompt,timeout):
            if prompt.startswith('Analyze the candidate SOURCE'):
                return json.dumps(dict(kind='relation_plan',partitions=['controlled partial domain']))
            if prompt.startswith('Diagnose the failed relation'):
                return json.dumps(dict(kind='repair_diagnosis',proposed_relation_change='guard x >= 0'))
            prompts.append(prompt)
            return json.dumps(dict(version=1,guard=True if len(prompts)==1 else ['>=','x',0],result='x'))
        body,seconds,failure=synthesize(c,'',{},self.root,self.root,['unit.c'],self.root/'repair',None,
            'clang-13',KLEE,RUNTIME,budget=80,requester=request)
        self.assertIsNone(failure)
        self.assertIn('unsupported_effect',prompts[1])
        self.assertIn('repair_obligations',prompts[1])
        self.assertEqual(c['structured_relation_report']['accepted_attempt'],2)
        self.assertIn(c['original_body'],body)
    def test_derived_guard_and_conditional_reads(self):
        c=candidate('int f(const int *p,int flag) { return flag ? p[0] : 7; }',
                    'f','int',[('p','const int *'),('flag','int')])
        spec=dict(version=1,memory={'p':dict(max=1,extent=1)},lets=[
            dict(name='value',type='int',value=['select','flag',['load','p',0],7,'int'])],
            requires=['>=','value',0],result='value')
        self.assertEqual(self.check(c,spec)['status'],'verified')

    def test_inferred_select_type_keeps_reads_lazy_and_c_promotions(self):
        c=candidate('unsigned int f(const unsigned int *p,int flag) {return flag ? p[0] : -1;}',
                    'f','unsigned int',[('p','const unsigned int *'),('flag','int')])
        spec=dict(version=1,memory={'p':dict(max=1,extent=1)},
            result=['select','flag',['load','p',0],-1])
        self.assertEqual(self.check(c,spec)['status'],'verified')
        c=candidate('int f(const int *p,int flag) {return flag ? p[0] : 7;}',
                    'f','int',[('p','const int *'),('flag','int')])
        spec=dict(version=1,scalars={'flag':dict(min=0,max=0)},
            memory={'p':dict(max=1,extent=0)},result=['select','flag',['load','p',0],7])
        self.assertEqual(self.check(c,spec,'lazy')['status'],'verified')
    def test_boolean_short_circuit_does_not_evaluate_unsafe_read(self):
        c=candidate('#include <stddef.h>\nint f(const int *p,size_t n) {return n==0 || p[0]==7;}',
                    'f','int',[('p','const int *'),('n','size_t')])
        spec=dict(version=1,scalars={'n':dict(min=0,max=1)},memory={'p':dict(max=1,extent='n')},
                  result=['or',['==','n',0],['==',['load','p',0],7]])
        self.assertEqual(self.check(c,spec)['status'],'verified')
    def test_explicit_select_type_preserves_unsigned_wrap(self):
        c=candidate('int f(void) {return 1;}','f','int',[])
        spec=dict(version=1,result=['==',['+',
            ['select',True,4294967295,0,'unsigned int'],1],0])
        report=self.check(c,spec)
        self.assertEqual(report['status'],'verified',report.get('counterexamples'))
    def test_counterexample_is_consumed_by_next_spec_request(self):
        c,spec=self.arithmetic(); broken=copy.deepcopy(spec); broken['result']=['+',spec['result'],1]
        (self.root/'unit.c').write_text(c['source'])
        prompts=[]
        def request(model,prompt,timeout):
            if prompt.startswith('Analyze the candidate SOURCE'):
                return json.dumps(dict(kind='relation_plan',partitions=['test controlled proposal']))
            if prompt.startswith('Diagnose the failed relation'):
                return json.dumps(dict(kind='repair_diagnosis',proposed_relation_change='remove added one'))
            prompts.append(prompt)
            return json.dumps(broken if len(prompts)==1 else spec)
        body,seconds,failure=synthesize(c,'',{},self.root,self.root,['unit.c'],self.root/'loop',None,
            'clang-13',KLEE,RUNTIME,budget=80,requester=request)
        self.assertIsNone(failure)
        self.assertIn('observed_original',prompts[1])
        self.assertIn('repair_diagnosis',prompts[1])
        self.assertEqual(c['structured_relation_report']['accepted_attempt'],2)
        self.assertEqual([s['phase'] for s in c['input_relation_verification']['stages']],['guard','regression','full'])
        self.assertIn(c['original_body'],body)

    def test_counterexample_localizes_wrong_prefix_count(self):
        c=candidate('int f(const int *p) {int n=0;for(int i=0;i<3;++i) {if(!p[i]) break;++n;}return n;}',
                    'f','int',[('p','const int *')])
        wrong=dict(version=1,memory={'p':dict(max=3,extent=3)},lets=[dict(
            name='count',type='int',value=['fold',dict(index='i',acc='v',type='int',
            start=0,end=3,limit=3,initial=0,step=['+','v',['!=',['load','p','i'],0]])])],result='count')
        report=self.check(c,wrong)
        self.assertEqual(report['status'],'rejected')
        location=report['localization'][0]
        self.assertEqual(location['summary_dependency_cone'][0]['binding']['name'],'count')
        self.assertIsNotNone(location['summary_dependency_cone'][0]['concrete_value'])
        self.assertTrue(any('break' in line['code'] for line in location['source_control_excerpts']))
        self.assertNotIn('summary_let_',Compiler(c,wrong).compile())
        fixed=copy.deepcopy(wrong)
        fixed['lets'][0]['value'][1]['step']=['select',
            ['and',['==','v','i'],['!=',['load','p','i'],0]],['+','v',1],'v']
        self.assertEqual(self.check(c,fixed,'fixed')['status'],'verified')


if __name__=='__main__': unittest.main()
