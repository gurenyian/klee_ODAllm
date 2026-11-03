"""Generic online setup must use pinned build evidence and validated harnesses."""

from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from examples.online_summary.run_auto import (compile_flags, compilation_entries, run,
                                              source_closure)
from examples.online_summary.run_dynamic import compile_experiment, loaded_compiled_sites
from oda_commit import copy_partial_checkout


class OnlineAutoTests(unittest.TestCase):
    def test_compiled_adoption_requires_klee_load_evidence(self):
        events = [dict(site=2, variant=0, adopted=True),
                  dict(site=3, variant=1, adopted=True),
                  dict(site=4, variant=2, adopted=False)]
        adopted, rejected = loaded_compiled_sites(
            events, 'KLEE: online C stub loaded: oda_online_generated_1\n')
        self.assertEqual(adopted, [3])
        self.assertEqual(rejected, [2])

    def setUp(self):
        evidence = Path(__file__).resolve().parents[1] / 'evidence'
        evidence.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=evidence)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.repo / 'include').mkdir()
        (self.repo / 'target.c').write_text('int process(unsigned input) { return (int)input; }\n')
        (self.repo / 'helper.c').write_text('int helper(void) { return 1; }\n')
        self.database = self.root / 'compile_commands.json'
        self.database.write_text(json.dumps([
            dict(directory=str(self.repo), file=str(self.repo / name),
                 arguments=['clang-13', '-Iinclude', '-DTESTING=1', '-std=c11',
                            '-c', name, '-o', name + '.o'])
            for name in ('target.c', 'helper.c')]))
        for command in (['git', 'init', '-q'], ['git', 'config', 'user.name', 'Test'],
                        ['git', 'config', 'user.email', 'test@example.invalid'],
                        ['git', 'add', '.'], ['git', 'commit', '-qm', 'initial']):
            subprocess.run(command, cwd=self.repo, check=True, capture_output=True)
        self.commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.repo,
                                              text=True).strip()

    def test_partial_checkout_copies_only_tracked_files(self):
        subprocess.run(['git', 'config', 'remote.origin.promisor', 'true'],
                       cwd=self.repo, check=True, capture_output=True)
        generated = self.repo / 'build-static' / 'generated.h'
        generated.parent.mkdir()
        generated.write_text('#define GENERATED 1\n')
        checkout = self.root / 'partial-checkout'
        self.assertTrue(copy_partial_checkout(self.repo, checkout, self.commit))
        self.assertEqual(subprocess.check_output(['git', 'rev-parse', 'HEAD'],
                         cwd=checkout, text=True).strip(), self.commit)
        self.assertFalse((checkout / 'build-static').exists())
        self.assertTrue((checkout / 'target.c').is_file())
        self.assertEqual(subprocess.check_output(['git', 'status', '--porcelain'],
                         cwd=checkout, text=True).strip(), '')

    def test_flags_are_remapped_to_each_pinned_checkout(self):
        entries = compilation_entries(self.database)
        checkout = self.root / 'different-checkout'
        flags = compile_flags(entries, self.repo, checkout, ['target.c', 'helper.c'])
        self.assertEqual(flags, ['-I' + str(checkout / 'include'), '-DTESTING=1', '-std=c11'])

    def test_cmake_generated_headers_remain_at_built_checkout(self):
        generated = self.repo / 'build' / 'gen_headers'
        generated.mkdir(parents=True)
        (generated.parent / 'CMakeCache.txt').write_text('CMAKE_HOME_DIRECTORY=' + str(self.repo))
        (generated / 'git2_features.h').write_text('#define GIT2_FEATURES 1\n')
        rows = json.loads(self.database.read_text())
        rows[0]['arguments'].insert(1, '-Ibuild/gen_headers')
        self.database.write_text(json.dumps(rows))
        flags = compile_flags(compilation_entries(self.database), self.repo,
                              self.root / 'different-checkout', ['target.c'])
        self.assertIn('-I' + str(generated), flags)

    @unittest.skipUnless(shutil.which('clang-13') and shutil.which('opt-13') and
                         shutil.which('llvm-dis-13') and
                         Path('/snap/klee/current/usr/local/lib').is_dir(),
                         'LLVM 13 and KLEE runtime required')
    def test_online_build_prunes_unreachable_globals(self):
        source = self.root / 'prune-source'
        source.mkdir()
        (source / 'target.c').write_text(
            'extern int missing_allocator; int *dead = &missing_allocator; '
            'int process(unsigned input) { return (int)input; }\n')
        (source / 'harness.c').write_text(
            '#include "oda_harness.h"\nint process(unsigned); '
            'int main(void) { unsigned input = 1; return process(input); }\n')
        output = self.root / 'prune-result'
        output.mkdir()
        build = compile_experiment(source, output,
                                   ['target.c', 'harness.c'], 'harness.c', [], 'clang-13',
                                   Path('/snap/klee/current/usr/local'), [], [], typed=True,
                                   compiled_c=True)
        linked = subprocess.check_output(['llvm-dis-13', '-o', '-',
                                          str(build / 'baseline-linked.bc')], text=True)
        pruned = subprocess.check_output(['llvm-dis-13', '-o', '-',
                                          str(build / 'baseline.bc')], text=True)
        self.assertIn('missing_allocator', linked)
        self.assertNotIn('missing_allocator', pruned)
        self.assertTrue((build / 'native').is_file())

    def test_mismatched_translation_unit_flags_are_rejected(self):
        rows = json.loads(self.database.read_text())
        rows[1]['arguments'].insert(2, '-DOTHER=1')
        self.database.write_text(json.dumps(rows))
        with self.assertRaisesRegex(ValueError, 'differ'):
            compile_flags(compilation_entries(self.database), self.repo, self.root,
                          ['target.c', 'helper.c'])

    def test_unknown_semantic_flags_are_not_silently_dropped(self):
        rows = json.loads(self.database.read_text())
        rows[0]['arguments'].insert(1, '--target=x86_64-linux-gnu')
        self.database.write_text(json.dumps(rows))
        with self.assertRaisesRegex(ValueError, 'Unsupported compile command'):
            compile_flags(compilation_entries(self.database), self.repo, self.root,
                          ['target.c'])

    @unittest.skipUnless(shutil.which('clang-13') and shutil.which('llvm-nm-13'),
                         'Clang and LLVM nm required')
    def test_built_object_symbols_find_internal_source_closure(self):
        (self.repo / 'target.c').write_text('int helper(void); int process(void) { return helper(); }\n')
        for name in ('target.c', 'helper.c'):
            subprocess.run(['clang-13', '-c', str(self.repo / name), '-o',
                            str(self.repo / (name + '.o'))], check=True, capture_output=True)
        self.assertEqual(source_closure(compilation_entries(self.database), self.repo,
                                        'target.c'), ['target.c', 'helper.c'])

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                         ('clang-13', 'llvm-nm-13', 'llvm-link-13', 'opt-13')),
                         'LLVM 13 required')
    def test_target_closure_excludes_unreachable_functions_but_keeps_pointer_targets(self):
        (self.repo / 'target.c').write_text(
            'int helper(void); int unused(void) { return helper(); } '
            'int process(void) { return 1; }\n')
        def build():
            for name in ('target.c', 'helper.c'):
                subprocess.run(['clang-13', '-c', str(self.repo / name), '-o',
                                str(self.repo / (name + '.o'))], check=True, capture_output=True)
        build()
        entries = compilation_entries(self.database)
        self.assertEqual(source_closure(entries, self.repo, 'target.c', entry_symbol='process'),
                         ['target.c'])
        (self.repo / 'target.c').write_text(
            'int helper(void); int (*callback)(void) = helper; '
            'int process(void) { return callback(); }\n')
        build()
        self.assertEqual(source_closure(entries, self.repo, 'target.c', entry_symbol='process'),
                         ['target.c', 'helper.c'])

    def test_validated_harness_is_passed_to_online_runner(self):
        output = self.root / 'result'
        harness = output.with_name(output.name + '.harness')
        args = Namespace(output=output, repo=self.repo, commit=self.commit,
                         compile_commands=self.database, sources=['target.c', 'helper.c'],
                         target_file='target.c', target='process', ldflag=[], budget=180,
                         max_requests=2, klee=Path('/tmp/klee'))
        builder = unittest.mock.MagicMock()
        builder.out = harness
        builder.state = {'seconds': 12.5, 'validation': {'coverage': {
            'changed_lines_hit': 0, 'changed_lines_total': 2}}}
        builder.validate.return_value = 0
        def prepare(*_):
            harness.mkdir()
            (harness / 'harness.c').write_text('int main(void) { return 0; }\n')

        builder.prepare.side_effect = prepare
        report = {'groups': {'baseline': {'total_charged_seconds': 5},
                             'policy': {'total_charged_seconds': 7}}}
        def execute(*_, **__):
            output.mkdir()
            return report

        with patch('examples.online_summary.run_auto.HarnessBuilder', return_value=builder), \
             patch('examples.online_summary.generic_abi.require_runtime') as capability, \
             patch('examples.online_summary.run_auto.experiment', side_effect=execute) as online:
            result = run(args)
        self.assertEqual(result['automatic_harness']['probe_changed_lines_hit'], 0)
        self.assertEqual(result['automatic_harness']['probe_changed_lines_total'], 2)
        capability.assert_called_once_with(args.klee)
        self.assertEqual(online.call_args.kwargs['generic_config']['max_parameters'], 16)
        self.assertEqual(online.call_args.kwargs['harness_source'], harness / 'harness.c')
        self.assertEqual(online.call_args.kwargs['typed'], True)
        self.assertEqual(online.call_args.kwargs['compiled_c'], True)
        self.assertEqual(set(online.call_args.kwargs['source_cflags']),
                         {'target.c', 'helper.c', 'oda_generated_harness.c'})
        self.assertIn('-std=gnu11', online.call_args.kwargs['source_cflags'][
            'oda_generated_harness.c'])
        self.assertEqual(result['groups']['policy']['charged_with_shared_harness_seconds'], 19.5)
        self.assertTrue((output / 'report.json').is_file())

    @unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
    def test_changed_target_selection_uses_real_modified_lines(self):
        from examples.online_summary.run_auto import changed_targets

        (self.repo / 'target.c').write_text('int process(unsigned input) { return (int)input + 1; }\n')
        subprocess.run(['git', 'add', 'target.c'], cwd=self.repo, check=True)
        subprocess.run(['git', 'commit', '-qm', 'change function'], cwd=self.repo, check=True)
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.repo,
                                         text=True).strip()
        self.assertEqual(changed_targets(self.repo, commit, compilation_entries(self.database)),
                         [('target.c', 'process')])

    @unittest.skipUnless(shutil.which('clang-13') and shutil.which('llvm-nm-13') and
                         Path('/tmp/oda-klee-build/bin/klee').exists(),
                         'Patched KLEE and LLVM 13 required')
    def test_full_auto_pipeline_replays_real_code(self):
        from tests.test_online_typed_dynamic import SCALAR_STUB

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                prompt = request['messages'][-1]['content']
                self.server.prompts.append(prompt)
                if 'Generate a bounded C harness' in prompt:
                    candidate = dict(includes=['project.h'], setup_code='unsigned input; int result;',
                                     input_code='input = oda_input[0] & 15u;',
                                     call_code='result = process(input);',
                                     observation_code='oda_observe(&result, sizeof(result));',
                                     cleanup_code='', input_contract='Low four bits, bounded 0..15.',
                                     source_evidence=[dict(file='project.h',
                                                           quote='int process(unsigned input);',
                                                           reason='Target declaration')], unknowns=[])
                    content = json.dumps(candidate)
                else:
                    content = SCALAR_STUB
                response = dict(id='mock', object='chat.completion', created=0, model='mock',
                                choices=[dict(index=0, finish_reason='stop',
                                              message=dict(role='assistant', content=content))])
                encoded = json.dumps(response).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_):
                pass

        fixture = Path(__file__).resolve().parents[1] / 'examples/online_summary/stub_fixture'
        for name in ('target.c', 'dependency.c'):
            shutil.copyfile(fixture / name, self.repo / name)
        self.database.write_text(json.dumps([
            dict(directory=str(self.repo), file=str(self.repo / name),
                 arguments=['clang-13', '-I.', '-std=c11', '-c', name,
                            '-o', name + '.o'])
            for name in ('target.c', 'dependency.c')]))
        (self.repo / 'project.h').write_text('int process(unsigned input);\n')
        target = self.repo / 'target.c'
        target.write_text('#include "project.h"\n' + target.read_text())
        subprocess.run(['git', 'add', '.'], cwd=self.repo, check=True)
        subprocess.run(['git', 'commit', '-qm', 'parent'], cwd=self.repo, check=True)
        target.write_text(target.read_text().replace('output == 3', 'output == 2'))
        subprocess.run(['git', 'add', 'target.c'], cwd=self.repo, check=True)
        subprocess.run(['git', 'commit', '-qm', 'changed predicate'], cwd=self.repo, check=True)
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.repo,
                                         text=True).strip()
        for name in ('target.c', 'dependency.c'):
            subprocess.run(['clang-13', '-c', str(self.repo / name), '-o',
                            str(self.repo / (name + '.o'))], check=True, capture_output=True)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.prompts = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        args = Namespace(output=self.root / 'full-auto', repo=self.repo, commit=commit,
                         compile_commands=self.database, sources=None, target_file='target.c',
                         target='process', ldflag=[], budget=90, max_requests=2,
                         klee=Path('/tmp/oda-klee-build/bin/klee'))
        environment = dict(ODA_LLM_API_KEY='test', ODA_LLM_MODEL='mock',
                           ODA_LLM_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1',
                           ODA_LLM_DISABLE_RESPONSES='1')
        try:
            with patch.dict(os.environ, environment):
                report = run(args)
            self.assertTrue(report['automatic_harness']['validated'])
            self.assertGreater(report['runtime_selection']['stub_uses'], 0)
            self.assertGreater(report['groups']['policy']['real_replays'], 0)
            self.assertTrue(any('Generate a bounded C harness' in item
                                for item in server.prompts))
            self.assertTrue(any('Original dependency:' in item
                                for item in server.prompts))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
