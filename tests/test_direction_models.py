"""Multiple caller directions must retain their prefixes and executable cases."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from examples.online_summary.direction_models import (direction_obligations, direction_replay_report,
    needs_direction_repair)
from examples.online_summary.direct_link import parse_generated_body, generate, build_policy, summary_lifecycle
from examples.online_summary.dynamic import discover
from examples.online_summary.ktest_validation import validate
from examples.online_summary.run import execute_klee
from oda_commit import read_ktest

KLEE = '/home/codexklee/klee-checkpoint-build-make/bin/klee'
RUNTIME = Path('/snap/klee/current/usr/local')


def fixture():
    a = dict(line=10, condition='r < 0', required_outcome='true')
    b = dict(line=12, condition='r == 0', required_outcome='true')
    return dict(key='unit.c::dep', name='dep', source='int dep(int x) { return x; }',
        original_body='{ return x; }', support_sources={}, effect_inventory={},
        confirmed_witness={'status': 'confirmed'}, target_goals=[
            dict(a, path_conditions=[a]),
            dict(b, path_conditions=[dict(a, required_outcome='false'), b])])


def three_cases(candidate):
    goals = direction_obligations(candidate)
    groups = [dict(id='negative', when='x == 0', body='{ return -1; }', **{'return': '-1'},
                   direction_ids=[g['id'] for g in goals if g['condition']=='r < 0' and g['outcome']=='true']),
              dict(id='zero', when='x == 1', body='{ return 0; }', **{'return': '0'},
                   direction_ids=[g['id'] for g in goals if
                       (g['condition']=='r < 0' and g['outcome']=='false') or
                       (g['condition']=='r == 0' and g['outcome']=='true')]),
              dict(id='positive', when='x == 2', body='{ return 1; }', **{'return': '1'},
                   direction_ids=[g['id'] for g in goals if g['outcome']=='false'])]
    for case in groups:
        case.update(writes={}, source_evidence=['original three input/result classes'])
    return dict(relation=dict(cases=groups))


class DirectionModelTests(unittest.TestCase):
    def test_prefix_stops_before_current_condition_and_descendants(self):
        c = fixture()
        c['target_goals'][0]['path_conditions'] += [c['target_goals'][1]]
        goals = direction_obligations(c)
        self.assertEqual(len(goals), 4)
        for row in goals:
            self.assertEqual(row['prefix_conditions'], [] if row['line']==10 else
                             [dict(line=10, condition='r < 0', required_outcome='false')])
        self.assertEqual(goals, direction_obligations(c))

    def test_single_witness_allows_three_executable_cases_and_reports_all_directions(self):
        c = fixture()
        body = parse_generated_body(json.dumps(three_cases(c)), c, direct_c=True)
        self.assertEqual(body.count('(x == 0) ?'), 1)
        self.assertEqual(body.count('(x == 1) ?'), 1)
        self.assertIn('return 1;', body)
        self.assertEqual(body.count('ODA_MODELED_CASE'), 3)
        self.assertEqual(c['direction_modeling']['modeled'], 4)
        self.assertFalse(c['direction_modeling']['all_directions_verified'])
        self.assertIn('return x;', body)  # Residual inputs keep the original implementation.

    def test_partial_case_is_usable_and_missing_direction_is_repairable(self):
        c = fixture()
        proposal = three_cases(c)
        proposal['relation']['cases'] = proposal['relation']['cases'][:1]
        body = parse_generated_body(json.dumps(proposal), c, direct_c=True)
        self.assertIn('return -1;', body)
        self.assertEqual(c['direction_modeling']['modeled'], 1)
        self.assertEqual(len(c['direction_modeling']['missing_direction_ids']), 3)
        self.assertTrue(needs_direction_repair(c, {}))

    def test_unknown_direction_or_metadata_only_case_is_not_accepted(self):
        c = fixture()
        proposal = three_cases(c)
        proposal['relation']['cases'][0]['direction_ids'] = ['invented']
        with self.assertRaisesRegex(ValueError, 'supplied direction'):
            parse_generated_body(json.dumps(proposal), c, direct_c=True)
        proposal = three_cases(c)
        for case in proposal['relation']['cases']:
            del case['body']
        proposal['body'] = '{ return 12; }'
        with self.assertRaisesRegex(ValueError, 'require a C body'):
            parse_generated_body(json.dumps(proposal), c, direct_c=True)

    def test_unreachable_claim_is_not_a_proof(self):
        c = fixture()
        proposal = three_cases(c)
        removed = proposal['relation']['cases'].pop()
        missing = removed['direction_ids'][-1]
        proposal['relation']['unmodeled_directions'] = [dict(direction_id=missing,
            status='infeasible_claim', reason='model thinks the prefix excludes it')]
        parse_generated_body(json.dumps(proposal), c, direct_c=True)
        row = next(r for r in c['direction_modeling']['directions'] if r['direction_id']==missing)
        self.assertEqual(row['status'], 'unmodeled')
        self.assertFalse(row['original_replay_confirmed'])

    def test_generation_and_repair_receive_all_directions_and_save_partial_ledger(self):
        c = fixture()
        proposal = three_cases(c)
        proposal['relation']['cases'] = proposal['relation']['cases'][:1]
        for feedback in (None, dict(kind='validation_rejection', failure='wrong result')):
            with self.subTest(feedback=feedback), tempfile.TemporaryDirectory() as temp, \
                 patch('examples.online_summary.c_stub_context.prepare_context',
                       return_value={'text':'', 'limitations':[]}), \
                 patch('examples.online_summary.direct_link.request_model',
                       return_value=json.dumps(proposal)) as request:
                body, _, failure = generate(c, '', feedback, Path(temp), Mock(),
                    verification={'validation_mode':'ktest_paths', 'budget':10})
                self.assertIsNone(failure)
                self.assertIn('return -1;', body)
                prompt = request.call_args.args[1]
                self.assertIn('MULTI-DIRECTION DIRECT C FORMAT', prompt)
                self.assertIn('ENVIRONMENT-SAFE INLINE C (initial generation AND every repair)', prompt)
                self.assertIn('per-case body, return and writes expressions', prompt)
                self.assertIn('Do not introduce new ordinary function calls or helper macros', prompt)
                if feedback:
                    self.assertIn('failed external call, inspect the guard as well as the body', prompt)
                self.assertNotIn('exactly ONE relation case', prompt)
                self.assertTrue((Path(temp)/'direction-obligations.json').exists())
                report = json.loads((Path(temp)/'direction-modeling.json').read_text())
                self.assertEqual(report['status'], 'partial_proposal')

    def test_case_execution_does_not_prove_both_directions_or_wrong_replay(self):
        c = fixture()
        parse_generated_body(json.dumps(three_cases(c)), c, direct_c=True)
        test = dict(ktest='one.ktest', status='path_checked',
            summary_case_counts={c['key']:{'zero':1}},
            original_target_branches=['ODA_TARGET_BRANCH 100: 0', 'ODA_TARGET_BRANCH 120: 1'])
        report = dict(branch_instrumentation={'conditions':[
            dict(start=100,line=10,switch=False), dict(start=120,line=12,switch=False)]}, tests=[test])
        result = direction_replay_report([c], report)[c['key']]
        self.assertEqual(result['confirmed'], 2)
        self.assertTrue(needs_direction_repair(c, {'post_ktest_validation':{'direction_replay':{c['key']:result}}}))
        test['status'] = 'rejected'
        self.assertEqual(direction_replay_report([c], report)[c['key']]['confirmed'], 0)


@unittest.skipUnless(shutil.which('clang-13'), 'Clang required')
class DirectionExtractionTests(unittest.TestCase):
    def extract(self, target):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = 'int dep(int);\n'+target
            (root/'target.c').write_text(source)
            (root/'dep.c').write_text('int dep(int x) { return x; }')
            _, candidates = discover(root, ['target.c','dep.c'], 'target.c::target',
                {'target.c':set(range(2, len(source.splitlines())+1))},
                typed=True, compiled_c=True, direct_link=True)
            return next(c for c in candidates if c['name']=='dep')

    def test_nested_predicates_keep_zero_and_positive_separate(self):
        c = self.extract('''int target(int x) {
    int r = dep(x);
    if (r < 0) return -1;
    if (r == 0) return 0;
    return 1;
}''')
        goals = direction_obligations(c)
        inner = [g for g in goals if g['condition']=='r == 0']
        self.assertTrue(inner)
        for row in inner:
            self.assertEqual(row['prefix_conditions'][0]['required_outcome'], 'false')
            self.assertEqual(row['prefix_conditions'][0]['condition'], 'r < 0')
        self.assertEqual({g['outcome'] for g in inner}, {'true','false'})

    def test_short_circuit_alternatives_remain_or_not_all_of(self):
        c = self.extract('''int target(int x) {
    int r = dep(x);
    if (r < 0 || r == 3) return -1;
    return 0;
}''')
        goals = direction_obligations(c)
        row = next(g for g in goals if g['outcome']=='true')
        self.assertEqual(len(row['alternatives']), 2)

    def test_switch_enumerates_cases_and_default_not_boolean_selector(self):
        c = self.extract('''int target(int x) {
    switch (dep(x)) {
    case -1: return 1;
    case 7: return 2;
    default: return 3;
    }
}''')
        switch = [g for g in direction_obligations(c) if g['predicate_kind']=='switch']
        self.assertEqual(len(switch), 3)
        self.assertEqual(len(direction_obligations(c)), 3)
        self.assertEqual({g['outcome'] for g in switch}, {'case:-1','case:7','default'})


@unittest.skipUnless(shutil.which('clang-13') and Path(KLEE).is_file(), 'KLEE/Clang required')
class DirectionKleeTests(unittest.TestCase):
    def test_switch_cases_and_default_are_confirmed_on_original_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            code = '''#include <klee/klee.h>
int dep(unsigned char x) { if (x==0) return -1; if (x==1) return 7; return 0; }
int main(void) {
    unsigned char x;
    klee_make_symbolic(&x,1,"input");
    klee_assume(x<3);
    switch (dep(x)) {
    case -1: return 10;
    case 7: return 20;
    default: return 30;
    }
}
'''
            (root/'unit.c').write_text(code)
            _, cs = discover(root,['unit.c'],'unit.c::main',{'unit.c':set(range(3,13))},
                typed=True,compiled_c=True,direct_link=True,cflags=['-I'+str(RUNTIME/'include')])
            c = next(c for c in cs if c['name']=='dep')
            goals = direction_obligations(c)
            self.assertEqual(len(goals),3)
            cases = []
            for index,(outcome,value) in enumerate([('case:-1',-1),('case:7',7),('default',0)]):
                cases.append(dict(id='case_'+str(index),when='x == '+str(index),
                    body='{ return '+str(value)+'; }',**{'return':str(value)}, writes={},
                    source_evidence=['original conditional return'],
                    direction_ids=[g['id'] for g in goals if g['outcome']==outcome]))
            body = parse_generated_body(json.dumps({'relation':{'cases':cases}}),c,direct_c=True)
            c['c_stub_report'] = dict(status='provisional',lifecycle=dict(generated=True,verified=False))
            bodies = {c['key']:body}
            module=build_policy(root,root,['unit.c'],[c],bodies,1,'clang-13',RUNTIME,[],{})
            env=dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
            run=execute_klee(root,root,'policy',10,KLEE,env,bitcode_group=Path(module).stem,
                             extra_args=['--max-tests=0'])
            self.assertFalse(run['errors'],run)
            report=validate(root,root,[c],['unit.c'],bodies,sorted((root/'klee/policy').glob('*.ktest')),
                root/'replay','clang-13',KLEE,RUNTIME,[],{},env,budget=45,
                target=dict(name='main',file='unit.c',first_line=3,last_line=12))
            artifact=os.environ.get('ODA_DIRECTION_TEST_EVIDENCE')
            if artifact:
                dest=Path(artifact)/('switch-results-'+str(len(list(Path(artifact).glob('switch-results-*')))))
                dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copytree(root,dest)
                (dest/'candidate.json').write_text(json.dumps(c,indent=2))
            self.assertEqual(report['status'],'path_checked',report)
            self.assertEqual(report['direction_replay'][c['key']]['confirmed'],3,
                             report['direction_replay'])

    def test_three_outputs_reach_nested_branches_and_original_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = '''int dep(unsigned char x) {
    int r=0;
    for (unsigned i=0; i<12; ++i) {
        if (x==0) r=-1; else if (x==1) r=0; else r=1;
    }
    return r;
}
'''
            harness = '''int main(void) {
    unsigned char x;
    klee_make_symbolic(&x,1,"input");
    klee_assume(x<3);
    int r=dep(x);
    if (r < 0) return 10;
    if (r == 0) return 20;
    return 30;
}
'''
            code = '#include <klee/klee.h>\n'+original+harness
            (root/'unit.c').write_text(code)
            first = code[:code.index(harness)].count('\n')+1
            _, cs = discover(root,['unit.c'],'unit.c::main',{'unit.c':set(range(first,len(code.splitlines())+1))},
                typed=True, compiled_c=True, direct_link=True,cflags=['-I'+str(RUNTIME/'include')])
            c = next(c for c in cs if c['name']=='dep')
            c['confirmed_witness'] = dict(status='confirmed')
            # A deterministic model response fixture tests actual compiled
            # dispatch/replay, not the success rate of an external model.
            body = parse_generated_body(json.dumps(three_cases(c)), c, direct_c=True)
            c['c_stub_report'] = dict(status='provisional',lifecycle=dict(generated=True,verified=False))
            bodies = {c['key']:body}
            module = build_policy(root, root, ['unit.c'], [c], bodies, 1, 'clang-13',RUNTIME,[],{})
            env = dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
            run = execute_klee(root,root,'policy',10,KLEE,env,bitcode_group=Path(module).stem,
                               extra_args=['--max-tests=0'])
            self.assertEqual(run['exit_code'],0,run)
            self.assertFalse(run['errors'],run)
            tests = sorted((root/'klee/policy').glob('*.ktest'))
            inputs = {bytes.fromhex(dict(read_ktest(t))['input'])[0] for t in tests}
            self.assertEqual(inputs,{0,1,2})
            report = validate(root,root,[c],['unit.c'],bodies,tests,root/'replay',
                'clang-13',KLEE,RUNTIME,[],{},env,budget=45,
                target=dict(name='main',file='unit.c',first_line=first,last_line=len(code.splitlines())))
            self.assertEqual(report['status'],'path_checked',report)
            self.assertIn(c['key'],report['checked_summary_keys'])
            directions = report['direction_replay'][c['key']]
            self.assertEqual(directions['confirmed'],directions['required'],directions)
            self.assertEqual(directions['required'],4)
            self.assertFalse(needs_direction_repair(c,{'post_ktest_validation':report}))
            artifact = os.environ.get('ODA_DIRECTION_TEST_EVIDENCE')
            if artifact:
                dest=Path(artifact)/('nested-three-results-' + str(len(list(Path(artifact).glob('nested-three-results-*')))))
                dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copytree(root,dest)
                (dest/'candidate.json').write_text(json.dumps(c,indent=2))


if __name__ == '__main__':
    unittest.main()
