"""Online summaries for bounded mutable byte buffers."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from examples.online_summary.dynamic import discover, instrument
from examples.online_summary.run_dynamic import experiment
from examples.online_summary.typed_request import request_site, validate_online_bitcode


DEPENDENCY = '''#include <stddef.h>
static unsigned char increment(unsigned char value) { return (unsigned char)(value + 1u); }
int rewrite(unsigned char *buffer, size_t length)
{
    if (length > 0)
        buffer[0] = increment(buffer[0]);
    return length ? (int)(buffer[0] & 1u) : -1;
}
'''
TARGET = '''#include <stddef.h>
int rewrite(unsigned char *, size_t);
int process(unsigned char *buffer, size_t length)
{
    int status = rewrite(buffer, length);
    if (status == 0 && buffer[0] == 4)
        return 7;
    return 0;
}
'''
HARNESS = '''#include "oda_harness.h"
int process(unsigned char *, size_t);
int main(void)
{
    unsigned char buffer[4];
    klee_make_symbolic(buffer, sizeof(buffer), "buffer");
    int result = process(buffer, sizeof(buffer) / sizeof(buffer[0]));
    oda_observe(&result, sizeof(result));
    oda_observe(buffer, sizeof(buffer));
    return 0;
}
'''
STUB = '''int oda_memory_stub(int64_t *unused_result, const char *input, size_t length,
                    const char **unused_end, int unused_base)
{
    unsigned char *buffer = (unsigned char *)input;
    if (length > 0)
        buffer[0] = (unsigned char)(buffer[0] + 1u);
    return length ? (int)(buffer[0] & 1u) : -1;
}
'''
BAD_STUB = '''extern int helper(int);
int oda_memory_stub(int64_t *unused_result, const char *input, size_t length,
                    const char **unused_end, int unused_base)
{
    return helper((int)length);
}
'''
VOID_DEPENDENCY = DEPENDENCY.replace('int rewrite(', 'void rewrite(').replace(
    'return length ? (int)(buffer[0] & 1u) : -1;', 'return;')
VOID_TARGET = TARGET.replace('int rewrite(', 'void rewrite(').replace(
    'int status = rewrite(buffer, length);', 'rewrite(buffer, length);').replace(
    'status == 0 && ', '')


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class MemorySummaryTests(unittest.TestCase):
    def test_memory_length_must_fit_exported_object_before_model_request(self):
        for argument_length, remaining in [('5', 16), ('(Read w64 0 raw)', 64)]:
            with self.subTest(length=argument_length), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                inventory = root / 'inventory.json'
                inventory.write_text(json.dumps([dict(key='dependency.c::rewrite',
                                                     abi='scalar_array',
                                                     parameter_types=['unsigned int *', 'size_t'])]))
                context = root / 'context.txt'
                context.write_text('arguments: 0 123 ' + argument_length + ' 0\n' +
                                   'input_binding: complete_object\n' +
                                   f'input_object_remaining: {remaining}\n' +
                                   'input_byte[0]: 0\nconstraints (KQuery):\n')
                environment = dict(ODA_ONLINE_INVENTORY=str(inventory),
                                   ODA_ONLINE_CONTEXT=str(context),
                                   ODA_ONLINE_EVENT_DIR=str(root / 'events'),
                                   ODA_ONLINE_VARIANT='0', ODA_ONLINE_BITCODE='1')
                with patch.dict(os.environ, environment):
                    self.assertEqual(request_site(0), 0)
                event = json.loads((root / 'events/site-0-variant-0.json').read_text())
                self.assertFalse(event['adopted'])
                self.assertIn('KLEE did not prove memory length', event['reason'])

    def test_bitcode_preflight_rejects_loader_incompatible_stubs(self):
        signature = ('int oda_online_generated_0(int64_t *result, const char *input, '
                     'size_t length, const char **end, int base)')
        bodies = {
            'valid': '{ return (int)length; }',
            'call': '{ return helper((int)length); }',
            'global': '{ return global_value + (int)length; }',
            'alloca': '{ volatile int local[4] = {0}; return local[length & 3]; }',
            'intrinsic': '{ int value = (int)length; return value > 1 ? value : 1; }',
            'overflow': ('{ int value = (int)length; int sum = 0; '
                         'return __builtin_add_overflow(value, base, &sum) ? 0 : sum; }'),
        }
        with tempfile.TemporaryDirectory() as directory:
            for label, body in bodies.items():
                source = '#include <stdint.h>\n#include <stddef.h>\n'
                if label == 'call':
                    source += 'extern int helper(int);\n'
                if label == 'global':
                    source += 'int global_value = 1;\n'
                bitcode = Path(directory) / f'{label}.bc'
                subprocess.run(['clang-13', '-std=c11', '-O1', '-emit-llvm', '-c',
                                '-x', 'c', '-', '-o', str(bitcode)], input=source + signature + body,
                               text=True, check=True, capture_output=True)
                if label in ('valid', 'intrinsic', 'overflow'):
                    try:
                        validate_online_bitcode(bitcode, 'oda_online_generated_0')
                    except ValueError as error:
                        self.fail(f'{label}: {error}')
                elif label == 'alloca':
                    with self.assertRaisesRegex(ValueError, 'memory intrinsic'):
                        validate_online_bitcode(bitcode, 'oda_online_generated_0')
                else:
                    with self.assertRaises(ValueError, msg=label):
                        validate_online_bitcode(bitcode, 'oda_online_generated_0')

    def test_allocator_call_requires_explicit_candidate_authorization(self):
        source = ('#include <stdlib.h>\n'
                  'int oda_online_generated_0(size_t size) { '
                  'void *ptr = malloc(size); return ptr != 0; }\n')
        with tempfile.TemporaryDirectory() as directory:
            bitcode = Path(directory) / 'allocator.bc'
            subprocess.run(['clang-13', '-std=c11', '-O0', '-emit-llvm', '-c',
                            '-x', 'c', '-', '-o', str(bitcode)], input=source,
                           text=True, check=True, capture_output=True)
            with self.assertRaisesRegex(ValueError, 'external or indirect call'):
                validate_online_bitcode(bitcode, 'oda_online_generated_0')
            validate_online_bitcode(bitcode, 'oda_online_generated_0', {'malloc'})
            with self.assertRaisesRegex(ValueError, 'external or indirect call'):
                validate_online_bitcode(bitcode, 'oda_online_generated_0', {'unknown_helper'})

    def test_va_copy_and_va_end_pass_loader_preflight(self):
        source = ('#include <stdarg.h>\n'
                  'int oda_online_generated_0(va_list ap) { '
                  'va_list copy; va_copy(copy, ap); '
                  'int value = va_arg(copy, int); va_end(copy); return value; }\n')
        with tempfile.TemporaryDirectory() as directory:
            bitcode = Path(directory) / 'va-copy.bc'
            subprocess.run(['clang-13', '-std=c11', '-O1', '-emit-llvm', '-c',
                            '-x', 'c', '-', '-o', str(bitcode)], input=source,
                           text=True, check=True, capture_output=True)
            validate_online_bitcode(bitcode, 'oda_online_generated_0')

    def test_bitcode_preflight_rejects_umin_loader_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            bitcode = Path(directory) / 'umin.bc'
            llvm = '''define i32 @oda_online_generated_0(i32 %value) {
  %bounded = call i32 @llvm.umin.i32(i32 %value, i32 64)
  ret i32 %bounded
}
declare i32 @llvm.umin.i32(i32, i32)
'''
            subprocess.run(['llvm-as-13', '-o', str(bitcode)], input=llvm,
                           text=True, check=True, capture_output=True)
            with self.assertRaisesRegex(ValueError, 'unsupported LLVM intrinsic'):
                validate_online_bitcode(bitcode, 'oda_online_generated_0')

    def test_bitcode_preflight_rejects_loader_incompatible_bulk_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            bitcode = Path(directory) / 'bulk-zero.bc'
            source = ('int oda_online_generated_0(const unsigned char *input) {'
                      ' unsigned char previous[20] = {0};'
                      ' for (unsigned index = 0; index < 20; ++index)'
                      '   if (input[index] != previous[index]) return 1;'
                      ' return 0; }')
            subprocess.run(['clang-13', '-std=c11', '-O1', '-emit-llvm', '-c',
                            '-x', 'c', '-', '-o', str(bitcode)], input=source,
                           text=True, check=True, capture_output=True)
            with self.assertRaisesRegex(ValueError, 'memory intrinsic the online loader cannot import'):
                validate_online_bitcode(bitcode, 'oda_online_generated_0')

    def test_bitcode_preflight_rejects_optimized_undefined_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            bitcode = Path(directory) / 'undefined.bc'
            source = ('void oda_online_generated_0(int error_class) {'
                      ' unsigned long error_addr = 0;'
                      ' *(unsigned long *)(error_addr + 0) = (unsigned long)error_class; }')
            subprocess.run(['clang-13', '-std=c11', '-O1', '-emit-llvm', '-c',
                            '-x', 'c', '-', '-o', str(bitcode)], input=source,
                           text=True, check=True, capture_output=True)
            with self.assertRaisesRegex(ValueError, 'unreachable instruction'):
                validate_online_bitcode(bitcode, 'oda_online_generated_0')

    def test_discovery_and_instrumentation_preserve_original_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            source.mkdir()
            (source / 'target.c').write_text(TARGET)
            (source / 'dependency.c').write_text(DEPENDENCY)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [6]},
                                     typed=True, compiled_c=True)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]['abi'], 'byte_buffer')
            destination = Path(directory) / 'policy'
            instrument(source, ['target.c', 'dependency.c'], candidates,
                       destination, typed=True, compiled_c=True)
            patched = (destination / 'dependency.c').read_text()
            self.assertIn('length <= 64u', patched)
            self.assertIn('oda_online_typed_stub_state', patched)
            self.assertIn('oda_online_compiled_stub', patched)
            self.assertIn('buffer[0] = increment(buffer[0])', patched)
            self.assertEqual((source / 'dependency.c').read_text(), DEPENDENCY)

    def test_integer_array_uses_element_count_and_same_memory_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            source.mkdir()
            (source / 'target.c').write_text(TARGET.replace('unsigned char', 'unsigned int'))
            (source / 'dependency.c').write_text(DEPENDENCY.replace('unsigned char', 'unsigned int'))
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [6]},
                                     typed=True, compiled_c=True)
            self.assertEqual([candidate['abi'] for candidate in candidates], ['scalar_array'])
            destination = Path(directory) / 'policy'
            instrument(source, ['target.c', 'dependency.c'], candidates,
                       destination, typed=True, compiled_c=True)
            self.assertIn('length <= 64u / sizeof(*buffer)',
                          (destination / 'dependency.c').read_text())

    def test_void_memory_dependency_instruments_void_return(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            source.mkdir()
            (source / 'target.c').write_text(VOID_TARGET)
            (source / 'dependency.c').write_text(VOID_DEPENDENCY)
            _, candidates = discover(source, ['target.c', 'dependency.c'],
                                     'target.c::process', {'target.c': [6]},
                                     typed=True, compiled_c=True)
            self.assertEqual([candidate['return_type'] for candidate in candidates], ['void'])
            destination = Path(directory) / 'policy'
            instrument(source, ['target.c', 'dependency.c'], candidates,
                       destination, typed=True, compiled_c=True)
            self.assertIn('oda_online_stub_used(0u);\n        return;',
                          (destination / 'dependency.c').read_text())

    def test_memory_candidate_marks_unmodeled_effects_and_rejects_unsupported_abi(self):
        variants = {
            'global_read': ('static unsigned char hidden_value = 1;\n' +
                            DEPENDENCY.replace('value + 1u', 'value + hidden_value')),
            'global_write': ('int global_value;\n' + DEPENDENCY.replace(
                'if (length > 0)', 'global_value = 1;\n    if (length > 0)')),
            'external_call': ('extern int external_helper(int);\n' + DEPENDENCY.replace(
                'return length ? (int)(buffer[0] & 1u) : -1;',
                'return external_helper(length ? (int)(buffer[0] & 1u) : -1);')),
            'struct_pointer': DEPENDENCY.replace('unsigned char *buffer',
                                                  'struct buffer *buffer'),
        }
        for label, dependency in variants.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                source = Path(directory)
                (source / 'target.c').write_text(TARGET)
                if label == 'struct_pointer':
                    dependency = ('struct buffer { unsigned char data[4]; };\n' +
                                  dependency.replace('buffer[0]', 'buffer->data[0]'))
                (source / 'dependency.c').write_text(dependency)
                _, candidates = discover(source, ['target.c', 'dependency.c'],
                                         'target.c::process', {'target.c': [6]},
                                         typed=True, compiled_c=True)
                if label == 'struct_pointer':
                    self.assertEqual(candidates, [])
                else:
                    self.assertEqual(len(candidates), 1)
                    self.assertEqual(candidates[0]['summary_mode'], 'speculative_unbound_state')
                    self.assertTrue(candidates[0]['unbound_state'])

    @unittest.skipUnless(Path('/tmp/oda-klee-build/bin/klee').exists(), 'Patched KLEE required')
    def test_live_c_stub_mutates_symbolic_buffer_and_replays_original(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.server.prompts.append(request['messages'][-1]['content'])
                response = dict(id='mock', object='chat.completion', created=0, model='mock',
                                choices=[dict(index=0, finish_reason='stop',
                                              message=dict(role='assistant', content=self.server.stub))])
                encoded = json.dumps(response).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_):
                pass

        evidence = Path(__file__).resolve().parents[1] / 'evidence'
        evidence.mkdir(exist_ok=True)
        integer_array = os.environ.get('ODA_ONLINE_MEMORY_INTEGER_ARRAY') == '1'
        void_return = os.environ.get('ODA_ONLINE_MEMORY_VOID') == '1'
        bad_stub = os.environ.get('ODA_ONLINE_MEMORY_BAD_STUB') == '1'
        bad_length = os.environ.get('ODA_ONLINE_MEMORY_BAD_LENGTH') == '1'
        symbolic_length = os.environ.get('ODA_ONLINE_MEMORY_SYMBOLIC_LENGTH') == '1'
        unbounded_length = os.environ.get('ODA_ONLINE_MEMORY_UNBOUNDED_LENGTH') == '1'
        dependency = VOID_DEPENDENCY if void_return else DEPENDENCY
        target = VOID_TARGET if void_return else TARGET
        if integer_array:
            dependency = dependency.replace('unsigned char', 'unsigned int')
            target = target.replace('unsigned char', 'unsigned int')
        harness = HARNESS.replace('unsigned char', 'unsigned int') if integer_array else HARNESS
        if bad_length:
            harness = harness.replace('sizeof(buffer) / sizeof(buffer[0])', 'sizeof(buffer)')
        if symbolic_length or unbounded_length:
            maximum = '8' if unbounded_length else '4'
            harness = harness.replace(
                'int result = process(buffer, sizeof(buffer) / sizeof(buffer[0]));',
                'size_t length;\n    klee_make_symbolic(&length, sizeof(length), "length");\n'
                f'    klee_assume(length >= 1 && length <= {maximum});\n'
                '    int result = process(buffer, length);\n'
                '    oda_observe(&length, sizeof(length));')
        stub = STUB.replace('unsigned char', 'unsigned int') if integer_array else STUB
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.prompts = []
        server.stub = BAD_STUB if bad_stub else stub
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(dir=evidence) as directory:
                root = Path(directory)
                repo = root / 'repo'
                repo.mkdir()
                for name, code in [('target.c', target.replace('buffer[0] == 4', 'buffer[0] == 3')),
                                   ('dependency.c', dependency), ('harness.c', harness)]:
                    (repo / name).write_text(code)
                for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                                ['git', 'config', 'user.email', 'test@example.invalid'],
                                ['git', 'add', '.'], ['git', 'commit', '-qm', 'parent']):
                    subprocess.run(command, cwd=repo, check=True, capture_output=True)
                (repo / 'target.c').write_text(target)
                subprocess.run(['git', 'add', 'target.c'], cwd=repo, check=True)
                subprocess.run(['git', 'commit', '-qm', 'changed predicate'], cwd=repo,
                               check=True)
                commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo,
                                                 text=True).strip()
                environment = dict(ODA_LLM_API_KEY='test', ODA_LLM_MODEL='mock',
                                   ODA_LLM_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                                   ODA_LLM_DISABLE_RESPONSES='1')
                with patch.dict(os.environ, environment):
                    report = experiment(root / 'result', 30, str(repo), commit,
                                        ['target.c', 'dependency.c', 'harness.c'],
                                        state_aware_klee=Path('/tmp/oda-klee-build/bin/klee'),
                                        typed=True, compiled_c=True, max_requests=2)
                self.assertEqual(report['candidates'], ['dependency.c::rewrite'])
                if bad_stub or bad_length or unbounded_length:
                    self.assertEqual(report['runtime_selection']['stub_uses'], 0)
                    self.assertTrue(all(not event['adopted'] for event in report['events']))
                    reason = ('KLEE did not prove memory length' if bad_length or unbounded_length
                              else 'external or indirect call')
                    self.assertTrue(any(reason in event['reason'] for event in report['events']))
                else:
                    self.assertGreater(report['runtime_selection']['stub_uses'], 0,
                                       [event.get('reason') for event in report['events']])
                self.assertGreater(report['groups']['policy']['real_replays'], 0)
                self.assertEqual(report['groups']['policy']['invalid_replays'], 0)
                if not (bad_length or unbounded_length):
                    self.assertTrue(any('input_binding: complete_object' in prompt and
                                        'Original dependency:' in prompt for prompt in server.prompts))
                else:
                    self.assertEqual(server.prompts, [])
                expected_abi = 'scalar_array' if integer_array else 'byte_buffer'
                self.assertTrue(any(event['abi'] == expected_abi and
                                    event['adopted'] != (bad_stub or bad_length or unbounded_length)
                                    for event in report['events']))
                if symbolic_length:
                    self.assertTrue(any('input_length_within_object: true' in event['context']
                                        for event in report['events']))
                    self.assertTrue(any(not re.fullmatch(
                        r'\s*\d+ \d+ \d+ -?\d+\s*',
                        event['context'].split('arguments:', 1)[1].split('typed_formals:', 1)[0])
                        for event in report['events']))
                self.assertEqual(report['events'][0]['abi'], expected_abi)
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_live_integer_array_summary(self):
        with patch.dict(os.environ, {'ODA_ONLINE_MEMORY_INTEGER_ARRAY': '1'}):
            self.test_live_c_stub_mutates_symbolic_buffer_and_replays_original()

    def test_live_void_memory_summary(self):
        with patch.dict(os.environ, {'ODA_ONLINE_MEMORY_VOID': '1'}):
            self.test_live_c_stub_mutates_symbolic_buffer_and_replays_original()

    def test_live_rejected_stub_falls_back_to_original(self):
        with patch.dict(os.environ, {'ODA_ONLINE_MEMORY_BAD_STUB': '1'}):
            self.test_live_c_stub_mutates_symbolic_buffer_and_replays_original()

    def test_live_oversized_element_length_falls_back_before_model_request(self):
        with patch.dict(os.environ, {'ODA_ONLINE_MEMORY_INTEGER_ARRAY': '1',
                                     'ODA_ONLINE_MEMORY_BAD_LENGTH': '1'}):
            self.test_live_c_stub_mutates_symbolic_buffer_and_replays_original()

    def test_live_symbolic_length_proven_by_klee(self):
        with patch.dict(os.environ, {'ODA_ONLINE_MEMORY_SYMBOLIC_LENGTH': '1'}):
            self.test_live_c_stub_mutates_symbolic_buffer_and_replays_original()

    def test_live_symbolic_length_not_proven_falls_back(self):
        with patch.dict(os.environ, {'ODA_ONLINE_MEMORY_UNBOUNDED_LENGTH': '1'}):
            self.test_live_c_stub_mutates_symbolic_buffer_and_replays_original()
