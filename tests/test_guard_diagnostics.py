import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from examples.online_summary.direct_link import build_policy, parse_generated_body, candidate_feedback, implicated
from examples.online_summary.guard_diagnostics import diagnose, repair_context
from examples.online_summary.run import execute_klee

ENGINE = os.environ.get('ODA_GUARD_TEST_KLEE', '')
RUNTIME = Path('/snap/klee/current/usr/local')


class GuardDiagnosticTests(unittest.TestCase):
    def test_fork_lineage_keeps_scenario_and_call_identity(self):
        log = '''ODA_TRACE_STATE 1 scenario fixture:2
ODA_TRACE_STATE 1 enter u.c::dep:1
ODA_TRACE_FORK 1 2
ODA_TRACE_STATE 2 read u.c::dep p->type:3
ODA_TRACE_STATE 2 guard u.c::dep:0
ODA_TRACE_BLOCK_STACK 2
callee at u.c:4
ODA_TRACE_BLOCK_STACK_END
ODA_TRACE_STATE 1 guard u.c::dep:1
ODA_TRACE_STATE 1 exit u.c::dep:1
ODA_TRACE_STATE 1 target_enter target:1
'''
        d = diagnose(log)
        b, = d['blocked_calls']
        self.assertEqual((b['state_id'], b['entry_state_id'], b['invocation']), (2, 1, 1))
        self.assertEqual(b['scenario']['expression'], '2')
        self.assertEqual(b['reads']['p->type'], '3')
        self.assertIn('u.c:4', b['call_stack'])
        self.assertTrue(implicated({'key':'u.c::dep'}, {'guard_diagnostics':d}))
        self.assertIn('Do not simply remove', repair_context({'key':'u.c::dep'}, d)['instruction'])

    def test_symbolic_guard_and_missing_exit_are_not_false_guards(self):
        d = diagnose('ODA_TRACE_STATE 1 enter u.c::dep:1\nODA_TRACE_STATE 1 guard u.c::dep:(Eq 1 x)\n')
        self.assertEqual(d['blocked_calls'], [])


@unittest.skipUnless(ENGINE and shutil.which('clang-13'), 'Set ODA_GUARD_TEST_KLEE to trace engine')
class RealGuardDiagnosticTests(unittest.TestCase):
    def test_real_short_circuit_guard_false_and_reachable_case(self):
        source = '''#include <klee/klee.h>
typedef struct { int type; } Item;
int dep(Item *p) { return p ? p->type : -1; }
int main(void) {
 unsigned char choice; Item item; int result;
 klee_make_symbolic(&choice, 1, "choice"); klee_assume(choice < 3);
 if (choice == 0) { klee_print_expr("ODA_TRACE scenario fixture", 0); result=dep(0); }
 else if (choice == 1) { item.type=1; klee_print_expr("ODA_TRACE scenario fixture", 1); result=dep(&item); }
 else { item.type=3; klee_print_expr("ODA_TRACE scenario fixture", 2); result=dep(&item); }
 klee_print_expr("ODA_TRACE target_enter target", 1);
 klee_print_expr("ODA_TRACE target_exit target", result); return result;
}
'''
        original = '{ return p ? p->type : -1; }'
        begin = source.index(original)
        c = dict(id=0,key='unit.c::dep',name='dep',file='unit.c',body_begin=begin,
            body_end=begin+len(original), original_body=original, source='int dep(Item *p) '+original,
            target_goals=[],effect_inventory={},trace_parameters=[],parameter_declarations=[dict(name='p',c_type='Item *')])
        response = json.dumps(dict(body='{ return p->type; }', relation=dict(cases=[
            dict(when='p != 0 && p->type == 1', **{'return':'p->type'},writes={},source_evidence=['original'])])))
        body=parse_generated_body(response,c,direct_c=True)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);src=root/'src';src.mkdir();build=root/'build';build.mkdir()
            (src/'unit.c').write_text(source)
            build_policy(src,build,['unit.c'],[c],{c['key']:body},1,'clang-13',RUNTIME,[],{})
            env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
            execution=execute_klee(root,build,'run',10,ENGINE,env,bitcode_group='policy',
                                   extra_args=['--oda-trace-events','--max-tests=0'])
            log=(root/'klee/run.stderr').read_text()
            self.assertEqual(execution['errors'],[],log)
            d=diagnose(log,[c]);blocks=d['domain_misses']
            self.assertEqual(d['blocked_calls'],[],log)
            self.assertEqual(len(blocks),2,log)
            self.assertTrue(all(b['fallback_executed'] for b in blocks),log)
            self.assertEqual({b['scenario']['expression'] for b in blocks},{'0','2'})
            null=next(b for b in blocks if b['scenario']['expression']=='0')
            self.assertNotIn('p->type',null['reads'])
            other=next(b for b in blocks if b['scenario']['expression']=='2')
            self.assertEqual(other['reads']['p->type'],'3')
            self.assertEqual({e['scenario']['expression'] for e in d['target_events'] if e['phase']=='target_enter'}, {'0','1','2'},log)
            # A source-backed fixture repair, NOT an LLM performance result.
            repaired=json.dumps(dict(body='{ if (!p) return -1; return p->type; }',relation=dict(cases=[
                dict(when='p == 0', **{'return':'-1'},writes={},source_evidence=['original null return']),
                dict(when='p != 0 && (p->type == 1 || p->type == 3)', **{'return':'p->type'},writes={},source_evidence=['original pointee read'])])))
            fixed=parse_generated_body(repaired,c,direct_c=True)
            build_policy(src,build,['unit.c'],[c],{c['key']:fixed},2,'clang-13',RUNTIME,[],{})
            execution=execute_klee(root,build,'repaired',10,ENGINE,env,bitcode_group='policy',
                                   extra_args=['--oda-trace-events','--max-tests=0'])
            fixed_log=(root/'klee/repaired.stderr').read_text()
            fixed_diag=diagnose(fixed_log,[c])
            self.assertEqual(execution['errors'],[],fixed_log)
            self.assertEqual(fixed_diag['blocked_calls'],[])
            self.assertEqual({e['scenario']['expression'] for e in fixed_diag['target_events']}, {'0','1','2'})
            expected={e['scenario']['expression']:e['expression'] for e in fixed_diag['target_events'] if e['phase']=='target_exit'}
            tests=list((root/'klee/repaired').glob('*.ktest'))
            self.assertEqual(len(tests),3)
            # Original function execution, after the summary process has exited.
            build_policy(src,build,['unit.c'],[c],{c['key']:original},3,'clang-13',RUNTIME,[],{})
            for index,test in enumerate(tests):
                group='original-replay-'+str(index)
                replay=execute_klee(root,build,group,10,ENGINE,env,bitcode_group='policy',
                    extra_args=['--oda-trace-events','--replay-ktest-file='+str(test)])
                trace=diagnose((root/'klee'/(group+'.stderr')).read_text(),[c])
                self.assertEqual(replay['errors'],[])
                exit_event=next(e for e in trace['target_events'] if e['phase']=='target_exit')
                self.assertEqual(exit_event['expression'],expected[exit_event['scenario']['expression']])
            if os.environ.get('ODA_GUARD_TEST_EVIDENCE'):
                shutil.copytree(root,os.environ['ODA_GUARD_TEST_EVIDENCE'])


if __name__ == '__main__':unittest.main()
