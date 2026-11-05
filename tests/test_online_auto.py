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
from examples.online_summary.run_auto_batch import run_cases
from examples.online_summary.run_dynamic import (compile_experiment, loaded_compiled_sites,
                                                 workflow_diagnostics)
from examples.online_summary.typed_request import previous_variant_feedback
from oda_commit import copy_partial_checkout


class OnlineAutoTests(unittest.TestCase):
    def test_variant_feedback_carries_prior_preflight_reason(self):
        event_dir = self.root / 'events'
        event_dir.mkdir()
        (event_dir / 'site-2-variant-0.json').write_text(json.dumps(dict(
            attempts=[dict(reason='Stub bitcode contains an external or indirect call')],
            reason='Stub bitcode contains an external or indirect call')))
        self.assertEqual(previous_variant_feedback(event_dir, 2, 1),
                         ['Stub bitcode contains an external or indirect call'])

    def test_workflow_diagnostics_distinguish_request_load_and_coverage(self):
        coverage = dict(changed_lines_hit=1, changed_lines_total=3)
        groups = {name: dict(real_replays=2, coverage=coverage, censored=False)
                  for name in ('baseline', 'policy')}
        audit = [dict(reason='selected'), dict(reason='unsupported typed ABI')]
        comparison = dict(policy_only_changed_lines=[])
        report = workflow_diagnostics(audit, [dict(key='dependency')],
            [dict(site=0, decision='request')],
            [dict(site=0, adopted=True, attempts=[dict(accepted=True)])],
            [], groups, comparison)
        self.assertEqual(report['stage'], 'stub_not_loaded')
        self.assertEqual(report['counts']['repository_dependencies_scanned'], 2)
        self.assertEqual(report['counts']['model_accepted'], 1)
        self.assertEqual(report['counts']['stubs_loaded'], 0)
        self.assertEqual(report['site_activity'][0]['requests'], 1)
        self.assertEqual(report['site_activity'][0]['loaded'], 0)
        report = workflow_diagnostics(audit, [dict(key='dependency')],
            [dict(site=0, decision='request'), dict(site=0, decision='stub_used')],
            [dict(site=0, adopted=True, attempts=[dict(accepted=True)])],
            [0], groups, comparison)
        self.assertEqual(report['stage'], 'used_without_new_coverage')
        complete = {name: dict(real_replays=2, coverage=dict(
            changed_lines_hit=3, changed_lines_total=3), censored=False)
            for name in ('baseline', 'policy')}
        self.assertEqual(workflow_diagnostics([], [], [], [], [], complete,
                         comparison)['stage'], 'changed_region_covered')
        missing = {name: dict(real_replays=0, coverage=None, censored=True)
                   for name in ('baseline', 'policy')}
        self.assertEqual(workflow_diagnostics([], [], [], [], [], missing,
                         comparison)['stage'], 'replay_incomplete')
        errored = {name: dict(real_replays=1, coverage=coverage, censored=True,
                              klee=dict(errors=['test000001.solver.err']))
                   for name in ('baseline', 'policy')}
        diagnostic = workflow_diagnostics([], [], [], [], [], errored, comparison)
        self.assertEqual(diagnostic['stage'], 'klee_error')
        self.assertEqual(diagnostic['klee_errors']['baseline'], ['test000001.solver.err'])

    def test_batch_continues_after_rejected_harness(self):
        output = self.root / 'batch'
        cases = [dict(name=name, repo=str(self.root), commit='abc',
                      compile_commands=str(self.root / 'compile_commands.json'),
                      target_file='target.c', target=name) for name in ('first', 'second')]

        def execute(args):
            if args.target == 'first':
                harness = args.output.with_name(args.output.name + '.harness')
                harness.mkdir()
                (harness / 'state.json').write_text(json.dumps(dict(stage='failed', attempts=1)))
                raise RuntimeError('Automatic harness validation failed')
            return dict(groups={'baseline': dict(real_replays=1),
                                'policy': dict(real_replays=1)},
                        coverage_comparison={'changed_lines_delta': 0})

        with patch('examples.online_summary.run_auto_batch.run', side_effect=execute) as online:
            rows = run_cases(cases, output, Path('/tmp/klee'))
        self.assertEqual(online.call_count, 2)
        self.assertEqual([row['status'] for row in rows], ['harness_rejected', 'completed'])
        self.assertEqual(json.loads((output / 'summary.json').read_text())['cases'], rows)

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

    @unittest.skipUnless(shutil.which('clang-13') and shutil.which('opt-13') and
                         Path('/snap/klee/current/usr/local/lib').is_dir(),
                         'LLVM 13 and KLEE runtime required')
    def test_online_build_keeps_translation_unit_header_paths_separate(self):
        source = self.root / 'header-source'
        for directory in ('target', 'dependency', 'generated'):
            (source / directory).mkdir(parents=True)
        (source / 'target/config.h').write_text('#define TARGET_VALUE 1\n')
        (source / 'generated/config.h').write_text('#define DEPENDENCY_VALUE 2\n')
        (source / 'target/target.c').write_text(
            '#include "config.h"\nint process(void) { return TARGET_VALUE; }\n')
        (source / 'dependency/dependency.c').write_text(
            '#include "config.h"\nint helper(void) { return DEPENDENCY_VALUE; }\n')
        (source / 'harness.c').write_text('int process(void); int helper(void); '
                                          'int main(void) { return process() + helper(); }\n')
        output = self.root / 'header-result'
        output.mkdir()
        flags = {'target/target.c': ['-I' + str(source / 'target')],
                 'dependency/dependency.c': ['-I' + str(source / 'generated')],
                 'harness.c': []}
        build = compile_experiment(source, output,
                                   ['target/target.c', 'dependency/dependency.c', 'harness.c'],
                                   'harness.c', [], 'clang-13',
                                   Path('/snap/klee/current/usr/local'), [], [], typed=True,
                                   compiled_c=True, source_cflags=flags)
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

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                         ('clang-13', 'llvm-nm-13', 'llvm-link-13', 'opt-13')),
                         'LLVM 13 required')
    def test_constructor_in_direct_dependency_adds_its_own_source_closure(self):
        (self.repo / 'target.c').write_text(
            'int helper_read(void); int process(void) { return helper_read(); }\n')
        (self.repo / 'helper.c').write_text(
            'int helper_read(void) { return 1; }\n'
            'int suffix_check(void); int helper_alloc(void) { return suffix_check(); }\n')
        (self.repo / 'suffix.c').write_text('int suffix_check(void) { return 0; }\n')
        rows = json.loads(self.database.read_text())
        rows.append(dict(directory=str(self.repo), file=str(self.repo / 'suffix.c'),
                         arguments=['clang-13', '-Iinclude', '-DTESTING=1', '-std=c11',
                                    '-c', 'suffix.c', '-o', 'suffix.c.o']))
        self.database.write_text(json.dumps(rows))
        for name in ('target.c', 'helper.c', 'suffix.c'):
            subprocess.run(['clang-13', '-c', str(self.repo / name), '-o',
                            str(self.repo / (name + '.o'))], check=True, capture_output=True)
        entries = compilation_entries(self.database)
        self.assertEqual(source_closure(entries, self.repo, 'target.c', entry_symbol='process'),
                         ['target.c', 'helper.c'])
        self.assertEqual(source_closure(entries, self.repo, 'target.c', entry_symbol='process',
                                        include_entry_constructors=True),
                         ['target.c', 'helper.c', 'suffix.c'])
        base = {self.repo / 'target.c', self.repo / 'helper.c'}
        oversized = base | {self.repo / ('extra' + str(index) + '.c') for index in range(5)}
        with patch('examples.online_summary.run_auto.reachable_source_closure',
                   side_effect=[base, oversized]):
            self.assertEqual(source_closure(entries, self.repo, 'target.c',
                                            entry_symbol='process', include_entry_constructors=True),
                             ['target.c', 'helper.c'])

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                         ('clang-13', 'llvm-nm-13', 'llvm-link-13', 'opt-13')),
                         'LLVM 13 required')
    def test_constructor_in_target_file_adds_its_dependencies(self):
        (self.repo / 'target.c').write_text(
            'int setup_helper(void); int item_add(void) { return 1; } '
            'int item_new(void) { return setup_helper(); } '
            'void item_free(void) {}\n')
        (self.repo / 'helper.c').write_text('int setup_helper(void) { return 0; }\n')
        for name in ('target.c', 'helper.c'):
            subprocess.run(['clang-13', '-c', str(self.repo / name), '-o',
                            str(self.repo / (name + '.o'))], check=True, capture_output=True)
        entries = compilation_entries(self.database)
        self.assertEqual(source_closure(entries, self.repo, 'target.c',
                                        entry_symbol='item_add'), ['target.c'])
        self.assertEqual(source_closure(entries, self.repo, 'target.c',
                                        entry_symbol='item_add',
                                        include_entry_constructors=True),
                         ['target.c', 'helper.c'])

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                         ('clang-13', 'llvm-nm-13', 'llvm-link-13', 'opt-13')),
                         'LLVM 13 required')
    def test_libgit2_runtime_setup_dependencies_join_target_closure(self):
        sources = {
            'target.c': 'void *git__malloc(void); void git_error_set(void); '
                        'int process(void) { git_error_set(); return git__malloc() != 0; }\n',
            'src/util/alloc.c': 'int git_stdalloc_init_allocator(void); '
                                'void *git__malloc(void) { return 0; } '
                                'int git_allocator_global_init(void) { return git_stdalloc_init_allocator(); }\n',
            'src/util/errors.c': 'int git_runtime_shutdown_register(void); '
                                 'void git_error_set(void) {} '
                                 'int git_error_global_init(void) { return git_runtime_shutdown_register(); }\n',
            'src/util/runtime.c': 'int git_allocator_global_init(void); int git_error_global_init(void); '
                                  'int git_runtime_shutdown_register(void) { return 0; } '
                                  'int git_runtime_init(void) { return git_allocator_global_init() + git_error_global_init(); }\n',
            'src/util/allocators/stdalloc.c': 'int git_stdalloc_init_allocator(void) { return 0; }\n',
        }
        rows = []
        for name, content in sources.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            object_name = name.replace('/', '_') + '.o'
            subprocess.run(['clang-13', '-c', str(path), '-o', str(self.repo / object_name)],
                           check=True, capture_output=True)
            rows.append(dict(directory=str(self.repo), file=str(path),
                             arguments=['clang-13', '-std=c11', '-c', str(path), '-o', object_name]))
        self.database.write_text(json.dumps(rows))
        result = source_closure(compilation_entries(self.database), self.repo,
                                'target.c', entry_symbol='process',
                                include_entry_constructors=True)
        self.assertEqual(set(result), set(sources))

    def test_validated_harness_is_passed_to_online_runner(self):
        output = self.root / 'result'
        harness = output.with_name(output.name + '.harness')
        args = Namespace(output=output, repo=self.repo, commit=self.commit,
                         compile_commands=self.database, sources=['target.c', 'helper.c'],
                         target_file='target.c', target='process', ldflag=[], budget=180,
                         max_requests=2, klee=Path('/tmp/klee'), harness_max_attempts=5)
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
        self.assertEqual(builder.prepare.call_args.args[1],
                         {'harness_options': {'max_attempts': 5}})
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
                reuse_args = Namespace(**vars(args))
                reuse_args.output = self.root / 'full-auto-reuse'
                reuse_args.validated_harness = args.output.with_name(args.output.name + '.harness')
                reused = run(reuse_args)
            self.assertTrue(report['automatic_harness']['validated'])
            self.assertTrue(reused['automatic_harness']['reused'])
            self.assertGreater(reused['groups']['policy']['real_replays'], 0)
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
