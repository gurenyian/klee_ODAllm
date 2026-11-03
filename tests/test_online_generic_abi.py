"""Signature-driven adapters, including live same-state alias/return checks."""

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
from examples.online_summary.generic_abi import configuration, describe, primitive_type, require_runtime
from examples.online_summary.run_dynamic import experiment
from examples.online_summary.typed_request import validate_literal_byte_indices


KLEE = Path(os.environ.get('ODA_TEST_KLEE', '/home/codexklee/oda-runtime/klee-build/bin/klee'))
SOURCE = '''static unsigned increment(unsigned input) { return input + 1; }
long long adjust(int *first, const char *text, unsigned char tag, int *alias)
{
    *first = (int)increment((unsigned)*first);
    if (tag && text[0] == '7') *alias += 2;
    return 4294967296LL + *first;
}
int process(int *output, const char *input, unsigned char flag)
{
    long long result = adjust(output, input, flag, output);
    if (result == 4294967300LL && *output == 4)
        return 77;
    return 0;
}
'''
STUB = '''long long adjust(int *first, const char *text, unsigned char tag, int *alias)
{
    *first += 1;
    if (tag && text[0] == '7') *alias += 2;
    return 4294967296LL + *first;
}
'''
HARNESS = '''#include "oda_harness.h"
#include <assert.h>
int process(int *, const char *, unsigned char);
int main(void)
{
    unsigned char input[3];
    klee_make_symbolic(input, sizeof(input), "input");
    klee_assume(input[0] < 4);
    int output = input[0];
    char text[2] = {(char)input[1], 0};
    int result = process(&output, text, input[2]);
    assert(output == (int)input[0] + 1 + ((input[2] && input[1] == '7') ? 2 : 0));
    assert(result == (output == 4 ? 77 : 0));
    oda_observe(&result, sizeof(result));
    oda_observe(&output, sizeof(output));
    return 0;
}
'''


class DescriptorTests(unittest.TestCase):
    def test_literal_byte_indices_respect_live_object_bound_through_alias(self):
        candidate = dict(generic_signature=dict(parameters=[
            dict(index=0, name='value', kind='pointer', pointee='char')]))
        context = 'argument[0].remaining: 17\n'
        validate_literal_byte_indices('const char *cursor = value; return cursor[16];',
                                      candidate, context)
        with self.assertRaisesRegex(ValueError, 'cursor\\[17\\].*remaining 17 bytes'):
            validate_literal_byte_indices('const char *cursor = value; return cursor[17];',
                                          candidate, context)
        with self.assertRaisesRegex(ValueError, 'value\\[17\\].*remaining 17 bytes'):
            validate_literal_byte_indices('return value[17];', candidate, context)

    def test_config_rejects_unknown_and_unbounded_options(self):
        for options in ({'max_parameters': 100}, {'max_pointer_bytes': True},
                        {'max_total_bytes': 0}, {'allow_struct': True}, []):
            with self.subTest(options=options), self.assertRaises(ValueError):
                configuration(options)

    def test_aliases_resolve_without_host_width_assumptions(self):
        aliases = {'int64_t': '__int64_t', '__int64_t': 'long int'}
        self.assertEqual(primitive_type('const int64_t *', aliases)['c_type'], 'const long *')
        self.assertEqual(primitive_type('unsigned char', {})['kind'], 'integer')
        self.assertEqual(primitive_type('struct Buffer *', {})['c_type'], 'struct Buffer *')
        self.assertTrue(primitive_type('git_zstream *', {'git_zstream': 'git_zstream'})['aggregate'])
        for spelling in ('int **', 'double', 'volatile int *', 'int (*)(int)'):
            with self.subTest(type=spelling), self.assertRaises(ValueError):
                primitive_type(spelling, {})

    def test_varargs_and_aggregate_returns_are_explicit_rejections(self):
        for spelling in ('void (int, ...)', 'struct Buffer (int)', 'int (*(void))(int)'):
            with self.subTest(type=spelling), self.assertRaises(ValueError):
                describe({'type': {'qualType': spelling}, 'inner': []}, {})

    def test_va_list_state_is_not_treated_as_a_plain_struct_pointer(self):
        for original in ('va_list', 'struct __va_list_tag *'):
            node = {'type': {'qualType': 'void (' + original + ')'}, 'inner': [
                {'kind': 'ParmVarDecl', 'name': 'args', 'type': {
                    'qualType': original, 'desugaredQualType': 'struct __va_list_tag *'}}]}
            with self.subTest(original=original), self.assertRaisesRegex(ValueError, 'va_list state'):
                describe(node, {})

    def test_old_runtime_is_rejected_before_experiment(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'old klee', '')):
            with self.assertRaisesRegex(ValueError, 'rebuild'):
                require_runtime('klee')


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class DiscoveryTests(unittest.TestCase):
    def test_same_translation_unit_dependency_is_not_protected_by_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'target.c').write_text(SOURCE)
            changed = [index + 1 for index, line in enumerate(SOURCE.splitlines()) if 'return 77' in line]
            _, legacy = discover(root, ['target.c'], 'target.c::process', {'target.c': changed},
                                 protected_files=['target.c'], typed=True, compiled_c=True)
            self.assertEqual(legacy, [])
            _, candidates = discover(root, ['target.c'], 'target.c::process', {'target.c': changed},
                                     protected_files=['target.c'], typed=True, compiled_c=True,
                                     generic_config={})
            candidate, = candidates
            self.assertEqual(candidate['name'], 'adjust')
            self.assertEqual(candidate['abi'], 'generic')
            self.assertEqual(candidate['return_type'], 'long long')
            instrument(root, ['target.c'], candidates, root / 'policy', typed=True, compiled_c=True)
            subprocess.run(['clang-13', '-DODA_POLICY', '-Iexamples/online_summary', '-fsyntax-only',
                            str(root / 'policy/target.c')], capture_output=True, check=True)
            _, protected = discover(root, ['target.c'], 'target.c::process',
                                    {'target.c': [*changed, 4]}, typed=True, compiled_c=True,
                                    generic_config={})
            self.assertEqual(protected, [])

    def test_parser_output_types_and_parameter_permutations(self):
        signatures = ['int decode(int32_t *out, const char *input)',
                      'int decode(const char *input, int64_t *out)',
                      'void decode(unsigned char tag, int64_t *out, const char *input)']
        for signature in signatures:
            with self.subTest(signature=signature), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                returns = '' if signature.startswith('void') else 'return 0;'
                source = '#include <stdint.h>\nstatic int helper(int value) { return value; }\n'
                source += signature + '{ *out = helper(input[0]); ' + returns + ' }\n'
                arguments = ('1, &out, input' if signature.startswith('void') else
                             'input, &out' if 'decode(const' in signature else '&out, input')
                output_type = 'int32_t' if 'int32_t' in signature else 'int64_t'
                source += f'int process(const char *input) {{ {output_type} out = 0; decode({arguments});\n'
                source += 'if (out == 1) return 77; return 0; }\n'
                (root / 'target.c').write_text(source)
                _, candidates = discover(root, ['target.c'], 'target.c::process', {'target.c': [5]},
                                         typed=True, compiled_c=True, generic_config={})
                self.assertEqual([row['name'] for row in candidates], ['decode'])
                self.assertEqual(candidates[0]['abi'], 'generic')


