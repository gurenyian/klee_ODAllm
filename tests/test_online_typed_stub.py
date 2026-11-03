"""Typed C-stub compilation and string/int64/endptr VM effects."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from examples.online_summary.typed_stub import compile_typed_stub


def compile_parser(source, name='git__strntol64', parameters=('result', 'nptr', 'nptr_len', 'endptr', 'base')):
    return compile_typed_stub(source, name, parameters)


SOURCE = '''int git__strntol64(int64_t *result, const char *nptr, size_t nptr_len, const char **endptr, int base)
{
    size_t index = 0;
    uint64_t value = 0;
    int overflow = 0;
    while (index < nptr_len && nptr[index] >= '0' && nptr[index] <= '9') {
        uint64_t digit = nptr[index] - '0';
        if (!overflow) {
            if (value > (9223372036854775807ULL - digit) / 10ULL)
                overflow = 1;
            else
                value = value * 10ULL + digit;
        }
        index = index + 1;
    }
    if (index == 0)
        return -1;
    if (endptr)
        *endptr = nptr + index;
    if (overflow)
        return -1;
    *result = (int64_t)value;
    return 0;
}
'''


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class TypedStubTests(unittest.TestCase):
    def test_symbolic_vm_memory_effects_on_concrete_examples(self):
        program = compile_parser(SOURCE)
        header = Path(__file__).resolve().parents[1] / 'examples/online_summary'
        values = ', '.join(str(value) + 'ULL' for value in program)
        test_source = '''#include "typed_stub_runtime.h"
#include <string.h>
static const uint64_t program[] = {''' + values + '''};
int oda_online_stub_state(unsigned site, unsigned input) { (void)site; (void)input; return 1; }
unsigned oda_online_stub_length(unsigned site) { (void)site; return sizeof(program) / sizeof(program[0]); }
uint64_t oda_online_stub_token(unsigned site, unsigned index) { (void)site; return program[index]; }
static int check(const char *input, int expected_return, int64_t expected_result, size_t expected_end)
{
    int64_t result = 123;
    const char *endptr = 0;
    int valid = 0;
    int outcome = oda_online_typed_stub_eval(0, &result, input, strlen(input), &endptr, 0, &valid);
    return valid && outcome == expected_return && result == expected_result &&
           (endptr ? (size_t)(endptr - input) : 999) == expected_end;
}
int main(void)
{
    return !(check("1K", 0, 1, 1) &&
             check("9223372036854775807G", 0, INT64_MAX, 19) &&
             check("9223372036854775808G", -1, 123, 19) &&
             check("X", -1, 123, 999));
}
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'test.c'
            binary = Path(directory) / 'test'
            source.write_text(test_source, encoding='utf-8')
            subprocess.run(['clang-13', '-std=c11', '-O0', '-I' + str(header), source,
                            '-o', binary], check=True, capture_output=True, text=True)
            subprocess.run([binary], check=True, capture_output=True, text=True)

    def test_rejects_external_calls_and_pointer_aliases(self):
        with self.assertRaises(ValueError):
            compile_parser(SOURCE.replace('index = index + 1', 'index = strlen(nptr)'))
        with self.assertRaises(ValueError):
            compile_parser(SOURCE.replace('*endptr = nptr + index', '*endptr = nptr'))

    def test_compiles_break_from_digit_loop(self):
        source = SOURCE.replace(
            "while (index < nptr_len && nptr[index] >= '0' && nptr[index] <= '9') {",
            "while (index < nptr_len) {\n"
            "        if (nptr[index] < '0' || nptr[index] > '9')\n"
            "            break;")
        program = compile_parser(source)
        self.assertGreater(len(program), 50)

    def test_renamed_dependency_and_formals(self):
        renamed = SOURCE.replace('git__strntol64', 'parse_amount').replace('nptr_len', 'size')
        renamed = renamed.replace('nptr', 'bytes').replace('endptr', 'tail').replace('base', 'radix')
        renamed = renamed.replace('result', 'value_out')
        self.assertEqual(compile_parser(SOURCE), compile_parser(
            renamed, 'parse_amount', ('value_out', 'bytes', 'size', 'tail', 'radix')))


if __name__ == '__main__':
    unittest.main()
