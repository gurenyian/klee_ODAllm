"""Same-process LLVM C-stub loading smoke test."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


KLEE = Path(os.environ.get('ODA_KLEE_BIN', '/tmp/oda-klee-build/bin/klee'))
KLEE_ROOT = Path('/snap/klee/current/usr/local')


@unittest.skipUnless(KLEE.exists(), 'Patched KLEE required')
class OnlineLlvmDynamicTests(unittest.TestCase):
    def test_loaded_c_stub_handles_intrinsics_and_local_stack(self):
        driver = '''#include <klee/klee.h>
extern int oda_online_compiled_stub(unsigned, int, int *);
int main(void) {
    int value = 0;
    int valid = 0;
    klee_make_symbolic(&value, sizeof(value), "value");
    klee_assume(value >= 0 && value <= 2);
    int result = oda_online_compiled_stub(0u, value, &valid);
    if (valid && result == 3) klee_assert(0);
    return 0;
}
'''
        stubs = {
            'max': '''int oda_online_generated_0(int value) {
    return value > 1 ? value : 1;
}
''',
            'overflow': '''int oda_online_generated_0(int value) {
    int sum = 0;
    if (__builtin_add_overflow(value, 1, &sum)) return 0;
    return sum;
}
''',
            'stack': '''int oda_online_generated_0(int value) {
    volatile int local = value;
    return local == 1 ? 3 : 1;
}
''',
            'external': '''extern int helper(int);
int oda_online_generated_0(int value) {
    return helper(value);
}
''',
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'driver.c').write_text(driver)
            subprocess.run(['clang-13', '-O0', '-g0', '-emit-llvm',
                            '-Xclang', '-disable-O0-optnone',
                            '-I' + str(KLEE_ROOT / 'include'), '-c',
                            root / 'driver.c', '-o', root / 'driver.bc'],
                           check=True, capture_output=True)
            for label, stub in stubs.items():
                with self.subTest(label=label):
                    (root / 'stub.c').write_text(stub)
                    subprocess.run(['clang-13', '-O1', '-g0', '-emit-llvm', '-c',
                                    root / 'stub.c', '-o', root / 'stub-0.bc'],
                                   check=True, capture_output=True)
                    ir = subprocess.run(['llvm-dis-13', '-o', '-', root / 'stub-0.bc'],
                                        text=True, check=True, capture_output=True).stdout
                    if label == 'overflow':
                        self.assertIn('call ', ir)
                    if label == 'stack':
                        self.assertIn('alloca ', ir)
                    result = subprocess.run(
                        [str(KLEE), '--libc=klee', '--external-calls=concrete',
                         '--max-time=10s', '--output-dir=' + str(root / label),
                         str(root / 'driver.bc')],
                        env=dict(os.environ, ODA_ONLINE_BITCODE_DIR=str(root)),
                        text=True, capture_output=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stderr[-3000:])
                    if label == 'external':
                        self.assertNotIn('online C stub loaded:', result.stderr)
                    else:
                        self.assertIn('online C stub loaded: oda_online_generated_0',
                                      result.stderr)
                    self.assertTrue(list((root / label).glob('*.ktest')))

    def test_loaded_c_stub_forks_on_symbolic_argument(self):
        driver = '''#include <klee/klee.h>
extern int oda_online_compiled_stub(unsigned, int, int *);
static int target(int value) {
    int valid = 0;
    int result = oda_online_compiled_stub(0u, value, &valid);
    return valid ? result : 7;
}
int main(void) {
    int value;
    klee_make_symbolic(&value, sizeof(value), "value");
    klee_assume(value >= 0 && value <= 1);
    if (target(value) == 10) klee_assert(0);
    return 0;
}
'''
        stub = '''int oda_online_generated_0(int value) {
    return value == 0 ? 10 : 20;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'driver.c').write_text(driver, encoding='utf-8')
            (root / 'stub.c').write_text(stub, encoding='utf-8')
            for name in ('driver', 'stub'):
                subprocess.run(['clang-13', '-std=c11', '-O1' if name == 'stub' else '-O0',
                                '-g0', '-emit-llvm',
                                '-Xclang', '-disable-O0-optnone',
                                '-I' + str(KLEE_ROOT / 'include'), '-c', root / (name + '.c'),
                                '-o', root / (name + '.bc')], check=True, capture_output=True)
            (root / 'stub-0.bc').write_bytes((root / 'stub.bc').read_bytes())
            environment = dict(os.environ, ODA_ONLINE_BITCODE_DIR=str(root))
            try:
                result = subprocess.run([str(KLEE), '--libc=klee', '--external-calls=concrete',
                                         '--max-time=10s', '--output-dir=' + str(root / 'out'),
                                         str(root / 'driver.bc')], env=environment,
                                        text=True, capture_output=True, timeout=20)
            except subprocess.TimeoutExpired as exc:
                self.fail(str(exc.stderr[-3000:] if exc.stderr else exc))
            self.assertEqual(result.returncode, 0, result.stderr[-3000:])
            self.assertIn('online C stub loaded: oda_online_generated_0', result.stderr)
            self.assertEqual(len(list((root / 'out').glob('*.ktest'))), 2)
            self.assertEqual(len(list((root / 'out').glob('*.assert.err'))), 1)

    def test_loaded_c_stub_writes_symbolic_memory(self):
        driver = '''#include <stdint.h>
#include <stddef.h>
#include <klee/klee.h>
extern int oda_online_compiled_stub(unsigned, int64_t *, const char *,
                                    size_t, const char **, int, int *);
int main(void) {
    char input[2] = {0, 0};
    int64_t output = 0;
    const char *end = 0;
    int valid = 0;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_assume(input[1] == 0);
    klee_assume(input[0] == '1' || input[0] == '2');
    int result = oda_online_compiled_stub(0u, &output, input, 1, &end, 10, &valid);
    if (valid && result == 0 && end == input + 1 && output == 2)
        klee_assert(input[0] == '2');
    return 0;
}
'''
        stub = '''#include <stdint.h>
#include <stddef.h>
int oda_online_generated_0(int64_t *result, const char *input, size_t length,
                           const char **endptr, int base) {
    if (length != 1 || base != 10) return -1;
    *result = input[0] - '0';
    if (endptr) *endptr = input + 1;
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'driver.c').write_text(driver, encoding='utf-8')
            (root / 'stub.c').write_text(stub, encoding='utf-8')
            for name in ('driver', 'stub'):
                subprocess.run(['clang-13', '-std=c11', '-O1' if name == 'stub' else '-O0',
                                '-g0', '-emit-llvm',
                                '-Xclang', '-disable-O0-optnone',
                                '-I' + str(KLEE_ROOT / 'include'), '-c', root / (name + '.c'),
                                '-o', root / (name + '.bc')], check=True, capture_output=True)
            (root / 'stub-0.bc').write_bytes((root / 'stub.bc').read_bytes())
            environment = dict(os.environ, ODA_ONLINE_BITCODE_DIR=str(root))
            try:
                result = subprocess.run([str(KLEE), '--libc=klee', '--external-calls=concrete',
                                         '--max-time=10s', '--output-dir=' + str(root / 'out'),
                                         str(root / 'driver.bc')], env=environment,
                                        text=True, capture_output=True, timeout=20)
            except subprocess.TimeoutExpired as exc:
                self.fail(str(exc.stderr[-3000:] if exc.stderr else exc))
            self.assertEqual(result.returncode, 0, result.stderr[-3000:])
            self.assertIn('online C stub loaded: oda_online_generated_0', result.stderr)
            self.assertEqual(len(list((root / 'out').glob('*.ktest'))), 2)
            self.assertFalse(list((root / 'out').glob('*.err')))

            incompatible = '''#include <stdint.h>
#include <stddef.h>
int oda_online_generated_0(char *result, const char *input, size_t length,
                           const char **endptr, int base) {
    *result = input[0];
    return 0;
}
'''
            (root / 'stub.c').write_text(incompatible, encoding='utf-8')
            subprocess.run(['clang-13', '-std=c11', '-O1', '-emit-llvm', '-c',
                            root / 'stub.c', '-o', root / 'stub-0.bc'],
                           check=True, capture_output=True)
            rejected = subprocess.run([str(KLEE), '--libc=klee', '--external-calls=concrete',
                                       '--max-time=10s', '--output-dir=' + str(root / 'rejected'),
                                       str(root / 'driver.bc')], env=environment,
                                      text=True, capture_output=True, timeout=20)
            self.assertEqual(rejected.returncode, 0, rejected.stderr[-3000:])
            self.assertNotIn('online C stub loaded:', rejected.stderr)
            self.assertFalse(list((root / 'rejected').glob('*.err')))


if __name__ == '__main__':
    unittest.main()
