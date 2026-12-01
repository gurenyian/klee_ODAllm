import os
from pathlib import Path
import struct
import tempfile
import unittest
import json
from unittest.mock import Mock

from examples.online_summary.ktest_validation import validate, compare_traces

KLEE=os.environ.get('ODA_CHECKPOINT_KLEE_BIN')
RUNTIME=os.environ.get('ODA_KLEE_ROOT')


def write_test(path, value):
    number=lambda n: struct.pack('>I',n)
    blob=lambda data: number(len(data))+data
    path.write_bytes(b'KTEST'+number(3)+number(0)+number(0)+number(0)+number(1)+
                     blob(b'input')+blob(struct.pack('<I',value)))


class TraceTests(unittest.TestCase):
    def test_opaque_byte_difference_is_not_a_proven_semantic_rejection(self):
        import copy
        entry=dict(candidate='f',phase='entry',values=[])
        exit=dict(candidate='f',phase='exit',values=[
            dict(name='p',object=0,offset=0,remaining=8,opaque_pointee=True,bytes=[0]*8),
            dict(name='rc',value=3)])
        other=copy.deepcopy(exit);other['values'][0]['bytes'][0]=88
        result=compare_traces([entry,exit],[entry,other])
        self.assertEqual(result['status'],'unverified')
        self.assertEqual(result['failure_kind'],'opaque_memory_difference')
        other['values'][1]['value']=88
        self.assertEqual(compare_traces([entry,exit],[entry,other])['status'],'rejected')
        self.assertEqual(compare_traces([entry,exit],[entry,exit])['status'],'path_checked')

    def test_provisional_generation_does_not_call_symbolic_verifier(self):
        from examples.online_summary.structured_relations import synthesize
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            source='int dep(int n) { return n + 1; }'
            (root/'unit.c').write_text(source)
            candidate=dict(id=0,key='unit.c::dep',file='unit.c',name='dep',
                signature='int (int)',original_body='{ return n + 1; }',source=source,
                parameter_declarations=[dict(name='n',c_type='int')],
                compiler_active_source=source,relation_plan={'partitions':[]})
            spec=dict(version=1,scalars={'n':{'min':0,'max':10}},memory={},
                guard=True,lets=[],writes=[],result=['+','n',1])
            def request(model,prompt,timeout):
                if 'kind="relation_plan"' in prompt:
                    return json.dumps(dict(kind='relation_plan',observations=[],partitions=[]))
                return json.dumps(spec)
            verifier=Mock(side_effect=AssertionError('Broad proof must not run'))
            body,seconds,error=synthesize(candidate,'main','',root,root,['unit.c'],root/'generation',
                None,'clang','klee',root,requester=request,verifier=verifier,validation_mode='ktest_paths')
            self.assertIsNotNone(body,error)
            verifier.assert_not_called()
            self.assertEqual(candidate['structured_relation_report']['status'],'provisional')
            self.assertFalse(candidate['structured_relation_report']['lifecycle']['verified'])

    def test_missing_and_unpaired_calls_never_pass(self):
        self.assertEqual(compare_traces([],[])['status'],'unverified')
        entry=[dict(candidate='f',phase='entry',values=[])]
        self.assertEqual(compare_traces(entry,entry)['status'],'unverified')
        self.assertEqual(compare_traces(entry,[])['status'],'unverified')


