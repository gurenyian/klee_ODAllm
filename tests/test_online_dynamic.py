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

    def test_concrete_setup_runs_original_dependency_before_measurement(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            self.fixture(source)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [12]})
            for candidate in candidates:
                candidate['measurement_gate'] = True
            policy = Path(directory) / 'policy'
            instrument(source, ['target.c', 'dependency.c'], candidates, policy)
            driver = Path(directory) / 'driver.c'
            driver.write_text('''#include <stdint.h>
#include <stdio.h>
int process(unsigned input);
int oda_harness_measure_active = 0;
uint64_t oda_online_mask(unsigned site) { (void)site; return 0; }
int main(void) {
    int setup = process(15);
    oda_harness_measure_active = 1;
    printf("%d %d\\n", setup, process(15));
}
''')
            executable = Path(directory) / 'gated'
            subprocess.run(['clang-13', '-std=c11', '-DODA_POLICY',
                            str(policy / 'target.c'), str(policy / 'dependency.c'),
                            str(driver), '-o', str(executable)], check=True)
            self.assertEqual(subprocess.check_output([str(executable)], text=True).strip(),
                             '100 0')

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

    def test_changed_dependency_is_protected_but_header_alone_is_not(self):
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
            self.assertEqual([candidate['name'] for candidate in candidates],
                             ['cheap_score', 'complex_score'])
            (source / 'settings.h').write_text('#define SETTINGS 1\n')
            dependency = source / 'dependency.c'
            dependency.write_text('#include "settings.h"\n' + dependency.read_text())
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [12]},
                                     shared_changes=['header:settings.h'])
            self.assertEqual([candidate['name'] for candidate in candidates],
                             ['cheap_score', 'complex_score'])

    def test_generic_summary_rejects_owned_aggregate_pointer_without_allocator(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / 'target.c').write_text('''struct Buffer { char *ptr; unsigned size; };
int resize_buffer(struct Buffer *, unsigned);
int process(struct Buffer *buffer, unsigned size) { return resize_buffer(buffer, size); }
''')
            (source / 'dependency.c').write_text('''#include <stdlib.h>
struct Buffer { char *ptr; unsigned size; };
int resize_buffer(struct Buffer *buffer, unsigned size) {
    char *next = realloc(buffer->ptr, size);
    if (!next) return -1;
    buffer->ptr = next;
    buffer->size = size;
    return 0;
}
''')
            functions, candidates = discover(source, ['target.c', 'dependency.c'],
                                             'target.c::process', {'target.c': [3]},
                                             typed=True, compiled_c=True, generic_config={})
            self.assertEqual(candidates, [])
            dependency = next(function for function in functions
                              if function['key'] == 'dependency.c::resize_buffer')
            self.assertEqual(dependency['generic_abi_rejection'],
                             'allocator-owned aggregate pointer state exceeds generic ABI v1')

    def test_generic_summary_allows_error_only_allocator_beyond_read_only_callee(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / 'target.c').write_text('''struct State { char *ptr; unsigned value; };
int parse(struct State *, unsigned);
int process(struct State *state, unsigned value) { return parse(state, value); }
''')
            (source / 'dependency.c').write_text('''#include <stdlib.h>
struct State { char *ptr; unsigned value; };
static int report_error(const char *message) {
    void *temporary = malloc(8);
    free(temporary);
    return message[0] ? -1 : -1;
}
int parse(struct State *state, unsigned value) {
    if (!value) return report_error("bad");
    state->value = value;
    return 0;
}
''')
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [3]},
                                     typed=True, compiled_c=True, generic_config={})
            self.assertIn('parse', [candidate['name'] for candidate in candidates])
            parser = next(candidate for candidate in candidates if candidate['name'] == 'parse')
            self.assertIn('struct State { char *ptr; unsigned value; };',
                          parser['local_type_declarations'])

    def test_generic_summary_rejects_allocator_through_writable_aggregate_callee(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / 'target.c').write_text('''struct State { char *ptr; unsigned value; };
int parse(struct State *, unsigned);
int process(struct State *state, unsigned value) { return parse(state, value); }
''')
            (source / 'dependency.c').write_text('''#include <stdlib.h>
struct State { char *ptr; unsigned value; };
static int grow(struct State *state) {
    char *next = realloc(state->ptr, 8);
    if (!next) return -1;
    state->ptr = next;
    return 0;
}
int parse(struct State *state, unsigned value) {
    if (grow(state) < 0) return -1;
    state->value = value;
    return 0;
}
''')
            functions, candidates = discover(source, ['target.c', 'dependency.c'],
                                             'target.c::process', {'target.c': [3]},
                                             typed=True, compiled_c=True, generic_config={})
            self.assertNotIn('parse', [candidate['name'] for candidate in candidates])
            parser = next(function for function in functions if function['name'] == 'parse')
            self.assertEqual(parser['generic_abi_rejection'],
                             'allocator-owned aggregate pointer state exceeds generic ABI v1')

    def test_generic_summary_rejects_aggregate_forwarded_to_read_only_allocator_callee(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / 'target.c').write_text('''struct State { char *ptr; unsigned value; };
int parse(struct State *);
int process(struct State *state) { return parse(state); }
''')
            (source / 'dependency.c').write_text('''#include <stdlib.h>
struct State { char *ptr; unsigned value; };
static int helper(const char *bytes) {
    void *temporary = malloc(8);
    free(temporary);
    return bytes[0] ? 0 : -1;
}
int parse(struct State *state) { return helper((const char *)state); }
''')
            functions, candidates = discover(source, ['target.c', 'dependency.c'],
                                             'target.c::process', {'target.c': [3]},
                                             typed=True, compiled_c=True, generic_config={})
            self.assertNotIn('parse', [candidate['name'] for candidate in candidates])
            parser = next(function for function in functions if function['name'] == 'parse')
            self.assertEqual(parser['generic_abi_rejection'],
                             'allocator-owned aggregate pointer state exceeds generic ABI v1')
