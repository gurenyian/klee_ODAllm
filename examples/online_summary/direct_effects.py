"""Bounded native comparison for a source-backed integer-output/string-input ABI."""

import json
from pathlib import Path
import re
import subprocess


VALUES = (None, '', '0', '1', '-1', '+1', 'true', 'false', ' 1', '1 ', '12x',
          '2147483647', '2147483648', '-2147483648', '-2147483649',
          '4294967295', '1k', '1M', '1g', '1kx', '999999999999999999999')


def supported(candidate, source, names):
    """Return the scalar output type only for the ABI observed by this probe."""
    if candidate.get('file') not in names or candidate.get('body_begin') is None:
        return None
    params = candidate.get('parameter_declarations') or []
    if len(params) not in (2, 5):
        return None
    if len(params) == 5 and [re.sub(r'\s+', '', p['c_type']) for p in params[2:]] != [
            'size_t', 'constchar**', 'int']:
        return None
    output = re.fullmatch(r'\s*(int|int32_t|int64_t)\s*\*\s*', params[0]['c_type'])
    string = re.fullmatch(r'\s*const\s+char\s*\*\s*', params[1]['c_type'])
    if not output or not string or not re.fullmatch(r'[A-Za-z_]\w*', candidate['name']):
        return None
    required = ('src/util/alloc.c', 'src/util/errors.c', 'src/util/runtime.c',
                'src/util/allocators/stdalloc.c')
    if not all(name in names and (source / name).is_file() for name in required):
        return None
    return output[1]


