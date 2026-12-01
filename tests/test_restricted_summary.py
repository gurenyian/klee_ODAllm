"""Guarded summaries preserve unmodeled inputs through the original body."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from examples.online_summary.direct_link import generate, parse_generated_body
from examples.online_summary.run import execute_klee
from oda_commit import read_ktest

KLEE = '/home/codexklee/klee-checkpoint-build-make/bin/klee'
RUNTIME = Path('/snap/klee/current/usr/local')


def candidate(witness=False):
    result = dict(key='unit.c::dep', name='dep', target_goals=[], effect_inventory={},
                  original_body='{ while (x > 0) --x; return 0; }', support_sources={},
                  source='int dep(unsigned char x) { while (x > 0) --x; return 0; }')
    if witness:
        result['confirmed_witness'] = {'status': 'confirmed'}
    return result


def response(guards, body='{ return 0; }'):
    return json.dumps(dict(body=body, relation=dict(cases=[
        dict(when=guard, **{'return': '0'}, writes={}, source_evidence=['original source'])
        for guard in guards])))


class RestrictedGenerationTests(unittest.TestCase):
    def test_no_witness_route_selects_once_and_preserves_original_loop(self):
        c = candidate()
        body = parse_generated_body(response(['x == 3', 'x == 5']), c, direct_c=True)
        self.assertIn('= (x == 3) ? 0 : (x == 5) ? 1 : -1;', body)
        self.assertNotIn('klee_assume', body)
        self.assertIn(c['original_body'], body)
        self.assertTrue(c['exploration_domain']['original_fallback'])

    def test_initial_and_repair_prompts_request_applicability_and_fallback(self):
        for feedback in [None, {'kind': 'validation_rejection', 'failure': 'wrong output'},
                         {'solver': 'costly query'}]:
            with self.subTest(feedback=feedback), tempfile.TemporaryDirectory() as temp, \
                 patch('examples.online_summary.c_stub_context.prepare_context',
                       return_value={'text': '', 'limitations': []}), \
                 patch('examples.online_summary.direct_link.request_model',
                       return_value=response(['x == 3'])) as request:
                c = candidate()
                body, _, failure = generate(c, '', feedback, Path(temp), Mock(),
                    verification={'validation_mode': 'ktest_paths', 'budget': 10,
                                  'baseline_tests': []})
                self.assertIsNone(failure)
                self.assertIn('= (x == 3) ? 0 : -1;', body)
                self.assertNotIn('klee_assume', body)
                prompt = request.call_args.args[1]
                self.assertIn('original body as residual fallback', prompt)
                self.assertIn('constrain the exact supported format', prompt)
                self.assertNotIn('NEVER appends', prompt)
                self.assertNotIn('deliberately excluded', prompt)
                self.assertEqual(c['c_stub_report']['summary_domain'], 'guarded_original_fallback')


@unittest.skipUnless(shutil.which('clang-13') and Path(KLEE).is_file(), 'KLEE/Clang required')
class RestrictedKleeTests(unittest.TestCase):
    def run_program(self, source):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/'unit.c').write_text('#include <klee/klee.h>\n' + source)
            subprocess.run(['clang-13', '-O0', '-g', '-emit-llvm', '-c',
                            '-I'+str(RUNTIME/'include'), str(root/'unit.c'),
                            '-o', str(root/'policy.bc')], check=True, capture_output=True)
            env = dict(os.environ, KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime'))
            execution = execute_klee(root, root, 'policy', 5, KLEE, env,
                                     extra_args=['--max-tests=0'])
            self.assertEqual(execution['exit_code'], 0, execution)
            self.assertEqual(execution['errors'], [], execution)
            self.assertFalse(execution['budget_exhausted'], execution)
            tests = [dict(read_ktest(path)) for path in (root/'klee/policy').glob('*.ktest')]
            log = (root/'klee/policy.stderr').read_text()
            return tests, log

    def test_witness_keeps_modeled_and_residual_inputs(self):
        body = parse_generated_body(response(['x == 3']), candidate(True), direct_c=True)
        tests, log = self.run_program('int dep(unsigned char x) '+body+
            '\nint main(void) { unsigned char x; klee_make_symbolic(&x,1,"input"); '
            'klee_assume(x < 8); return dep(x); }')
        self.assertTrue(tests, log)
        values = {bytes.fromhex(t['input'])[0] for t in tests}
        self.assertIn(3, values)
        self.assertTrue(values - {3})
        self.assertIn('ODA_SUMMARY_FALLBACK unit.c::dep:', log)
        self.assertIn('ODA_MODELED_DOMAIN unit.c::dep', log)

    def test_multiple_modeled_cases_and_other_inputs_survive(self):
        body = parse_generated_body(response(['x == 3', 'x == 5']), candidate(), direct_c=True)
        tests, log = self.run_program('int dep(unsigned char x) '+body+
            '\nint main(void) { unsigned char x; klee_make_symbolic(&x,1,"input"); '
            'klee_assume(x < 8); dep(x); if (x == 3) return 3; return 5; }')
        values = {bytes.fromhex(t['input'])[0] for t in tests}
        self.assertTrue({3, 5} <= values, log)
        self.assertTrue(values - {3, 5}, log)

    def test_incompatible_call_executes_original_instead_of_being_pruned(self):
        body = parse_generated_body(response(['x == 3']), candidate(True), direct_c=True)
        tests, log = self.run_program('int dep(unsigned char x) '+body+
                                      '\nint main(void) { return dep(4); }')
        self.assertTrue(tests, log)
        self.assertIn('ODA_MODELED_DOMAIN unit.c::dep:0', log)
        self.assertIn('ODA_SUMMARY_FALLBACK unit.c::dep:1', log)
        self.assertNotIn('ODA_SUMMARY_EXECUTED unit.c::dep:', log)

    def test_null_guard_keeps_short_circuit_read_safety_and_output_write(self):
        c = candidate()
        c['original_body'] = '{ *out = p ? p[0] + 6 : -1; return 0; }'
        c['effect_inventory'] = {'direct_memory_writes': [{'formal_references': ['out']}]}
        raw = json.loads(response(['p != 0 && p[0] == 3'], '{ *out = 9; return 0; }'))
        raw['relation']['cases'][0]['writes'] = {'out': '9'}
        body = parse_generated_body(json.dumps(raw), c, direct_c=True)
        tests, log = self.run_program('int dep(unsigned char *p, int *out) '+body+
            '\nint main(void) { unsigned char x; int out=0; klee_make_symbolic(&x,1,"input"); '
            'klee_assume(x < 5); dep(x ? &x : 0, &out); '
            'klee_assert(out == (x ? x + 6 : -1)); return 0; }')
        values = {bytes.fromhex(t['input'])[0] for t in tests}
        self.assertTrue({0, 3} <= values, log)


if __name__ == '__main__':
    unittest.main()
