"""Checks for non-table online symbolic expressions and conservative guards."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.online_summary.dynamic import discover, instrument, reference_driver
from examples.online_summary.expression_request import (compile_expression, evaluate,
                                                        request_site, validate_response)


class ExpressionTests(unittest.TestCase):
    def test_compiler_and_evaluator(self):
        expression = '(input & 1) + ((input >> 1) & 1) + ((input >> 2) & 1) + ((input >> 3) & 1)'
        tokens = compile_expression(expression)
        self.assertLess(len(tokens), 64)
        for input_value in (0, 1, 2, 7, 15, 16, 0xffffffff):
            self.assertEqual(evaluate(tokens, input_value), (input_value & 15).bit_count())
        with self.assertRaises(ValueError):
            compile_expression('__import__("os").system("true")')

    @unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
    def test_exhaustive_interval_validation_and_symbolic_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.mkdir()
            for name in ('target.c', 'dependency.c'):
                shutil.copyfile(ROOT / 'examples/online_summary/dynamic_fixture' / name, source / name)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [12]})
            reference_driver(candidates, root / 'reference_driver.c')
            reference = root / 'reference'
            subprocess.run(['clang-13', '-std=c11', str(source / 'dependency.c'),
                            str(root / 'reference_driver.c'), '-o', str(reference)], check=True)
            candidate = dict(input_min=7, input_max_exclusive=24,
                             expression='(input & 1) + ((input >> 1) & 1) + '
                                        '((input >> 2) & 1) + ((input >> 3) & 1)')
            first, last, tokens = validate_response(json.dumps(candidate), reference, 1)
            self.assertEqual((first, last), (7, 24))
            self.assertGreater(len(tokens), 1)
            candidate['expression'] = 'input + 1'
            with self.assertRaisesRegex(ValueError, 'differs'):
                validate_response(json.dumps(candidate), reference, 1)
            inventory = root / 'inventory.json'
            inventory.write_text(json.dumps(candidates))
            context = root / 'context.txt'
            context.write_text('arguments: 1 symbolic\nconstraints (KQuery):\n(query [] false)\n')
            events = root / 'events'
            with patch.dict(os.environ, ODA_ONLINE_INVENTORY=str(inventory),
                            ODA_ONLINE_REFERENCE=str(reference), ODA_ONLINE_CONTEXT=str(context),
                            ODA_ONLINE_EVENT_DIR=str(events)):
                self.assertFalse(request_site(1, json.dumps(candidate)))
            self.assertFalse((events / 'program-1.txt').exists())
            self.assertFalse(json.loads((events / 'site-1.json').read_text())['validated'])
            policy = root / 'policy'
            instrument(source, ['dependency.c'], candidates, policy, True, True)
            policy_source = (policy / 'dependency.c').read_text()
            self.assertIn('oda_online_eval(1u, input', policy_source)
            self.assertNotIn('oda_mask', policy_source)
            driver = root / 'driver.c'
            driver.write_text('''#include <stdint.h>
#include <stdio.h>
int complex_score(unsigned input);
uint64_t oda_online_program_state(unsigned site, unsigned input)
{ (void)site; (void)input; return ((uint64_t)10 << 32) | 8u; }
unsigned oda_online_program_length(unsigned site) { (void)site; return 1; }
uint64_t oda_online_program_token(unsigned site, unsigned index)
{ (void)site; (void)index; return ((uint64_t)2 << 32) | 7u; }
int main(void)
{ printf("%d %d %d\\n", complex_score(8), complex_score(9), complex_score(10)); }
''')
            executable = root / 'policy-test'
            subprocess.run(['clang-13', '-std=c11', '-DODA_POLICY',
                            '-I' + str(ROOT / 'examples/online_summary'),
                            str(policy / 'dependency.c'), str(driver), '-o', str(executable)], check=True)
            self.assertEqual(subprocess.check_output([str(executable)], text=True).strip(), '7 7 2')
