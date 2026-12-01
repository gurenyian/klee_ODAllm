"""Counterexamples and compiler-active branch inversion, not prompt snapshots."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from examples.online_summary.predicate_relations import (compiler_layout, enum_values,
                                                         extract_relations, solve_relations)
from examples.online_summary.input_relations import decimal_spec, generate_decimal_body


@unittest.skipUnless(shutil.which('clang-13') and importlib.util.find_spec('z3'), 'Clang 13 and Z3 required')
class InputRelationsTests(unittest.TestCase):
    def extract(self, body):
        text = '''typedef long int64_t; typedef unsigned long size_t;
extern int parse(int64_t *number, const char *s, size_t len, const char **end, int radix);
int target(const char *value) {
    int64_t num; const char *tail;
    if (!value || parse(&num, value, 20, &tail, 0) < 0) return -1;
''' + body + '\nreturn 0;\n}\n'
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'case.c'; path.write_text(text)
            p = subprocess.run(['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(path)],
                               capture_output=True, text=True, check=True)
            tree = json.loads(p.stdout)
            node = next(n for n in tree['inner'] if n.get('name') == 'target')
        candidate = dict(name='parse', key='unit.c::parse', target_file='case.c',
            parameters=['number','s','len','end','radix'], source='parser hypothesis',
            original_body='{ return -1; }', parameter_declarations=[dict(name=n,c_type=t) for n,t in zip(
                ['number','s','len','end','radix'], ['int64_t *','const char *','size_t','const char **','int'])])
        candidate['target_relation_analysis'] = extract_relations(node, text.encode(), candidate,
                                                                 compiler_layout('clang-13', []))
        changed = [i+1 for i,l in enumerate(text.splitlines()) if 'return 77' in l]
        return candidate, changed

    def solve(self, candidate, lines):
        return solve_relations(candidate, {'branch_coverage_feedback': {
            'uncovered_lines': ['case.c:'+str(n) for n in lines]}}, max_goals=32)

    def test_macro_overflow_and_switch_fallthrough_preserve_prior_products(self):
        c, lines = self.extract('''
#define MULTIPLY(dst,a,b) __builtin_mul_overflow(a,b,dst)
switch (*tail) {
case 'A': if (MULTIPLY(&num,num,1024)) return -1;
case 'B': if (MULTIPLY(&num,num,1024))
    return 77;
default: return -1;
}''')
        solved = self.solve(c, lines)
        spec = decimal_spec(c, solved)
        ranges = {chr(g['suffix']):g['numeric_interval'] for g in spec['goals'] if g.get('interval_proved')}
        self.assertEqual(ranges['A'], [8796093022208,9007199254740991])
        self.assertEqual(ranges['B'], [9007199254740992,999999999999999999])
        self.assertEqual(spec['status'], 'hypothesis_requires_original_miter')
        self.assertNotIn('git__strntol64', generate_decimal_body(c, spec))
        self.assertIn(c['original_body'], generate_decimal_body(c, spec))

    def test_hull_does_not_claim_every_value_between_negative_positive_overflow(self):
        c, lines = self.extract("if (__builtin_mul_overflow(num,1024,&num)) return 77;")
        goals = self.solve(c, lines)['goals']
        numeric = next(p for p in goals[0]['projections'] if p['symbol']=='out_number')
        self.assertEqual(numeric['interval_hull'],[-(2**63),2**63-1])
        self.assertFalse(numeric['hull_is_joint_input_domain'])

    def test_reassignment_kills_previous_output_dependency(self):
        c, lines = self.extract("num = 1; if (num == 7)\n return 77;")
        self.assertEqual(self.solve(c, lines)['goals'], [])

    def test_unknown_call_is_reported_and_never_guessed(self):
        c, lines = self.extract("extern int opaque(long); if (opaque(num))\n return 77;")
        self.assertTrue(any('opaque' in p['reason'] for p in c['target_relation_analysis']['unsupported']))
        self.assertEqual(self.solve(c, lines)['goals'], [])

    def test_second_call_is_not_given_first_call_outputs(self):
        c, lines = self.extract("parse(&num,value,20,&tail,0); if (num==7)\n return 77;")
        self.assertTrue(any('multiple candidate' in p['reason'] for p in c['target_relation_analysis']['unsupported']))

    def test_feedback_file_mismatch_does_not_select_same_number_in_other_file(self):
        c, lines = self.extract("if (num==7) return 77;")
        result = solve_relations(c, {'branch_coverage_feedback': {'uncovered_lines':['elsewhere.c:'+str(lines[0])]}})
        # Foreign feedback is not a constraint. Selection remains source goals.
        self.assertEqual(result['selection'], 'source goals; no coverage feedback supplied')

    def test_short_circuit_infeasible_branch_is_not_a_goal(self):
        c, lines = self.extract("if (num == 7 && num == 9)\n return 77;")
        self.assertEqual(self.solve(c, lines)['goals'], [])

    def test_variadic_switch_enum_keeps_supported_short_circuit_path(self):
        text = '''#include <stdarg.h>
enum Key { FIRST = 3, SECOND, THIRD = 7 };
extern int dependency(int);
extern int opaque(int);
int target(int key, ...) {
    va_list ap;
    va_start(ap, key);
    switch (key) {
    case SECOND: {
        int input = va_arg(ap, int);
        if (dependency(input) < 0 || opaque(input) < 0)
            return 77;
        break;
    }
    default: break;
    }
    va_end(ap);
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'switch.c'
            path.write_text(text)
            result = subprocess.run(['clang-13', '-Xclang', '-ast-dump=json',
                                     '-fsyntax-only', str(path)],
                                    capture_output=True, text=True, check=True)
            tree = json.loads(result.stdout)
        node = next(part for part in tree['inner'] if part.get('name') == 'target')
        candidate = dict(name='dependency', key='switch.c::dependency',
                         parameters=['input'], target_file='switch.c')
        analysis = extract_relations(node, text.encode(), candidate,
                                     compiler_layout('clang-13', []),
                                     enumerators=enum_values(tree))
        self.assertEqual(analysis['status'], 'partial')
        self.assertTrue(any(goal['line'] == 12 for goal in analysis['goals']), analysis)
        self.assertTrue(any('opaque' in item['reason'] for item in analysis['unsupported']))
        self.assertTrue(any(any(step.get('switch_case') == 4 for step in goal['path'])
                            for goal in analysis['goals']))


if __name__ == '__main__': unittest.main()
