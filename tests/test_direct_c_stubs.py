"""Direct C production route, compiled replacement and concrete KTest evidence."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from examples.online_summary.direct_link import (generate, build_policy, interface_error,
    summary_lifecycle, validation_rejection_feedback, caller_output_obligations,
    parse_generated_body)
from examples.online_summary.dynamic import discover
from examples.online_summary.ktest_validation import validate
from examples.online_summary.c_path_capture import instrument as instrument_c_path, return_source_range

KLEE='/home/codexklee/klee-checkpoint-build-make/bin/klee'
RUNTIME=Path('/snap/klee/current/usr/local')


class GenerationRoutingTests(unittest.TestCase):
    def candidate(self):
        body='{ if (x) *output = 1; else *output = 1; }'
        return dict(key='unit.c::dep',name='dep',file='unit.c',target_goals=[],
            source='void dep(int *output, int x) '+body,original_body=body,
            support_sources={},effect_inventory=dict(direct_memory_writes=[
                dict(formal_references=['output'])]))

    def test_no_goal_generates_void_write_summary_without_target_witness(self):
        for baseline_tests in ([], ['existing.ktest']):
            with self.subTest(baseline_tests=baseline_tests), tempfile.TemporaryDirectory() as tmp:
                candidate=self.candidate()
                candidate['confirmed_witness']={'status':'confirmed','stale':True}
                response=json.dumps(dict(body='{ *output = 1; }',relation=dict(cases=[
                    dict(when='1',**{'return':None},writes={'output':'1'},
                         source_evidence=['both original branches assign *output = 1'])])))
                with patch('examples.online_summary.c_stub_context.prepare_context',
                           return_value={'text':'typedef int Output;','limitations':[]}), \
                     patch('examples.online_summary.direct_link.request_model',return_value=response) as request, \
                     patch('examples.online_summary.witness.confirm') as witness:
                    body,_,failure=generate(candidate,'int main(void);',None,Path(tmp),Mock(),
                        verification=dict(validation_mode='ktest_paths',budget=10,
                                          baseline_tests=baseline_tests,baseline_uncovered=[]))
                self.assertIsNone(failure)
                self.assertIn('= (1) ? 0 : -1;',body)
                self.assertIn('*output = 1;',body)
                self.assertTrue(candidate['exploration_domain']['original_fallback'])
                self.assertEqual(request.call_count,1)
                self.assertIn('NO TARGET PREDICATE',request.call_args.args[1])
                prompt=request.call_args.args[1]
                self.assertIn('ENVIRONMENT-SAFE INLINE C',prompt)
                self.assertIn('every relation.cases.when guard',prompt)
                self.assertIn('Do not introduce new ordinary function calls or helper macros',prompt)
                self.assertIn('Only access members of complete types visible in this translation unit',prompt)
                self.assertIn('Existing calls from the original candidate may be retained',prompt)
                witness.assert_not_called()
                self.assertNotIn('confirmed_witness',candidate)
                self.assertEqual(candidate['c_stub_report']['generation_route'],'source_simplification')
                self.assertEqual(candidate['c_stub_report']['lifecycle'],dict(generated=True,verified=False))

    def test_targeted_generation_does_not_read_or_replay_baseline_ktests(self):
        from examples.online_summary.direction_models import direction_obligations
        for baseline_tests in (None, [], [Path('missing-baseline.ktest')]):
            for feedback in (None, {'kind': 'validation_rejection', 'reason': 'actual output differs'}):
                with self.subTest(baseline_tests=baseline_tests, repair=bool(feedback)), tempfile.TemporaryDirectory() as tmp:
                    candidate = self.candidate()
                    candidate['target_goals'] = [dict(line=4, condition='output > 0', required_outcome='true')]
                    candidate['confirmed_witness'] = {'status': 'confirmed', 'stale': True}
                    ids = [d['id'] for d in direction_obligations(candidate)]
                    response = json.dumps(dict(relation=dict(cases=[dict(
                        when='1', body='{ *output = 1; return; }', **{'return': None},
                        writes={'output': '1'}, source_evidence=['both branches write 1'], direction_ids=ids)])))
                    verification = dict(validation_mode='ktest_paths', budget=20)
                    if baseline_tests is not None:
                        verification['baseline_tests'] = baseline_tests
                    with patch('examples.online_summary.c_stub_context.prepare_context', return_value={'text': '', 'limitations': []}), \
                         patch('examples.online_summary.direct_link.request_model', return_value=response) as request, \
                         patch('oda_commit.read_ktest', side_effect=AssertionError('must not read baseline')) as read, \
                         patch('examples.online_summary.witness.confirm', side_effect=AssertionError('must not precheck')) as witness, \
                         patch('examples.online_summary.direct_link.validate_ktests') as check:
                        body, _, failure = generate(candidate, 'int main(void);', feedback,
                            Path(tmp), Mock(), verification=verification)
                    self.assertIsNone(failure)
                    self.assertIn('*output = 1;', body)
                    self.assertIn('= (1) ? 0 : -1;', body)
                    self.assertNotIn('ODA_WITNESS_FAST', body)
                    self.assertEqual(request.call_count, 1)
                    self.assertIn('No baseline KTest or original-program witness is required', request.call_args.args[1])
                    self.assertGreater(request.call_args.args[2], 0)
                    self.assertLessEqual(request.call_args.args[2], 20)
                    read.assert_not_called()
                    witness.assert_not_called()
                    check.assert_not_called()
                    self.assertNotIn('confirmed_witness', candidate)
                    self.assertEqual(candidate['c_stub_report']['generation_route'], 'predicate_guided_c')
                    self.assertFalse(candidate['c_stub_report']['baseline_ktest_required'])
                    self.assertEqual(candidate['c_stub_report']['pre_generation_witness'], 'disabled')
                    self.assertEqual(candidate['c_stub_report']['lifecycle'], dict(generated=True, verified=False))
                    self.assertFalse(list(Path(tmp).glob('witness*')))

    def test_no_goal_null_body_preserves_model_reason(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch('examples.online_summary.c_stub_context.prepare_context',
                   return_value={'text':'','limitations':[]}), \
             patch('examples.online_summary.direct_link.request_model',return_value=json.dumps(
                 dict(body=None,reason='Already a single necessary state write'))):
            candidate=self.candidate()
            body,_,failure=generate(candidate,'',None,Path(tmp),Mock(),
                verification=dict(validation_mode='ktest_paths',budget=10,
                                  baseline_tests=[],baseline_uncovered=[]))
        self.assertIsNone(body)
        self.assertIn('Already a single necessary state write',failure)
        self.assertEqual(candidate['c_stub_report']['status'],'generation_failed')


@unittest.skipUnless(shutil.which('clang-13'),'Clang required')
class GenerationTests(unittest.TestCase):
    def test_macro_return_expression_range_preserves_nested_tokens(self):
        raw=b'return IDENT(({ const char *s=";"; /* ; */ (void *)s; })); next();'
        node={'range':{'begin':{'offset':0},'end':{'expansionLoc':{'offset':7}}}}
        start,end=return_source_range(raw,node)
        self.assertEqual(raw[start:end],raw[:raw.index(b'; next')])
        node['range']['begin']={'expansionLoc':{'offset':0}}
        self.assertIsNone(return_source_range(raw,node))

    def test_invalid_response_is_preserved_in_repair_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);bad='{"body": "{ return 88; }"'
            (root/'response.txt').write_text(bad)
            feedback=validation_rejection_feedback(dict(key='unit.c::dep'),'JSONDecodeError',root)
            self.assertEqual(feedback['raw_response'],bad)
            self.assertEqual(feedback['failure'],'JSONDecodeError')

    def test_relation_records_all_source_written_outputs(self):
        candidate = dict(key='unit.c::dep', name='dep', target_goals=[],
            effect_inventory=dict(direct_memory_writes=[
                dict(formal_references=['name']),dict(formal_references=['value'])]))
        with self.assertRaisesRegex(ValueError,'requires relation.cases'):
            parse_generated_body('{"body":"{ return 0; }"}',candidate,direct_c=True)
        response = dict(body='{ *name = 0; *value = 0; return 0; }',
            relation=dict(cases=[dict(when='1', **{'return':'0'},
                                      writes={'value':'0'},source_evidence=['source'])]))
        with self.assertRaisesRegex(ValueError,'source-written output: name'):
            parse_generated_body(json.dumps(response),candidate,direct_c=True)

    def test_caller_output_mapping_covers_member_and_pointer_locations(self):
        candidate = dict(key='unit.c::dep', target_goals=[dict(line=12,
            output_requirements=[
                dict(candidate='unit.c::dep', kind='parameter_write', expression='state.ready',
                     required_operator='!=', value='0'),
                dict(candidate='unit.c::dep', kind='parameter_write', expression='*output',
                     required_operator='==', value='input')])],
            caller_context=dict(call_sites=[dict(callee='unit.c::dep', arguments=[
                dict(formal='state_arg', actual='&(state)'),
                dict(formal='output_arg', actual='output')])]), effect_inventory={})
        contract = caller_output_obligations(candidate)
        self.assertEqual([row['channel'] for row in contract['required_outputs']],
                         ['state_arg', 'output_arg'])
        self.assertEqual(contract['unresolved'], [])

    def test_ambiguous_output_binding_is_reported(self):
        candidate = dict(key='unit.c::dep', target_goals=[dict(line=12,
            output_requirements=[dict(candidate='unit.c::dep', kind='parameter_write',
                                      expression='x', required_operator='!=', value='0')])],
            caller_context=dict(call_sites=[dict(callee='unit.c::dep', arguments=[
                dict(formal='first', actual='&x'), dict(formal='second', actual='&x')])]),
            effect_inventory={})
        contract = caller_output_obligations(candidate)
        self.assertEqual(contract['required_outputs'], [])
        self.assertEqual(len(contract['unresolved']), 1)

    def test_macro_return_does_not_abort_other_path_instrumentation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            body='{ EXIT_ZERO(n); return 3; }'
            code=('void klee_print_expr(const char *, long long);\n'
                  '#define EXIT_ZERO(n) do { if (!(n)) return -1; } while (0)\n'
                  'int dep(int n) '+body+'\n')
            candidate=dict(id=0,key='unit.c::dep',file='unit.c',name='dep',
                original_body=body,body_begin=code.index(body),
                body_end=code.index(body)+len(body))
            def parse_tree(raw):
                path=root/'unit.c';path.write_bytes(raw)
                result=subprocess.run(['clang-13','-Xclang','-ast-dump=json',
                    '-fsyntax-only',str(path)],capture_output=True,text=True,check=True)
                return json.loads(result.stdout)
            instrumented,hooks=instrument_c_path(code.encode(),[candidate],
                {candidate['key']:body},parse_tree)
            self.assertIn(b'oda_online_generic_context_entry_1000001',instrumented)
            self.assertEqual(len(hooks),2)

    def test_null_pointer_return_is_observed_with_declared_struct_type(self):
        for null in ('((void *)0)', '0'):
            with self.subTest(null=null), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                body = '{ if (n) return NULL; return p; }'
                code = ('void klee_print_expr(const char *, long long);\n'
                        '#define NULL '+null+'\n'
                        'typedef struct Item { int value; } Item;\n'
                        'Item *dep(Item *p, int n) '+body+'\n')
                candidate = dict(id=0, key='unit.c::dep', file='unit.c', name='dep',
                    original_body=body, body_begin=code.index(body),
                    body_end=code.index(body)+len(body))
                def parse_tree(raw):
                    path = root/'unit.c'
                    path.write_bytes(raw)
                    result = subprocess.run(['clang-13', '-Xclang', '-ast-dump=json',
                        '-fsyntax-only', str(path)], capture_output=True, text=True, check=True)
                    return json.loads(result.stdout)
                instrumented, hooks = instrument_c_path(code.encode(), [candidate], {}, parse_tree)
                parse_tree(instrumented)  # Must compile even though NULL has a different type.
                self.assertIn(b'Item * oda_path_result_0 = (NULL)', instrumented)
                self.assertTrue(any(v['name'] == 'oda_path_result.pointee.value'
                    for h in hooks.values() for v in h['parameter_declarations']))

    def test_production_generates_c_with_types_and_counterexample_no_ir_or_preproof(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            code='typedef struct Buffer { char *data; unsigned size; } Buffer;\nint dep(Buffer *b) { return b->size; }\nint main(void) { Buffer b={0,0}; return dep(&b); }'
            (root/'unit.c').write_text(code)
            _,cs=discover(root,['unit.c'],'unit.c::main',{'unit.c':{3}},typed=True,compiled_c=True,direct_link=True)
            c=cs[0]
            def request(model,prompt,timeout):
                self.assertIn('struct Buffer',prompt)
                self.assertIn('char *data',prompt)
                self.assertIn('Post-KTest',prompt)
                self.assertIn('88',prompt)
                self.assertIn('DIRECT C OUTPUT CONTRACT',prompt)
                self.assertIn('ENVIRONMENT-SAFE INLINE C',prompt)
                self.assertIn('klee_assume and klee_make_symbolic intrinsics remain permitted',prompt)
                self.assertIn('failed external call, inspect the guard as well as the body',prompt)
                self.assertIn('another unprovided helper is not a repair',prompt)
                self.assertGreater(timeout,0)
                return json.dumps(dict(body='{ unsigned result=b->size; return result; }',
                    relation=dict(cases=[dict(when='b != 0', **{'return':'b->size'},
                                              writes={},source_evidence=['return b->size'])])))
            with patch('examples.online_summary.direct_link.request_model',side_effect=request), \
                 patch('examples.online_summary.direct_link.synthesize_structured_relation') as ir, \
                 patch('examples.online_summary.direct_link.prepare_input_relations') as relations:
                body,_,error=generate(c,'harness',dict(kind='validation_rejection',failure='Post-KTest mismatch',
                    rejected_body='{ return 88; }'),root/'generation',Mock(),verification=dict(source=root,
                    clang='clang-13',cflags=[],source_cflags={},budget=20,validation_mode='ktest_paths'))
                ir.assert_not_called();relations.assert_not_called()
            self.assertIsNotNone(body,error)
            self.assertEqual(c['c_stub_report']['status'],'provisional')
            self.assertFalse(c['c_stub_report']['all_inputs_verified'])
            self.assertFalse(c['c_stub_report']['relation_verified'])
            self.assertTrue((root/'generation/compiler-context.c').exists())
            self.assertTrue((root/'generation/relation.json').exists())

    def test_pointer_output_goal_is_bound_without_abi_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'target.c').write_text('''#include <stddef.h>
int dependency(const char **, const char *);
int process(const char *line)
{
    const char *value_start = NULL;
    int error;
    if ((error = dependency(&value_start, line)) < 0) goto out;
    if (value_start != NULL) {
        if (value_start[0] == 'x') return 77;
    }
out:
    return 0;
}
''')
            (root/'dependency.c').write_text('''int dependency(const char **value, const char *line)
{
    *value = 0;
    if (!line[0]) return -1;
    *value = line + 1;
    return 0;
}
''')
            _, candidates = discover(root,['target.c','dependency.c'],'target.c::process',
                {'target.c':{9}},typed=True,compiled_c=True,direct_link=True)
            candidate = next(c for c in candidates if c['name']=='dependency')
            obligations = caller_output_obligations(candidate)['required_outputs']
            self.assertEqual({row['channel'] for row in obligations},{'return','value'})
            response = dict(body='''{
    *value = 0;
    if (!line[0]) return -1;
    *value = line + 1;
    return 0;
}''',relation=dict(cases=[dict(when='line[0] == 0',
                **{'return':'-1'},writes={'value':'0'},source_evidence=['!line[0]']),
                dict(when='line[0] != 0',**{'return':'0'},
                     writes={'value':'line + 1'},source_evidence=['line[0]'])]))
            body,_,error = None,None,None
            from examples.online_summary.direction_models import direction_obligations
            directions = direction_obligations(candidate)
            for index, case in enumerate(response['relation']['cases']):
                case['id'] = 'case_' + str(index + 1)
                case['body'] = ('{ *value = 0; return -1; }' if index == 0 else
                                '{ *value = line + 1; return 0; }')
                # This interface test exercises output binding; it does not
                # claim the two cases cover every downstream byte predicate.
                case['direction_ids'] = [next(g['id'] for g in directions
                    if g['condition'].endswith('< 0') and g['outcome']==('true' if index==0 else 'false'))]
            def request(model,prompt,timeout):
                self.assertIn('CALLER-OBSERVED OUTPUT OBLIGATIONS',prompt)
                self.assertIn('predicate_outcome_cases',prompt)
                self.assertIn('path_predicate_cases',prompt)
                self.assertIn('"channel": "value"',prompt)
                return json.dumps(response)
            with patch('examples.online_summary.direct_link.request_model',side_effect=request):
                body,_,error = generate(candidate,'harness',None,root/'generation',Mock(),
                    verification=dict(source=root,clang='clang-13',cflags=[],source_cflags={},
                                      budget=20,validation_mode='ktest_paths'))
            self.assertIsNone(error)
            self.assertIsNotNone(body)
            self.assertEqual(candidate['proposed_relation'],response['relation'])
            response['relation']['cases'][0]['writes'] = {}
            response['relation']['cases'][1]['writes'] = {}
            with self.assertRaisesRegex(ValueError,'caller-required output: value'):
                parse_generated_body(json.dumps(response),candidate,direct_c=True)


@unittest.skipUnless(Path(KLEE).exists() and shutil.which('clang-13'),'KLEE/Clang required')
class ComplexCIntegrationTests(unittest.TestCase):
    def test_fallback_only_replay_is_not_credited_as_a_checked_summary(self):
        def proposal(c):
            c['target_goals'] = []
            return parse_generated_body(json.dumps(dict(body='{ return 4; }',relation=dict(cases=[
                dict(when='n == 3', **{'return':'4'}, writes={}, source_evidence=['n+1'])]))),c,True)
        with tempfile.TemporaryDirectory() as tmp:
            report, life = self.case(Path(tmp),'int dep(int n) ','{ return n+1; }',
                'int main(void) { int n; klee_make_symbolic(&n,sizeof(n),"input"); klee_assume(n==4); return dep(n)==5; }',
                proposal)
            self.assertEqual(report['status'],'path_checked',report)
            self.assertEqual(report['checked_summary_keys'],[])
            self.assertFalse(life['unit.c::dep']['effective_summary_used'])
            self.assertEqual(life['unit.c::dep']['status'],'original_fallback_executed')
            counts = report['tests'][0]['summary_execution_counts']['unit.c::dep']
            self.assertEqual(counts['modeled'],0)
            self.assertGreater(counts['fallback'],0)

    def test_return_null_macro_has_a_complete_exit_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            report,_=self.case(Path(tmp),'#include <stddef.h>\nvoid *dep(int n) ',
                '{ (void)n; return (void *)0; }',
                'int main(void) { int n; klee_make_symbolic(&n,sizeof(n),"input"); return dep(n)!=0; }',
                '{ (void)n; return NULL; }')
            self.assertEqual(report['status'],'path_checked',report)

    def case(self, root, declaration, original, harness, stub):
        code='#include <klee/klee.h>\n#include <stdarg.h>\n'+declaration+original+'\n'+harness
        (root/'unit.c').write_text(code)
        _,candidates=discover(root,['unit.c'],'unit.c::main',{'unit.c':{code[:code.index(harness)].count(chr(10))+1}},
            typed=True,compiled_c=True,direct_link=True,cflags=['-I'+str(RUNTIME/'include')])
        c=next(c for c in candidates if c['name']=='dep')
        c['c_stub_report']=dict(status='provisional',lifecycle=dict(generated=True,verified=False))
        self.assertIsNone(interface_error(c))
        bodies={c['key']:stub(c) if callable(stub) else stub}
        module=build_policy(root,root,['unit.c'],[c],bodies,1,'clang-13',RUNTIME,[],{})
        env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
        process=subprocess.run([KLEE,'--output-dir='+str(root/'main-klee'),'--max-time=5s',str(module)],
            capture_output=True,text=True,env=env,timeout=15)
        (root/'main-klee.log').write_text(process.stdout+process.stderr)
        self.assertEqual(process.returncode,0,process.stderr)
        self.assertFalse(list((root/'main-klee').glob('*.err')),process.stderr)
        tests=sorted((root/'main-klee').glob('*.ktest'))
        self.assertTrue(tests)
        report=validate(root,root,[c],['unit.c'],bodies,tests,root/'check','clang-13',KLEE,RUNTIME,
            [],{},env,budget=30,target=dict(name='main',file='unit.c',
                first_line=code[:code.index(harness)].count(chr(10))+1,last_line=len(code.splitlines())))
        c['ktest_validation']=report
        artifact_root=os.environ.get('ODA_DIRECT_C_TEST_EVIDENCE')
        if artifact_root:
            destination=Path(artifact_root)/(self._testMethodName+'-'+str(len(list(Path(artifact_root).glob(self._testMethodName+'-*')))))
            destination.parent.mkdir(parents=True,exist_ok=True)
            shutil.copytree(root,destination)
            (destination/'evidence-origin.json').write_text(json.dumps(dict(original_temporary_root=str(root),
                lifecycle=summary_lifecycle([c],process.stderr,bodies)),indent=2))
        return report,summary_lifecycle([c],process.stderr,bodies)

    def test_struct_fields_and_pointee_mutation_pass_or_reject(self):
        for bad in (False,True):
            with self.subTest(bad=bad),tempfile.TemporaryDirectory() as tmp:
                report,life=self.case(Path(tmp),
                    'typedef struct Buffer { char *data; unsigned size; } Buffer;\nint dep(Buffer *b) ',
                    '{ b->data[0]=7; b->size=1; return 3; }',
                    'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); char data[2]={0,0}; Buffer b={data,0}; int r=dep(&b); if(r==3 && b.data[0]==7 && b.size==1) return 0; return 1; }',
                    '{ b->data[0]='+('88' if bad else '7')+'; b->size=1; return 1+2; }')
                self.assertEqual(report['status'],'rejected' if bad else 'path_checked',report)
                self.assertEqual(life['unit.c::dep']['effective_summary_used'],not bad)

    def test_void_pointer_compiles_executes_and_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            report,_=self.case(Path(tmp),'int dep(void *p) ','{ *(int *)p=3; return 3; }',
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); int out=0; return dep(&out)==out; }',
                '{ int *out=p; *out=1+2; return *out; }')
            self.assertEqual(report['status'],'path_checked',report)

    def test_aggregate_value_parameter_and_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            report,_=self.case(Path(tmp),
                'typedef struct Pair { int x; int y; } Pair;\nPair dep(Pair p) ',
                '{ p.x+=1; return p; }',
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); Pair p={3,4}; Pair r=dep(p); return r.x==4 && r.y==4; }',
                '{ Pair result={p.x+1,p.y}; return result; }')
            self.assertEqual(report['status'],'path_checked',report)

    def test_relational_output_witness_is_not_an_original_program_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            report,life=self.case(Path(tmp),'unsigned dep(unsigned n) ','{ return n+1; }',
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); klee_assume(n==3); return dep(n)==4; }',
                '{ unsigned r; klee_make_symbolic(&r,sizeof(r),"oda_summary_result"); klee_assume(r==n+1); return r; }')
            self.assertEqual(report['status'],'path_checked',report)
            self.assertEqual(report['tests'][0]['summary_local_objects'],['oda_summary_result'])
            self.assertTrue(life['unit.c::dep']['effective_summary_used'])

    def test_macro_return_checks_only_paths_with_observed_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            report,_=self.case(Path(tmp),
                '#define EXIT_ZERO(n) do { if (!(n)) return -1; } while (0)\nint dep(unsigned n) ',
                '{ EXIT_ZERO(n); return 3; }',
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); return dep(n); }',
                '{ EXIT_ZERO(n); return 1+2; }')
            statuses={row['status'] for row in report['tests']}
            self.assertIn('path_checked',statuses,report)
            self.assertIn('unverified',statuses,report)

    def test_variadic_c_runs_and_replays_without_forwarding_or_false_full_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            report,life=self.case(Path(tmp),'int dep(int count, ...) ',
                '{ va_list ap; va_start(ap,count); int r=va_arg(ap,int); va_end(ap); return r; }',
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); return dep(1,3)==3; }',
                '{ va_list ap; va_start(ap,count); int r=va_arg(ap,int)+0; va_end(ap); return r; }')
            self.assertEqual(report['status'],'unverified',report)
            self.assertTrue(report['tests'][0].get('observed_values_agree'),report)
            self.assertFalse(life['unit.c::dep']['effective_summary_used'])

    def test_va_list_without_format_arguments_ignores_storage_addresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A local printf-compatible callee keeps this test independent of libc.
            report, _ = self.case(Path(tmp),
                'int vsnprintf(char *out, unsigned long n, const char *fmt, va_list ap) '
                '{ out[0]=fmt[0]; out[1]=0; return 1; }\n'
                'int dep(char *out, const char *fmt, va_list ap) ',
                '{ va_list copy; va_copy(copy,ap); int r=vsnprintf(out,2,fmt,copy); va_end(copy); return r; }',
                'int invoke(const char *fmt, ...) { char out[2]={0}; va_list ap; va_start(ap,fmt); '
                'int r=dep(out,fmt,ap); va_end(ap); return r; }\n'
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); return invoke("x"); }',
                '{ out[0]=fmt[0]; out[1]=0; return 1; }')
            self.assertEqual(report['status'],'path_checked',report)

    def test_va_list_with_consumed_arguments_remains_explicitly_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            report, _ = self.case(Path(tmp),
                'int vsnprintf(char *out, unsigned long n, const char *fmt, va_list ap) '
                '{ out[0]=48+va_arg(ap,int); out[1]=0; return 1; }\n'
                'int dep(char *out, const char *fmt, va_list ap) ',
                '{ va_list copy; va_copy(copy,ap); int r=vsnprintf(out,2,fmt,copy); va_end(copy); return r; }',
                'int invoke(const char *fmt, ...) { char out[2]={0}; va_list ap; va_start(ap,fmt); '
                'int r=dep(out,fmt,ap); va_end(ap); return r; }\n'
                'int main(void) { unsigned n; klee_make_symbolic(&n,4,"input"); return invoke("%d",3); }',
                '{ va_list copy; va_copy(copy,ap); int r=vsnprintf(out,2,fmt,copy); va_end(copy); return r+0; }')
            self.assertEqual(report['status'],'unverified',report)


if __name__=='__main__':unittest.main()