@unittest.skipUnless(shutil.which('clang-13') and KLEE.exists(), 'Patched KLEE and LLVM required')
class LiveGenericTests(unittest.TestCase):
    def run_case(self, void=False, limit=False, reject=False, null=False, conditional=False):
        source, stub, harness = SOURCE, STUB, HARNESS
        if void:
            source = source.replace('long long adjust(', 'void adjust(').replace(
                'return 4294967296LL + *first;', 'return;').replace(
                'long long result = adjust', 'adjust').replace('result == 4294967300LL && ', '')
            stub = stub.replace('long long adjust(', 'void adjust(').replace(
                'return 4294967296LL + *first;', 'return;')
        if reject:
            stub = 'int adjust(void) { return 0; }'
        if null:
            source = source.replace("tag && text[0]", "tag && text && text[0]")
            stub = stub.replace("tag && text[0]", "tag && text && text[0]")
            harness = harness.replace('process(&output, text, input[2])',
                                      'process(&output, (const char *)0, input[2])').replace(
                " + ((input[2] && input[1] == '7') ? 2 : 0)", '')
        if conditional:
            source = source.replace('*first = (int)increment',
                                    'if (!tag) return 4294967296LL + *first;\n    *first = (int)increment')
            stub = stub.replace('*first += 1;',
                                'if (!tag) return 4294967296LL + *first;\n    *first += 1;')
            harness = harness.replace("1 + ((input[2] && input[1] == '7') ? 2 : 0)",
                                      "(input[2] ? 1 + (input[1] == '7' ? 2 : 0) : 0)")
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.server.prompts.append(request['messages'][-1]['content'])
                payload = json.dumps({'choices': [{'message': {'content': stub}}]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / 'repo'
            repo.mkdir()
            (repo / 'target.c').write_text(source.replace('return 77;', 'return 76;'))
            (repo / 'harness.c').write_text(harness)
            for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                            ['git', 'config', 'user.email', 'test@example.invalid'],
                            ['git', 'add', '.'], ['git', 'commit', '-qm', 'parent']):
                subprocess.run(command, cwd=repo, check=True, capture_output=True)
            (repo / 'target.c').write_text(source)
            subprocess.run(['git', 'commit', '-qam', 'target change'], cwd=repo, check=True)
            commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            server.prompts = []
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            environment = dict(ODA_LLM_API_KEY='test', ODA_LLM_MODEL='mock',
                               ODA_LLM_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                               ODA_LLM_DISABLE_RESPONSES='1', ODA_KLEE_ROOT='/snap/klee/current/usr/local')
            try:
                with patch.dict(os.environ, environment):
                    report = experiment(root / 'run', 20, str(repo), commit,
                                        ['target.c', 'harness.c'], typed=True, compiled_c=True,
                                        state_aware_klee=KLEE, max_requests=1,
                                        generic_config={'max_pointer_bytes': 1} if limit else {})
                self.assertEqual(report['candidates'], ['target.c::adjust'])
                self.assertGreater(report['groups']['policy']['real_replays'], 0)
                self.assertEqual(report['groups']['policy']['invalid_replays'], 0)
                self.assertEqual(report['groups']['policy']['coverage']['changed_lines_hit'], 1)
                if limit:
                    self.assertEqual(server.prompts, [])
                    self.assertEqual(report['runtime_selection']['stub_uses'], 0)
                    return
                event, = report['events']
                if reject:
                    self.assertFalse(event['adopted'])
                    self.assertEqual(report['runtime_selection']['stub_uses'], 0)
                    self.assertEqual(len(event['attempts']), 2)
                    return
                self.assertTrue(event['adopted'])
                self.assertGreater(report['runtime_selection']['stub_uses'], 0)
                self.assertEqual(report['groups']['policy']['klee']['errors'], [])
                context = event['context']
                first = re.search(r'argument\[0\]\.object_id: (\d+)', context)[1]
                alias = re.search(r'argument\[3\]\.object_id: (\d+)', context)[1]
                self.assertEqual(first, alias)
                self.assertIn('binding_complete: true', context)
                if null:
                    self.assertIn('argument[1].binding: null', context)
                self.assertIn('Read', context)
                self.assertIn('original KLEE expressions and pointers', server.prompts[0])
                self.assertEqual(event['parent_argv'], report['groups']['policy']['klee']['command'])
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()

    def test_wide_return_mixed_arguments_and_alias_writes(self):
        self.run_case()

    def test_void_return_keeps_same_state_writes(self):
        self.run_case(void=True)

    def test_export_limit_preserves_original_without_model_request(self):
        self.run_case(limit=True)

    def test_incompatible_stub_is_rejected_and_original_runs(self):
        self.run_case(reject=True)

    def test_null_pointer_is_forwarded_without_inventing_an_object(self):
        self.run_case(null=True)

    def test_no_write_branch_preserves_pre_call_output(self):
        self.run_case(conditional=True)

    def run_struct_case(self, limit=False, nested=False, nested_alias=False,
                        nested_limit=False, nested_unresolved=False):
        header = 'typedef struct { int value; int flag; } Record;\n'
        original = '''#include "record.h"
static int increment(int input) { return input + 1; }
int adjust(Record *record, Record *alias, int delta)
{
    record->value += increment(delta);
    alias->flag = record->value == 5;
    return record->value;
}
int process(Record *record, int delta)
{
    int result = adjust(record, record, delta);
    if (result == 5 && record->flag) return 77;
    return 0;
}
'''
        stub = '''int adjust(Record *record, Record *alias, int delta)
{
    record->value += delta + 1;
    alias->flag = record->value == 5;
    return record->value;
}
'''
        harness = '''#include "oda_harness.h"
#include "record.h"
int process(Record *, int);
int main(void)
{
    unsigned char input[2];
    klee_make_symbolic(input, sizeof(input), "input");
    klee_assume(input[0] < 5 && input[1] < 5);
    Record record = {(int)input[0], 0};
    int result = process(&record, (int)input[1]);
    oda_observe(&result, sizeof(result));
    oda_observe(&record, sizeof(record));
    return 0;
}
'''
        if nested:
            header = 'typedef struct { int *data; int value; int flag; } Record;\n'
            original = original.replace('record->value += increment(delta);',
                                        'record->value += increment(*record->data);')
            stub = stub.replace('record->value += delta + 1;',
                                'record->value += *record->data + 1;')
            harness = harness.replace('Record record = {(int)input[0], 0};',
                                      'int cell = (int)input[1];\n    Record record = {&cell, (int)input[0], 0};')
            if nested_alias:
                harness = harness.replace('Record record = {&cell, (int)input[0], 0};',
                                          'Record record = {0, (int)input[0], 0};\n    record.data = &record.value;')
            if nested_limit:
                harness = harness.replace('int cell = (int)input[1];',
                                          'int cell[256] = {(int)input[1]};').replace(
                                              'Record record = {&cell,', 'Record record = {cell,')
            if nested_unresolved:
                harness = harness.replace('unsigned char input[2];',
                                          'unsigned char input[3];').replace(
                                              'Record record = {&cell,',
                                              'int other = (int)input[0];\n    Record record = {input[2] ? &cell : &other,')

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.server.prompts.append(request['messages'][-1]['content'])
                payload = json.dumps({'choices': [{'message': {'content': stub}}]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / 'repo'
            repo.mkdir()
            (repo / 'record.h').write_text(header)
            (repo / 'target.c').write_text(original.replace('return 77;', 'return 76;'))
            (repo / 'harness.c').write_text(harness)
            for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                            ['git', 'config', 'user.email', 'test@example.invalid'],
                            ['git', 'add', '.'], ['git', 'commit', '-qm', 'parent']):
                subprocess.run(command, cwd=repo, check=True, capture_output=True)
            (repo / 'target.c').write_text(original)
            subprocess.run(['git', 'commit', '-qam', 'target change'], cwd=repo, check=True)
            commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            server.prompts = []
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            environment = dict(ODA_LLM_API_KEY='test', ODA_LLM_MODEL='mock',
                               ODA_LLM_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                               ODA_LLM_DISABLE_RESPONSES='1', ODA_KLEE_ROOT='/snap/klee/current/usr/local')
            try:
                with patch.dict(os.environ, environment):
                    report = experiment(root / 'run', 25, str(repo), commit,
                                        ['target.c', 'harness.c'], typed=True, compiled_c=True,
                                        state_aware_klee=KLEE, max_requests=1,
                                        generic_config={'max_pointer_bytes': 1} if limit else {})
                self.assertEqual(report['candidates'], ['target.c::adjust'])
                self.assertGreater(report['groups']['policy']['real_replays'], 0)
                self.assertEqual(report['groups']['policy']['invalid_replays'], 0)
                if limit:
                    self.assertEqual(server.prompts, [])
                    self.assertEqual(report['runtime_selection']['stub_uses'], 0)
                    return
                event, = report['events']
                self.assertTrue(event['adopted'], event.get('reason'))
                self.assertGreater(
                    report['runtime_selection']['stub_uses'], 0,
                    (root / 'run/selection-trace.jsonl').read_text()[-2000:] +
                    '\n' + (root / 'run/klee/policy.stderr').read_text(errors='replace')[-2000:])
                self.assertEqual(report['groups']['policy']['klee']['errors'], [])
                self.assertEqual(re.search(r'argument\[0\]\.object_id: (\d+)', event['context'])[1],
                                 re.search(r'argument\[1\]\.object_id: (\d+)', event['context'])[1])
                if nested:
                    if not nested_unresolved:
                        self.assertRegex(event['context'],
                                         r'argument\[0\]\.field\[0\]\.binding: object')
                    if nested_limit:
                        self.assertIn('nested_pointer_capture_complete: false', event['context'])
                        self.assertIn('argument[0].field[0].capture: limit_exceeded',
                                      event['context'])
                    elif nested_unresolved:
                        self.assertIn('nested_pointer_capture_complete: false', event['context'])
                        self.assertIn('argument[0].field[0].binding: unresolved',
                                      event['context'])
                    else:
                        self.assertIn('nested_pointer_capture_complete: true', event['context'])
                        self.assertRegex(event['context'],
                                         r'argument\[0\]\.field\[0\]\.byte\[0\]:')
                    if nested_alias:
                        self.assertEqual(
                            re.search(r'argument\[0\]\.object_id: (\d+)', event['context'])[1],
                            re.search(r'argument\[0\]\.field\[0\]\.object_id: (\d+)',
                                      event['context'])[1])
                    self.assertIn('field paths identify pointer', server.prompts[0])
                self.assertIn('Record', server.prompts[0])
                self.assertEqual(event['parent_argv'], report['groups']['policy']['klee']['command'])
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()

    def test_struct_pointer_and_alias_writes_in_live_state(self):
        self.run_struct_case()

    def test_nested_pointer_object_is_bound_in_live_state(self):
        self.run_struct_case(nested=True)

    def test_nested_pointer_alias_keeps_original_object_id(self):
        self.run_struct_case(nested=True, nested_alias=True)

    def test_oversized_nested_pointer_is_explicitly_incomplete(self):
        self.run_struct_case(nested=True, nested_limit=True)

    def test_ambiguous_nested_pointer_is_explicitly_incomplete(self):
        self.run_struct_case(nested=True, nested_unresolved=True)

    def test_oversized_struct_pointer_falls_back_without_request(self):
        self.run_struct_case(limit=True)
