"""Actual KLEE checks of runtime premises, independent of model trust."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from examples.online_summary.relation_spec import Compiler
from examples.online_summary.direct_link import summary_lifecycle
from tests.test_structured_relations import candidate, KLEE, RUNTIME


@unittest.skipUnless(shutil.which('clang-13') and Path(KLEE).is_file(), 'patched KLEE required')
class RuntimeMemoryDomainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_c(self, source, *, error=False):
        c = self.root/'test.c'; c.write_text(source)
        compiled = subprocess.run(['clang-13', '-O0', '-g', '-DODA_POLICY',
            '-I'+str(RUNTIME/'include'), '-emit-llvm', '-c', str(c), '-o', str(self.root/'test.bc')],
            capture_output=True, text=True)
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        result = subprocess.run([KLEE, '--max-time=15s', '--max-memory=512',
            '--output-dir='+str(self.root/'klee'), str(self.root/'test.bc')],
            capture_output=True, text=True, timeout=25,
            env=dict(os.environ, KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime')))
        errors = list((self.root/'klee').glob('*.err'))
        if error:
            self.assertTrue(errors, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(errors, result.stderr)
            self.assertNotIn('HaltTimer', result.stderr)
        return result.stderr

    def test_short_objects_fallback_and_large_object_fast(self):
        c = candidate('int f(char *p) { return p[0]; }', 'f', 'int', [('p','char *')])
        spec = dict(version=1, memory={'p':dict(max=256,extent=256)},
            guard=['and', *[['==',['load','p',i],0] for i in range(8)]], result=0)
        body = Compiler(c,spec).compile(trace=True)
        log = self.run_c(HEADER+'int f(char *p) '+body+'''
int main(void) {
  char one[1]={0}, two[2]={0}, large[256]={0};
  klee_assert(f(one)==0); klee_assert(f(two)==0); klee_assert(f(large)==0);
  klee_assert(f(large+255)==0); return 0;
}
''')
        self.assertEqual(log.count('ODA_RELATION_FAST '), 1, log)
        self.assertEqual(log.count('ODA_RELATION_DOMAIN '), 1, log)

    def test_readonly_write_guard_falls_back(self):
        c = candidate('int f(char *p) { return p[0]; }', 'f','int',[('p','char *')])
        spec = dict(version=1,memory={'p':dict(max=1,extent=1)},
                    writes=[dict(pointer='p',index=0,value=0)],result=0)
        log = self.run_c(HEADER+'static const char ro[1]={7};\nint f(char *p) '+Compiler(c,spec).compile(trace=True)+
                        'int main(void) { klee_assert(f((char*)ro)==7); return 0; }')
        self.assertNotIn('ODA_RELATION_FAST ',log)

    def test_actual_object_identity_excludes_aliased_slices(self):
        c = candidate('int f(char *p, char *q) { return p[0]+q[0]; }','f','int',[('p','char *'),('q','char *')])
        spec = dict(version=1,memory={n:dict(max=1,extent=1) for n in ('p','q')},
                    result=['+',['load','p',0],['load','q',0]])
        log = self.run_c(HEADER+'int f(char *p,char *q) '+Compiler(c,spec).compile(trace=True)+'''
int main(void) {
 char a[2]={1,2}, b[1]={3};
 klee_assert(f(a,a+1)==3); klee_assert(f(a,a)==2); klee_assert(f(a,b)==4); return 0;
}
''')
        self.assertEqual(log.count('ODA_RELATION_FAST '),1,log)

    def test_null_and_unaligned_fallback_before_load(self):
        c = candidate('int f(int *p) { return 7; }','f','int',[('p','int *')])
        spec = dict(version=1,memory={'p':dict(max=1,extent=1)},result=['load','p',0])
        log = self.run_c(HEADER+'int f(int *p) '+Compiler(c,spec).compile(trace=True)+'''
int main(void) { int a[2]={0}; klee_assert(f(0)==7);
 klee_assert(f((int*)((char*)a+1))==7); return 0; }
''')
        self.assertNotIn('ODA_RELATION_FAST ', log)

    def test_query_never_dereferences_invalid_or_freed_pointer(self):
        log = self.run_c(HEADER+'''
extern uintptr_t klee_oda_memory_domain(const void*,size_t,int);
int main(void) {
 char *p=malloc(2); uintptr_t id=klee_oda_memory_domain(p,2,1); klee_assert(id!=0);
 klee_assert(klee_oda_memory_domain(p+1,2,0)==0);
 klee_assert(klee_oda_memory_domain((void*)1,8,0)==0);
 free(p); klee_assert(klee_oda_memory_domain(p,1,0)==0); return 0;
}
''')
        self.assertIn('completed paths = 1',log)

    def test_symbolic_size_keeps_both_outcomes(self):
        log = self.run_c(HEADER+'''
extern uintptr_t klee_oda_memory_domain(const void*,size_t,int);
int main(void) {
 char p[2]; unsigned n; klee_make_symbolic(&n,sizeof(n),"n"); klee_assume(n<=4);
 if(klee_oda_memory_domain(p,n,0)) { klee_assert(n<=2); klee_print_expr("VALID",n); }
 else { klee_assert(n>2); klee_print_expr("FALLBACK",n); } return 0;
}
''')
        self.assertIn('VALID:',log); self.assertIn('FALLBACK:',log)
        self.assertIn('completed paths = 2',log)

    def test_symbolic_offset_and_pointer_do_not_discard_inputs(self):
        log = self.run_c(HEADER+'''
extern uintptr_t klee_oda_memory_domain(const void*,size_t,int);
int main(void) {
 char a[4]={0}, b[2]={0}; unsigned x; klee_make_symbolic(&x,sizeof(x),"x"); klee_assume(x<4);
 char *p=x==0 ? b : a+x;
 uintptr_t id=klee_oda_memory_domain(p,2,0);
 if(id) klee_assert(x<3);
 klee_print_expr("SURVIVED",x); return 0;
}
''')
        self.assertIn('SURVIVED',log)

    def test_native_without_runtime_does_not_claim_fast_path(self):
        c = candidate('int f(char *p) {return p[0];}','f','int',[('p','char *')])
        body = Compiler(c,dict(version=1,memory={'p':dict(max=256,extent=256)},result=99)).compile()
        source = self.root/'native.c'
        source.write_text('#include <stdint.h>\n#include <stddef.h>\nint f(char *p) '+body+
                          'int main(void) {char p[1]={7}; return f(p)!=7;}')
        subprocess.run(['clang-13',str(source),'-o',str(self.root/'native')],check=True,capture_output=True)
        self.assertEqual(subprocess.run([str(self.root/'native')]).returncode,0)


HEADER = '#include <stdint.h>\n#include <stddef.h>\n#include <stdlib.h>\n#include <klee/klee.h>\n'


class RuntimeDomainReportingTests(unittest.TestCase):
    def test_loaded_without_domain_evidence_is_not_effective(self):
        c=dict(key='x::f',name='f',structured_relation_report=dict(status='verified',runtime_domain={'required':True}))
        log='ODA checkpoint loaded f from summary.bc\nODA_RELATION_FAST x::f: 1\n'
        self.assertFalse(summary_lifecycle([c],log,{'x::f':'body'})['x::f']['effective_summary_used'])
        self.assertTrue(summary_lifecycle([c],log+'ODA_RELATION_DOMAIN x::f: 1\n',{'x::f':'body'})['x::f']['effective_summary_used'])


if __name__ == '__main__':
    unittest.main()
