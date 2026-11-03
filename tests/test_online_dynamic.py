"""Checks for name-independent candidate discovery and conservative fallback."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.online_summary.dynamic import discover, instrument, reference_driver


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class DynamicSelectionTests(unittest.TestCase):
    def fixture(self, destination):
        destination.mkdir()
        for name in ('target.c', 'dependency.c', 'harness.c'):
            shutil.copyfile(ROOT / 'examples/online_summary/dynamic_fixture' / name, destination / name)

    def test_renamed_dependencies_are_discovered_and_instrumented(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            self.fixture(source)
            for name in ('target.c', 'dependency.c'):
                path = source / name
                path.write_text(path.read_text().replace('cheap_score', 'local_adjust')
                                .replace('complex_score', 'fold_bits'))
            functions, candidates = discover(source, ['target.c', 'dependency.c'],
                                             'target.c::process', {'target.c': [12]})
            self.assertEqual([candidate['name'] for candidate in candidates],
                             ['local_adjust', 'fold_bits'])
            self.assertTrue(all(candidate['relevant_reasons'] for candidate in candidates))
            original = (source / 'dependency.c').read_bytes()
            policy = Path(directory) / 'policy'
            instrument(source, ['target.c', 'dependency.c', 'harness.c'], candidates, policy)
            self.assertEqual((source / 'dependency.c').read_bytes(), original)
            self.assertEqual((policy / 'dependency.c').read_text().count('uint64_t oda_mask = oda_online_mask('), 2)
            state_policy = Path(directory) / 'state_policy'
            instrument(source, ['target.c', 'dependency.c'], candidates, state_policy, True)
            self.assertEqual((state_policy / 'dependency.c').read_text().count(
                'uint64_t oda_mask = oda_online_mask_state('), 2)
            self.assertIn('oda_online_mask_state(1u, input)',
                          (state_policy / 'dependency.c').read_text())
            self.assertNotIn('klee_assume', (source / 'harness.c').read_text())
            reference_driver(candidates, Path(directory) / 'reference_driver.c')
            self.assertIn('fold_bits(input)', (Path(directory) / 'reference_driver.c').read_text())
            self.assertEqual(len(functions), 3)

    def test_summary_never_replaces_out_of_domain_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            self.fixture(source)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [12]})
            policy = Path(directory) / 'policy'
            instrument(source, ['target.c', 'dependency.c'], candidates, policy)
            driver = Path(directory) / 'driver.c'
            driver.write_text('''#include <stdint.h>
#include <stdio.h>
int process(unsigned input);
uint64_t oda_online_mask(unsigned site) { (void)site; return 0; }
int main(void) { for (unsigned input = 0; input < 32; ++input) printf("%d\\n", process(input)); }
''')
            executable = Path(directory) / 'policy-bin'
            subprocess.run(['clang-13', '-std=c11', '-DODA_POLICY', str(policy / 'target.c'),
                            str(policy / 'dependency.c'), str(driver), '-o', str(executable)], check=True)
            outputs = [int(value) for value in subprocess.check_output([str(executable)], text=True).splitlines()]
            self.assertEqual(outputs[15], 0)
            self.assertEqual(outputs[31], 100)

    def test_global_read_is_not_a_pure_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            self.fixture(source)
            path = source / 'dependency.c'
            path.write_text(path.read_text().replace('int complex_score(unsigned input)\n{',
                                                    'unsigned external_state;\nint complex_score(unsigned input)\n{\n    return (int)external_state;'))
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [12]})
            self.assertEqual([candidate['name'] for candidate in candidates], ['cheap_score'])

    def test_changed_dependency_and_header_are_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            self.fixture(source)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process',
                                     {'target.c': [12], 'dependency.c': [6]},
                                     protected_files=['dependency.c'])
            self.assertEqual(candidates, [])
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [12]},
                                     shared_changes=['header:settings.h'])
            self.assertEqual(candidates, [])