def probe_values(output_type, bounded=False):
    values = list(VALUES)
    if bounded:
        values = [value for value in values if value is not None]
        # A prefix without a following digit has different base-detection semantics.
        values.extend(('0x', '0X'))
        # Generate exact boundary strings rather than trusting an LLM's digit table.
        width = 64 if output_type == 'int64_t' else 32
        for base in range(2, 37):
            for number in ((1 << (width - 1)) - 1, 1 << (width - 1),
                           (1 << (width - 1)) + 1):
                digits = ''
                while number:
                    number, digit = divmod(number, base)
                    digits = '0123456789abcdefghijklmnopqrstuvwxyz'[digit] + digits
                values.extend((digits, '-' + digits))
        # Leading zeros do not establish overflow: guard generalizations must
        # preserve small values even when their spelling has many radix digits.
        for number in (0, 1, (1 << (width - 1)) - 1, 1 << (width - 1)):
            for length in (width // 4, width // 4 + 1, width // 4 + 2):
                digits = format(number, 'x').zfill(length)
                values.extend(('0x' + digits, '0X' + digits.upper()))
    return values


def probe_source(name, output_type, bounded=False):
    values = probe_values(output_type, bounded)
    cases = ', '.join('NULL' if value is None else json.dumps(value) for value in values)
    declaration = ', size_t, const char **, int' if bounded else ''
    loops = ('''for (base = -1; base <= 37; base++)
        for (length_mode = 0; length_mode < 3; length_mode++)
        for (null_end = 0; null_end < 2; null_end++)''' if bounded else '')
    call = ('(&out, values[i], len, null_end ? NULL : &end, base)' if bounded else
            '(&out, values[i])')
    return '''#include <stdio.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include "git2/errors.h"
#include "runtime.h"
#include "alloc.h"
#include "errors.h"
extern int ''' + name + '(' + output_type + ''' *, const char *''' + declaration + ''');
static void print_hex(const unsigned char *p, size_t n)
{
    size_t i;
    for (i = 0; i < n; i++) printf("%02x", (unsigned)p[i]);
}
int main(void)
{
    git_runtime_init_fn init_fns[] = { git_allocator_global_init, git_error_global_init };
    const char *values[] = { ''' + cases + ''' };
    size_t i;
    int prior;
    ''' + ('size_t len; int base, null_end, length_mode;' if bounded else '') + '''
    if (git_runtime_init(init_fns, 2) < 0) return 70;
    for (i = 0; i < sizeof(values) / sizeof(values[0]); i++) {
        for (prior = 0; prior < 2; prior++) ''' + loops + ''' {
            ''' + output_type + ''' out;
            ''' + ('''const char *end = NULL;
            len = length_mode ? strlen(values[i]) : 0;
            if (length_mode == 2 && len) len--;''' if bounded else '') + '''
            int ret;
            const git_error *error;
            memset(&out, 0xa5, sizeof(out));
            git_error_clear();
            if (prior) git_error_set(GIT_ERROR_INVALID, "prior-state");
            ret = ''' + name + call + ''';
            error = git_error_last();
            printf("%zu|%d|%d|", i, prior, ret);
            ''' + ('printf("%zu|%d|%d|%td|", len, base, null_end, end ? end - values[i] : (ptrdiff_t)-999);' if bounded else '') + '''
            print_hex((const unsigned char *)&out, sizeof(out));
            printf("|%d|", error ? error->klass : -999);
            if (error && error->message)
                print_hex((const unsigned char *)error->message, strlen(error->message));
            putchar('\\n');
        }
    }
    git_runtime_shutdown();
    return 0;
}
'''


def validate_effects(candidate, body, source, names, directory, clang, cflags,
                     source_cflags, ldflags=()):
    """Compare return, output bytes, and TLS error for bounded native inputs.

    Unsupported ABIs are reported explicitly; compilation or execution failures
    for a supported ABI reject the proposal instead of silently passing it.
    """
    if 'klee_oda_memory_domain' in body:
        return dict(status='unsupported', reason='Runtime memory contract requires patched KLEE; native fallback is not summary validation')
    if re.search(r'\bklee_(?:assume|make_symbolic)\s*\(', body):
        return dict(status='unsupported', reason='relational stub requires symbolic or KTest-backed validation; native enumerator cannot choose relational witnesses')
    output_type = supported(candidate, source, names)
    if output_type is None:
        return dict(status='unsupported', reason='integer-output/string-input native TLS probe unavailable')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    bounded = len(candidate.get('parameter_declarations', [])) == 5
    (directory / 'effect_probe.c').write_text(probe_source(candidate['name'], output_type, bounded),
                                              encoding='utf-8')
    original = (source / candidate['file']).read_bytes()
    replacement = (original[:candidate['body_begin']] + body.encode() +
                   original[candidate['body_end']:])
    policy_source = directory / candidate['file']
    policy_source.parent.mkdir(parents=True, exist_ok=True)
    policy_source.write_bytes(replacement)
    includes = ['-I' + str(source / 'src/util'), '-I' + str(source / 'include')]
    outputs = {}
    for group in ('original', 'replacement'):
        objects = []
        for index, name in enumerate(names):
            if name.endswith('harness.c'):
                continue
            path = policy_source if group == 'replacement' and name == candidate['file'] else source / name
            flags = (source_cflags or {}).get(name, cflags)
            obj = directory / f'{group}-{index}.o'
            command = [clang, '-std=c11', '-O0', '-ffunction-sections', '-fdata-sections',
                       *includes, '-iquote', str((source / name).parent), *flags,
                       '-c', str(path), '-o', str(obj)]
            result = subprocess.run(command, capture_output=True, text=True)
            if result.returncode:
                return dict(status='rejected', reason='native compile failed',
                            group=group, detail=result.stderr[-1200:])
            objects.append(obj)
        driver = directory / 'effect_probe.c'
        binary = directory / ('effect-' + group)
        flags = (source_cflags or {}).get(candidate['file'], cflags)
        command = [clang, '-std=c11', *includes, *flags, str(driver),
                   *map(str, objects), '-Wl,--gc-sections', *ldflags, '-o', str(binary)]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode:
            return dict(status='rejected', reason='native link failed',
                        group=group, detail=result.stderr[-1200:])
        try:
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            return dict(status='rejected', reason='native probe timed out', group=group)
        if result.returncode:
            return dict(status='rejected', reason='native probe failed', group=group,
                        exit_code=result.returncode, detail=result.stderr[-1200:])
        outputs[group] = result.stdout.splitlines()
        (directory / (group + '.effects')).write_text(result.stdout, encoding='utf-8')
    differences = [dict(case=i, original=left, replacement=right)
                   for i, (left, right) in enumerate(zip(outputs['original'],
                                                           outputs['replacement'])) if left != right]
    if len(outputs['original']) != len(outputs['replacement']):
        differences.append(dict(reason='output line count differs'))
    # Make failures actionable: row indices and output hashes alone do not tell
    # the next generation which concrete input broke the proposed relation.
    values = probe_values(output_type, bounded)
    for difference in differences[:4]:
        if 'original' not in difference:
            continue
        fields = difference['original'].split('|')
        value = values[int(fields[0])]
        difference['input'] = dict(value=value, prior_error=bool(int(fields[1])))
        if bounded:
            difference['input'].update(length=int(fields[3]), base=int(fields[4]),
                                        null_end_pointer=bool(int(fields[5])))
        for group in ('original', 'replacement'):
            parts = difference[group].split('|')
            offset = 7 if bounded else 3
            observation = dict(return_value=int(parts[2]), output_bytes=parts[offset],
                               error_class=int(parts[offset + 1]),
                               error_message=bytes.fromhex(parts[offset + 2]).decode('utf-8', errors='replace'))
            if bounded:
                observation['end_offset'] = int(parts[6])
            difference[group + '_observation'] = observation
    return dict(status='rejected' if differences else 'passed',
                scope='bounded native return, output bytes, TLS error class and message' +
                      ('; length/base boundaries and end-pointer effects' if bounded else ''),
                cases=len(outputs['original']), counterexamples=differences[:4])
