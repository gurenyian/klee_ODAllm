"""Portable entrypoint contracts and redundant-build regression checks."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from run_offline import offline_parser
from examples.online_summary.run_auto import run, build_parser, offline_execution_mode, offline_tool_version
from examples.online_summary.run_dynamic import compile_experiment, offline_environment
from examples.online_summary.run_auto_batch import run_cases
from tools.doctor import inspect_environment


class PortableOfflineTests(unittest.TestCase):
    def test_common_klee_options_override_singleton_defaults_once(self):
        from examples.online_summary.run import execute_klee
        with tempfile.TemporaryDirectory() as temporary,patch('examples.online_summary.run.subprocess.run',
                return_value=SimpleNamespace(stdout='',stderr='',returncode=0)) as run_process:
            root=Path(temporary)
            result=execute_klee(root,root,'baseline',300,'klee',{},
                extra_args=('--libc=uclibc','--max-tests=0','--max-solver-time=10s'))
            command=run_process.call_args.args[0]
            self.assertEqual([x for x in command if x.startswith('--libc=')],['--libc=uclibc'])
            self.assertEqual([x for x in command if x.startswith('--max-tests=')],['--max-tests=0'])
            self.assertIn('--max-time=300s',command)
            self.assertEqual(command,result['command'])

    def arguments(self, *extra):
        return offline_parser().parse_args([
            '--repo', '/repo', '--commit', 'HEAD', '--compile-commands', '/build/commands.json',
            '--output', '/new-run', *extra])

    def test_public_entrypoints_default_to_offline_restart(self):
        args = self.arguments()
        self.assertTrue(args.offline_direct_link)
        self.assertFalse(args.offline_checkpoint_entry)
        self.assertFalse(args.live_entry_summary)
        self.assertEqual(args.offline_rounds, 3)
        self.assertFalse(self.arguments('--restart-from-entry').offline_checkpoint_entry)
        shared = build_parser().parse_args(['--repo', '/repo', '--commit', 'HEAD',
            '--compile-commands', '/build/commands.json', '--output', '/new-run'])
        self.assertEqual(offline_execution_mode(shared), offline_execution_mode(args))
        self.assertEqual(offline_execution_mode(args)['summary_representation'],'llm_generated_same_signature_c')
        mode = offline_execution_mode(args)
        self.assertEqual(mode['protocol_version'],'offline-direct-c-guard-fallback-ktest-v8')
        self.assertEqual(mode['summary_domain'],'guarded_original_fallback')
        self.assertEqual(mode['unmodeled_inputs'],'original_body')

    def test_forbidden_modes_fail_before_harness_repository_or_runtime_access(self):
        for option in ('--live-entry-summary', '--offline-checkpoint-entry'):
            with self.subTest(option=option), \
                 patch('examples.online_summary.checkpoint.CheckpointKleeRun.require_runtime') as runtime, \
                 patch('examples.online_summary.run_auto.HarnessBuilder') as harness, \
                 patch('examples.online_summary.run_auto.subprocess.run') as command:
                with self.assertRaisesRegex(ValueError, 'disabled'):
                    run(self.arguments(option))
                harness.assert_not_called()
                command.assert_not_called()
                runtime.assert_not_called()

    def test_version_records_actual_source_hashes(self):
        import hashlib
        result = offline_tool_version()
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(result['files_sha256']['run_offline.py'],
                         hashlib.sha256((root/'run_offline.py').read_bytes()).hexdigest())
        self.assertEqual(len(result['fingerprint']), 64)

    def test_offline_child_environment_excludes_stale_online_hooks(self):
        env = dict(ODA_ONLINE_GENERIC_ABI='1', ODA_ONLINE_REQUEST='/old/request.py',
                   LD_PRELOAD='/old/hook.so', ODA_ENTRY_CONTEXT_DIR='/old/captures',
                   ODA_LLM_MODEL='configured-model', PATH='/bin')
        self.assertEqual(offline_environment(env),
                         dict(ODA_LLM_MODEL='configured-model', PATH='/bin'))
        self.assertIn('ODA_ONLINE_GENERIC_ABI', env)

    def test_direct_link_does_not_build_unused_online_hook_or_initial_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch('examples.online_summary.run_dynamic.command') as command, \
                 patch('examples.online_summary.run_dynamic.instrument') as instrument:
                compile_experiment(root, root, ['target.c', 'harness.c'], 'harness.c', [],
                                   'clang-13', root, [], [], typed=True, direct_link=True)
            commands = [[str(arg) for arg in call.args[0]] for call in command.call_args_list]
            self.assertTrue(any('llvm-link-13' == row[0] for row in commands))
            self.assertFalse(any('dynamic_hook.c' in ' '.join(row) for row in commands))
            self.assertFalse(any('policy-' in ' '.join(row) for row in commands))
            instrument.assert_not_called()

    def test_doctor_reports_missing_binary_and_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = inspect_environment(str(Path(temporary) / 'missing-klee'), temporary)
            self.assertFalse(result['ok'])
            checks = {row['name']: row['ok'] for row in result['checks']}
            self.assertFalse(checks['klee'])
            self.assertFalse(checks['native-replay-library'])

    def test_batch_defaults_match_offline_entrypoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            case = dict(name='case', repo='/repo', commit='HEAD',
                        compile_commands='/build/commands.json',
                        focus_candidate='dependency.c::f')
            with patch('examples.online_summary.run_auto_batch.run', return_value={}) as run_case:
                run_cases([case], Path(temporary) / 'batch', '/klee')
            args = run_case.call_args.args[0]
            self.assertTrue(args.offline_direct_link)
            self.assertFalse(args.offline_checkpoint_entry)
            self.assertFalse(args.live_entry_summary)
            self.assertEqual(args.offline_rounds, 3)
            self.assertIsNone(args.max_requests)
            self.assertEqual(args.focus_candidate, 'dependency.c::f')

    def test_batch_rejects_conflicting_later_case_before_any_execution_or_output(self):
        for setting in (dict(live_entry_summary=True), dict(offline_checkpoint_entry=True),
                        dict(offline_direct_link=False), dict(offline_rounds=0),
                        dict(live_entry_summary='false'), dict(abi_config='online.json')):
            with self.subTest(setting=setting), tempfile.TemporaryDirectory() as temporary:
                case = dict(name='good', repo='/repo', commit='HEAD',
                            compile_commands='/build/commands.json')
                output = Path(temporary)/'batch'
                with patch('examples.online_summary.run_auto_batch.run') as run_case:
                    with self.assertRaises(ValueError):
                        run_cases([case, dict(case, name='bad', **setting)], output, '/klee')
                    run_case.assert_not_called()
                    self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
