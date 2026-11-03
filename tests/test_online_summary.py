"""Bounded online-summary adapter checks; fixture responses are not LLM evidence."""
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
from examples.online_summary.request import SENTINEL, request_once, validate_outputs
from examples.online_summary.run import create_commit
from oda_commit import changed_lines


class OnlineSummaryTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('git'), 'Git required')
    def test_demo_has_real_changed_target_line(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            commit = create_commit(source)
            self.assertEqual(len(commit), 40)
            patch_text = subprocess.check_output(
                ['git', '-C', str(source), 'diff', '--unified=0', 'HEAD^', 'HEAD', '--', 'target.c'],
                text=True)
            changed = changed_lines(patch_text)
            lines = (source / 'target.c').read_text().splitlines()
            self.assertEqual([lines[number - 1] for number in changed], ['    if (score == 4)'])

    def test_table_validation(self):
        reference = [value.bit_count() for value in range(16)]
        mask = validate_outputs(json.dumps({'outputs': reference}), reference)
        self.assertEqual([(mask >> (4 * value)) & 15 for value in range(16)], reference)
        with self.assertRaisesRegex(ValueError, 'differs'):
            validate_outputs(json.dumps({'outputs': [0] * 16}), reference)
        with self.assertRaisesRegex(ValueError, 'sixteen'):
            validate_outputs(json.dumps({'outputs': reference[:-1]}), reference)

    @unittest.skipUnless(shutil.which('gcc'), 'C compiler required')
    def test_real_dependency_validation_and_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = ROOT / 'examples/online_summary/dependency.c'
            reference = root / ('reference.exe' if os.name == 'nt' else 'reference')
            subprocess.run(['gcc', '-std=c11', '-DODA_REFERENCE', str(source), '-o', str(reference)], check=True)
            environment = dict(ODA_ONLINE_REFERENCE=str(reference), ODA_ONLINE_DEPENDENCY=str(source),
                               ODA_ONLINE_EVENT=str(root / 'request.json'))
            outputs = [value.bit_count() for value in range(16)]
            with patch.dict(os.environ, environment):
                valid = request_once(json.dumps({'outputs': outputs}))
                self.assertNotEqual(valid, SENTINEL)
                self.assertTrue(json.loads((root / 'request.json').read_text())['validated'])
                rejected = request_once(json.dumps({'outputs': [0] * 16}))
                self.assertEqual(rejected, SENTINEL)
                self.assertFalse(json.loads((root / 'request.json').read_text())['validated'])

    @unittest.skipUnless(shutil.which('gcc'), 'C compiler required')
    def test_policy_and_fallback_run_original_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            example = ROOT / 'examples/online_summary'
            reference = [value.bit_count() for value in range(16)]
            mask = validate_outputs(json.dumps({'outputs': reference}), reference)
            driver = root / 'driver.c'
            driver.write_text('''#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
int process(unsigned input);
uint64_t oda_online_mask(void) { return strtoull(getenv("ODA_TEST_MASK"), 0, 10); }
int main(void) { for (unsigned i = 0; i < 16; ++i) printf("%d\\n", process(i)); }
''')
            executable = root / ('policy.exe' if os.name == 'nt' else 'policy')
            subprocess.run(['gcc', '-std=c11', '-DODA_POLICY', str(example / 'target.c'),
                            str(example / 'dependency.c'), str(driver), '-o', str(executable)], check=True)
            def outcomes(value):
                return subprocess.check_output([str(executable)],
                    env=dict(os.environ, ODA_TEST_MASK=str(value)), text=True).splitlines()
            self.assertEqual(outcomes(mask), outcomes(SENTINEL))
            self.assertIn('100', outcomes(mask))
