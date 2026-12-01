"""All-dependency scheduling and composed offline checks; no live model calls."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from examples.online_summary.direct_link import build_policy, interface_error, run_direct
from examples.online_summary.dynamic import discover
from examples.online_summary.entry_contract import collect
from examples.online_summary.ktest_validation import validate
from examples.online_summary.relation_spec import Compiler
from tests.test_ktest_validation import write_test

KLEE='/home/codexklee/klee-checkpoint-build-make/bin/klee'
RUNTIME=Path('/snap/klee/current/usr/local')


@unittest.skipUnless(shutil.which('clang-13'),'Clang required')
class DiscoveryTests(unittest.TestCase):
    def test_transitive_leaf_unused_struct_variadic_and_recursive_are_in_inventory(self):
        source='''struct Item { int value; };
int leaf(int n) { return n + 1; }
int middle(int n) { return leaf(n) + 1; }
int ignored(int n) { return n * 3; }
int aggregate(struct Item *p) { return p->value; }
int variadic(int n, ...) { return n; }
int recursive(int n) { return n ? recursive(n-1) : 0; }
extern int external(int);
int target(int n) { struct Item p={n}; ignored(n); variadic(n); return middle(n)+aggregate(&p)+recursive(n)+external(n); }
'''
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);(root/'unit.c').write_text(source)
            functions,candidates=discover(root,['unit.c'],'unit.c::target',{'unit.c':{9}},
                typed=True,compiled_c=True,direct_link=True,outermost_only=False)
            self.assertEqual({c['name'] for c in candidates},
                {'leaf','middle','ignored','aggregate','variadic','recursive'})
            by_name={c['name']:c for c in candidates}
            self.assertIsNone(interface_error(by_name['leaf']))
            self.assertIsNone(interface_error(by_name['aggregate']))
            self.assertIsNone(interface_error(by_name['variadic']))
            self.assertIn('Unsupported type',interface_error(by_name['aggregate'],structured=True))
            self.assertIn('external',next(f for f in functions if f['name']=='target')['external_calls'])
            _,direct=discover(root,['unit.c'],'unit.c::target',{'unit.c':{9}},
                typed=True,compiled_c=True,direct_link=True,outermost_only=True)
            self.assertNotIn('leaf',{c['name'] for c in direct})


class SchedulingTests(unittest.TestCase):
    def test_failed_candidate_does_not_block_successful_candidates_or_later_attempts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);(root/'harness.c').write_text('int main(void);');(root/'klee').mkdir()
            candidates=[dict(id=i,key='unit.c::'+name,name=name,signature='int (int)',
                parameter_declarations=[dict(name='n',c_type='int')],original_body='{return n+0;}')
                for i,name in enumerate(('first','bad','last','unsupported'))]
            candidates[-1]['parameter_declarations'][0]['c_type']='struct Item *'
            attempted=[];caps=[];built=[]
            def generate(c,*args,**kwargs):
                attempted.append(c['name']);caps.append(kwargs['verification']['budget'])
                return (None,1,'controlled generation failure') if c['name']=='bad' else ('{return n;}',1,None)
            def build(*args,**kwargs):built.append(set(args[4]))
            def execute(output,build_dir,group,*args,**kwargs):
                (root/'klee'/group).mkdir();(root/'klee'/(group+'.stderr')).write_text('')
                return dict(seconds=1,errors=[],exit_code=0,tests=0,budget_exhausted=False)
            def check(*args,**kwargs):
                self.assertEqual({c['name'] for c in args[2]},{'first','last','unsupported'})
                return dict(status='unverified',seconds=0,tests=[],accepted_tests=[],checked_fast_keys=[])
            feedback=dict(errors=[],measured_call_edges=[],entry_expressions=[],
                          solver_measurement={'klee_stats':None},klee_budget_exhausted=False)
            module='examples.online_summary.direct_link.'
            with ExitStack() as stack:
                for name,fn in dict(collect_entry_contracts=lambda *a,**k:dict(status='captured',seconds=0,entries={}),
                    generate=generate,build_policy=build,execute_klee=execute,validate_ktests=check,
                    collect_feedback=lambda *a,**k:feedback,implicated=lambda *a,**k:False,
                    load_llm_config_from_env=lambda:SimpleNamespace(retries=0,timeout_s=120)).items():
                    stack.enter_context(patch(module+name,side_effect=fn))
                stack.enter_context(patch(module+'OpenAICompatLLM'))
                runner=stack.enter_context(patch(module+'Runner'));runner.return_value.tests.return_value=[]
                stack.enter_context(patch('examples.online_summary.run_dynamic.compare_coverage',return_value={}))
                report=run_direct(root,root,root,candidates,[],'harness.c','target',{'key':'target'},[],
                    'commit',100,1,'klee','clang',root,[],{}, {},[],coverage_feedback=False,
                    dependency_scope='all_reachable_repository_dependencies')
            self.assertEqual(attempted,['first','bad','last','unsupported'])
            self.assertEqual(built,[{'unit.c::first','unit.c::last','unit.c::unsupported'}])
            self.assertLessEqual(caps[0],100/6)
            progress={row['key']:row for row in report['candidate_progress']}
            self.assertEqual(progress['unit.c::bad']['status'],'generation_failed')
            self.assertEqual(progress['unit.c::unsupported']['status'],'generated')
            self.assertEqual(progress['unit.c::unsupported']['generation_attempts'],1)


@unittest.skipUnless(Path(KLEE).exists() and shutil.which('clang-13'),'KLEE/Clang required')
class ComposedIntegrationTests(unittest.TestCase):
    def fixture(self,root):
        source='''#include <klee/klee.h>
int leaf(int n) { return n+1; }
int parent(int n) { return leaf(n)+1; }
int main(void) { int n; klee_make_symbolic(&n,sizeof(n),"input"); return parent(n)==5 ? 0 : 1; }
'''
        (root/'unit.c').write_text(source)
        _,candidates=discover(root,['unit.c'],'unit.c::main',{'unit.c':{4}},
            typed=True,compiled_c=True,direct_link=True,outermost_only=False,
            cflags=['-I'+str(RUNTIME/'include')])
        write_test(root/'input.ktest',3)
        return candidates

    def test_multi_probe_reaches_child_and_keeps_capture_after_exit_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);candidates=self.fixture(root)
            real_run=subprocess.run
            def timeout_after_export(command,*args,**kwargs):
                result=real_run(command,*args,**kwargs)
                if str(command[0])==KLEE:
                    raise subprocess.TimeoutExpired(command,kwargs['timeout'])
                return result
            env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
            with patch('examples.online_summary.entry_contract.subprocess.run',side_effect=timeout_after_export):
                report=collect(root,root,candidates,['unit.c'],root/'probe',KLEE,'clang-13',RUNTIME,
                    [],{},env,budget=5,stop_at_entry=False)
            self.assertEqual(report['status'],'partial_capture',report)
            self.assertEqual(set(report['entries']),{'unit.c::parent','unit.c::leaf'})
            self.assertTrue(all(c.get('entry_contract') for c in candidates))
            self.assertFalse(report['all_calls_covered'])

    def test_parent_may_remove_child_call_and_wrong_composed_result_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);candidates=self.fixture(root)
            bodies={c['key']:Compiler(c,dict(version=1,result=['+','n',1 if c['name']=='leaf' else 2])).compile(trace=True)
                    for c in candidates}
            env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
            common=(root,root,candidates,['unit.c'])
            report=validate(*common,bodies,[root/'input.ktest'],root/'good','clang-13',KLEE,RUNTIME,[],{},env,budget=30)
            self.assertEqual(report['status'],'path_checked',report)
            self.assertEqual(report['checked_fast_keys'],['unit.c::parent'])
            parent=next(c for c in candidates if c['name']=='parent')
            bodies[parent['key']]=Compiler(parent,dict(version=1,result=['+','n',9])).compile(trace=True)
            report=validate(*common,bodies,[root/'input.ktest'],root/'bad','clang-13',KLEE,RUNTIME,[],{},env,budget=30)
            self.assertEqual(report['status'],'rejected',report)

    def test_compile_failure_isolated_and_other_body_is_linked(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);candidates=self.fixture(root)
            bodies={'unit.c::leaf':'{ return unknown_variable; }','unit.c::parent':'{ return n+2; }'}
            module=build_policy(root,root,['unit.c'],candidates,bodies,1,'clang-13',RUNTIME,[],{},isolate_failures=True)
            self.assertTrue(module.exists())
            self.assertEqual(set(bodies),{'unit.c::parent'})
            report=json.loads((root/'direct-round-1/candidate-compilation.json').read_text())
            self.assertEqual({r['key']:r['status'] for r in report},
                {'unit.c::leaf':'compile_failed','unit.c::parent':'compiled'})


if __name__=='__main__':unittest.main()