@unittest.skipUnless(KLEE and RUNTIME,'patched KLEE required')
class ConcreteKTestTests(unittest.TestCase):
    def test_pointer_output_compares_object_and_offset_not_process_address(self):
        for delta,expected in ((1,'path_checked'),(0,'rejected')):
            with self.subTest(delta=delta),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary);source=root/'src';source.mkdir();build=root/'build';build.mkdir()
                body='{ *end=text+1; return text[0]; }'
                code=('#include <klee/klee.h>\nint dep(char *text, char **end) '+body+'\n'
                    'int main(void) { unsigned n; char text[2]; char *end=0; '
                    'klee_make_symbolic(&n,4,"input");text[0]=(char)n;text[1]=0;'
                    'return dep(text,&end); }')
                (source/'unit.c').write_text(code)
                c=dict(id=7,key='unit.c::dep',name='dep',file='unit.c',signature='int (char *, char **)',
                    original_body=body,body_begin=code.index(body),body_end=code.index(body)+len(body),
                    parameter_declarations=[dict(name='text',c_type='char *'),dict(name='end',c_type='char **')])
                test=root/'input.ktest';write_test(test,65)
                report=validate(source,build,[c],['unit.c'],{c['key']:'{ *end=text+'+str(delta)+'; return text[0]; }'},
                    [test],root/'check','clang-13',KLEE,Path(RUNTIME),[],{},dict(os.environ),budget=20)
                self.assertEqual(report['status'],expected,str(report))

    def test_short_actual_object_falls_back_without_summary_memory_read(self):
        from examples.online_summary.relation_spec import Compiler
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/'src';source.mkdir();build=root/'build';build.mkdir()
            body='{ return text[0]; }'
            code=('#include <klee/klee.h>\nint dep(char *text) '+body+'\n'
                'int main(void) { unsigned n; char text[2]; klee_make_symbolic(&n,4,"input");'
                'text[0]=(char)n;text[1]=0;return dep(text); }')
            (source/'unit.c').write_text(code)
            c=dict(id=8,key='unit.c::dep',name='dep',file='unit.c',signature='int (char *)',
                original_body=body,body_begin=code.index(body),body_end=code.index(body)+len(body),
                parameter_declarations=[dict(name='text',c_type='char *')])
            spec=dict(version=1,scalars={},memory={'text':{'extent':256,'max':256}},
                      guard=True,lets=[],writes=[],result=['load','text',200])
            summary=Compiler(c,spec).compile(trace=True)
            test=root/'input.ktest';write_test(test,65)
            report=validate(source,build,[c],['unit.c'],{c['key']:summary},[test],root/'check',
                'clang-13',KLEE,Path(RUNTIME),[],{},dict(os.environ),budget=20)
            self.assertEqual(report['status'],'path_checked',str(report))
            self.assertFalse(report['checked_fast_keys'])

    def run_case(self, root, body, values, code=None):
        original='{ *out = n + 1; return n * 2; }'
        code=code or ('#include <klee/klee.h>\n'
            'int dep(int *out, unsigned n) '+original+'\n'
            'int main(void) { unsigned n; int out=0; klee_make_symbolic(&n,4,"input"); '
            'return dep(&out,n) == 6 && out == 4; }\n')
        source=root/'source';source.mkdir();build=root/'build';build.mkdir()
        (source/'unit.c').write_text(code)
        c=dict(id=2,key='unit.c::dep',name='dep',file='unit.c',signature='int (int *, unsigned)',
            original_body=original,body_begin=code.index(original),body_end=code.index(original)+len(original),
            parameter_declarations=[dict(name='out',c_type='int *'),dict(name='n',c_type='unsigned')])
        tests=[]
        for i,value in enumerate(values):
            path=root/(str(i)+'.ktest');write_test(path,value);tests.append(path)
        return validate(source,build,[c],['unit.c'],{c['key']:body},tests,root/'check',
            'clang-13',KLEE,Path(RUNTIME),[],{},dict(os.environ),budget=30,
            target=dict(name='main',file='unit.c',first_line=3,last_line=3))

    def test_same_outputs_but_different_target_branch_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            original='{ *out = n + 1; return n * 2; }'
            code=('#include <klee/klee.h>\nint flag=0; int dep(int *out, unsigned n) '+original+'\n'
                'int main(void) { unsigned n; int out=0; klee_make_symbolic(&n,4,"input"); '
                'int r=dep(&out,n); if(flag) return r; else return r; }\n')
            report=self.run_case(root,'{ flag=1; *out=n+1; return n*2; }',[3],code)
            self.assertEqual(report['status'],'rejected',str(report))
            self.assertEqual(report['tests'][0]['failure_kind'],'target_path_mismatch')
            self.assertNotEqual(report['tests'][0]['original_target_branches'],
                                report['tests'][0]['summary_target_branches'])

    def test_supplied_input_only_not_other_domain_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            # Wrong at n=99, but the sole supplied test is n=3. No synthetic
            # domain or counterexample may be invented during this check.
            report=self.run_case(Path(temporary),'{ *out=n+1; return n==99 ? 88 : n*2; }',[3])
            self.assertEqual(report['status'],'path_checked',str(report))
            self.assertEqual(len(report['accepted_tests']),1)
            self.assertFalse(report['all_inputs_verified'])

    def test_actual_return_and_memory_mismatches(self):
        for body in ('{ *out=n+1; return 88; }','{ *out=88; return n*2; }'):
            with self.subTest(body=body),tempfile.TemporaryDirectory() as temporary:
                report=self.run_case(Path(temporary),body,[3])
                self.assertEqual(report['status'],'rejected',str(report))
                self.assertFalse(report['accepted_tests'])
                self.assertIn('mismatch',report['tests'][0])
                self.assertEqual(report['tests'][0]['mismatch']['original_input']['phase'],'entry')


if __name__=='__main__': unittest.main()
