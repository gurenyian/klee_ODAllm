"""Live KLEE check for an in-memory function-entry checkpoint."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.online_summary.checkpoint import CheckpointKleeRun

KLEE = os.environ.get('ODA_CHECKPOINT_KLEE_BIN')
KLEE_SOURCE = os.environ.get('ODA_CHECKPOINT_KLEE_SRC')


@unittest.skipUnless(KLEE and KLEE_SOURCE, 'checkpointed KLEE build required')
class EntryCheckpointTest(unittest.TestCase):
    def test_resume_restores_memory_aliases_and_prefix_constraints(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            for name, target in (('checkpoint_memory.c', 'policy.bc'),
                                 ('checkpoint_memory_replacement.c', 'replacement.bc')):
                subprocess.run(['clang-13', '-O0', '-g', '-emit-llvm',
                                '-Xclang', '-disable-O0-optnone', '-I',
                                str(Path(KLEE_SOURCE) / 'include'), '-c',
                                str(ROOT / 'tests/fixtures' / name), '-o', str(work / target)],
                               check=True)
            run = CheckpointKleeRun(work, work, KLEE, dict(os.environ), 'dependency', 5)
            try:
                first = run.start('direct-policy-1')
                second = run.resume(work / 'replacement.bc', 'direct-policy-2', 5)
            finally:
                code = run.stop()
            self.assertEqual(code, 0)
            self.assertTrue(first['errors'])
            self.assertEqual(second['errors'], [])
            self.assertGreater(second['tests'], 0)
            first_log = (work / 'klee/direct-policy-1.stderr').read_text()
            second_log = (work / 'klee/direct-policy-2.stderr').read_text()
            self.assertIn('ODA_PREFIX', first_log)
            self.assertNotIn('ODA_PREFIX', second_log)
            self.assertIn('ODA checkpoint loaded', second_log)

    def test_unreached_entry_finishes_without_a_saved_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            subprocess.run(['clang-13', '-O0', '-g', '-emit-llvm',
                            '-Xclang', '-disable-O0-optnone', '-I',
                            str(Path(KLEE_SOURCE) / 'include'), '-c',
                            str(ROOT / 'tests' / 'fixtures' / 'checkpoint_entry.c'),
                            '-o', str(work / 'policy.bc')], check=True)
            run = CheckpointKleeRun(work, work, KLEE, dict(os.environ),
                                    'never_called', 5)
            try:
                first = run.start('direct-policy-1')
            finally:
                exit_code = run.stop()
            self.assertEqual(exit_code, 0)
            self.assertEqual(first['checkpoint_count'], 0)

    def test_python_runner_archives_each_resumed_round(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            original = work / 'original.bc'
            replacement = work / 'replacement.bc'
            for source, target in (
                    ('checkpoint_entry.c', original),
                    ('checkpoint_replacement.c', replacement)):
                subprocess.run(['clang-13', '-O0', '-g', '-emit-llvm',
                                '-Xclang', '-disable-O0-optnone', '-I',
                                str(Path(KLEE_SOURCE) / 'include'), '-c',
                                str(ROOT / 'tests' / 'fixtures' / source),
                                '-o', str(target)], check=True)
            shutil.copyfile(original, work / 'policy.bc')
            run = CheckpointKleeRun(work, work, KLEE, dict(os.environ),
                                    'dependency', 5)
            try:
                first = run.start('direct-policy-1')
                shutil.copyfile(replacement, work / 'policy.bc')
                second = run.resume(work / 'policy.bc', 'direct-policy-2', 5)
            finally:
                exit_code = run.stop()
            self.assertEqual(exit_code, 0)
            self.assertEqual(first['checkpoint_count'], 1)
            self.assertEqual(second['checkpoint_round'], 2)
            self.assertEqual(second['checkpoint_storage'], 'in_process_execution_state')
            self.assertIn('ODA checkpoint loaded',
                          (work / 'klee' / 'direct-policy-2.stderr').read_text())
            self.assertIn('ODA_PREFIX',
                          (work / 'klee' / 'direct-policy-1.stderr').read_text())
            self.assertNotIn('ODA_PREFIX',
                             (work / 'klee' / 'direct-policy-2.stderr').read_text())

    def test_resume_uses_saved_symbolic_entry_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            original = work / 'original.bc'
            replacement = work / 'replacement.bc'
            for source, target in (
                    ('checkpoint_entry.c', original),
                    ('checkpoint_replacement.c', replacement)):
                subprocess.run(['clang-13', '-O0', '-g', '-emit-llvm',
                                '-Xclang', '-disable-O0-optnone', '-I',
                                str(Path(KLEE_SOURCE) / 'include'), '-c',
                                str(ROOT / 'tests' / 'fixtures' / source),
                                '-o', str(target)], check=True)
            handshake = work / 'handshake'
            handshake.mkdir()
            stderr_path = work / 'klee.stderr'
            with stderr_path.open('w') as stderr:
                process = subprocess.Popen([
                    KLEE, '--libc=klee', '--max-time=30s', '--max-solver-time=5s',
                    '--oda-checkpoint-function=dependency',
                    '--oda-checkpoint-dir=' + str(handshake),
                    '--oda-checkpoint-round-seconds=5',
                    '--output-dir=' + str(work / 'klee'), str(original),
                ], stdout=subprocess.DEVNULL, stderr=stderr)
                try:
                    self.wait_for(handshake / 'ready-1.txt', process, stderr_path)
                    (handshake / 'resume-2.txt').write_text(str(replacement) + '\n')
                    self.wait_for(handshake / 'ready-2.txt', process, stderr_path)
                    (handshake / 'resume-3.txt').write_text('STOP\n')
                    self.assertEqual(process.wait(timeout=10), 0)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)
            log = stderr_path.read_text(errors='replace')
            self.assertIn('ODA checkpoint saved state=', log)
            self.assertIn('ODA checkpoint resumed round 2 from 1 entry states', log)
            self.assertIn('ODA checkpoint loaded', log)
            self.assertEqual(log.count('ODA_PREFIX:'), 1, log)
            self.assertEqual(log.count('ODA_RESULT:'), 2, log)
            self.assertIn('checkpoints=1', (handshake / 'ready-1.txt').read_text())

    @staticmethod
    def wait_for(path, process, stderr_path):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if path.is_file():
                return
            if process.poll() is not None:
                raise AssertionError(stderr_path.read_text(errors='replace'))
            time.sleep(0.05)
        raise AssertionError('KLEE did not reach ' + str(path) + '\n' +
                             stderr_path.read_text(errors='replace'))


if __name__ == '__main__':
    unittest.main()
