"""Keep KLEE alive between direct-link rounds and resume saved call-entry states."""

import atexit
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time


class CheckpointKleeRun:
    def __init__(self, output, build, klee, environment, candidate, first_round_budget):
        self.output = output
        self.build = build
        self.klee = klee
        self.environment = environment
        self.candidate = candidate
        self.round_budget = first_round_budget
        self.handshake = output / 'klee' / 'checkpoint-control'
        self.live = output / 'klee' / 'checkpoint-live'
        self.stderr_path = output / 'klee' / 'checkpoint-live.stderr'
        self.stdout_path = output / 'klee' / 'checkpoint-live.stdout'
        self.process = None
        self.handles = []
        self.round = 0
        self.stderr_offset = 0
        self.query_offset = 0
        self.seen_tests = set()
        self.previous_group = None
        self.command = None

    @staticmethod
    def require_runtime(klee, live_entry=False):
        result = subprocess.run([str(klee), '--oda-checkpoint-function=__probe__',
                                 *(['--oda-checkpoint-pause-at-entry'] if live_entry else []),
                                 '--version'], capture_output=True, text=True)
        if result.returncode or 'Unknown command line argument' in result.stderr:
            raise ValueError('KLEE lacks the ODA ' + ('live entry' if live_entry else 'function-entry') + ' checkpoint patch')

    def start(self, group, live_entry=False):
        if self.process is not None:
            raise RuntimeError('KLEE checkpoint process already started')
        self.require_runtime(self.klee, live_entry=live_entry)
        self.handshake.mkdir(parents=True)
        self.command = [str(self.klee), '--libc=klee',
                        '--external-calls=concrete', '--external-call-warnings=all',
                        '--only-output-states-covering-new',
                        '--max-memory=2000', '--max-solver-time=10s',
                        '--emit-all-errors', '--write-kqueries',
                        '--stats-commit-after=1', '--istats-write-interval=1s',
                        '--use-query-log=all:kquery',
                        '--min-query-time-to-log=100ms',
                        '--log-timed-out-queries=true',
                        '--oda-checkpoint-function=' + self.candidate,
                        '--oda-checkpoint-dir=' + str(self.handshake),
                        '--oda-checkpoint-round-seconds=' +
                        str(max(1, self.round_budget)),
                        '--output-dir=' + str(self.live),
                        str(self.build / 'policy.bc')]
        if live_entry:
            self.command[1:1] = ['--oda-checkpoint-pause-at-entry', '--oda-online-generic-abi']
        self.handles = [self.stdout_path.open('w'), self.stderr_path.open('w')]
        started = time.time()
        self.process = subprocess.Popen(self.command, env=self.environment,
                                        stdout=self.handles[0], stderr=self.handles[1])
        atexit.register(self.stop)
        try:
            return self._finish_round(group, started)
        except Exception:
            self.abort()
            raise

    def resume(self, bitcode, group, round_budget):
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError('KLEE checkpoint process is not waiting for a repair')
        if not Path(bitcode).is_file():
            raise ValueError('Replacement bitcode is missing: ' + str(bitcode))
        started = time.time()
        self.round_budget = round_budget
        resume = self.handshake / ('resume-' + str(self.round + 1) + '.txt')
        temporary = resume.with_suffix('.tmp')
        temporary.write_text(
            str(Path(bitcode).resolve()) + '\n' + str(round_budget) + '\n',
            encoding='utf-8')
        temporary.replace(resume)
        try:
            return self._finish_round(group, started)
        except Exception:
            self.abort()
            raise

    def _finish_round(self, group, started):
        number = self.round + 1
        ready = self.handshake / ('ready-' + str(number) + '.txt')
        deadline = time.monotonic() + max(30, self.round_budget + 25)
        while not ready.is_file():
            if self.process.poll() is not None:
                raise RuntimeError('Checkpointed KLEE exited before round ' + str(number) +
                                   ': ' + self.stderr_path.read_text(errors='replace')[-1500:])
            if time.monotonic() >= deadline:
                raise TimeoutError('Checkpointed KLEE did not finish round ' + str(number))
            time.sleep(0.05)
        finished = time.time()
        self.round = number
        previous_group = self.previous_group
        status = dict(line.split('=', 1) for line in ready.read_text().splitlines()
                      if '=' in line)
        directory = self.output / 'klee' / group
        directory.mkdir()
        for path in self.live.glob('test*.*'):
            if path.name not in self.seen_tests:
                shutil.copy2(path, directory / path.name)
                self.seen_tests.add(path.name)
        stats = self.live / 'run.stats'
        if stats.is_file():
            with sqlite3.connect(stats) as source, \
                    sqlite3.connect(directory / 'run.stats') as target:
                source.backup(target)
        istats = self.live / 'run.istats'
        if istats.is_file():
            shutil.copy2(istats, directory / istats.name)
        query_log = self.live / 'all-queries.kquery'
        if query_log.is_file():
            with query_log.open('rb') as source, (directory / query_log.name).open('wb') as target:
                source.seek(self.query_offset)
                shutil.copyfileobj(source, target)
                self.query_offset = source.tell()
        with self.stderr_path.open('rb') as source:
            source.seek(self.stderr_offset)
            stderr = source.read().decode(errors='replace')
            self.stderr_offset = source.tell()
        (directory.parent / (group + '.stderr')).write_text(stderr, encoding='utf-8')
        (directory.parent / (group + '.stdout')).write_text('', encoding='utf-8')
        errors = sorted(path.name for path in directory.glob('*.err'))
        self.previous_group = group
        return dict(started=started, finished=finished, seconds=finished - started,
                    exit_code=0, errors=errors,
                    tests=len(list(directory.glob('*.ktest'))), command=self.command,
                    watchdog_timeout=False,
                    budget_exhausted=status.get('budget_exhausted') == '1',
                    checkpoint_count=int(status.get('checkpoints', '0')),
                    entry_paused=status.get('entry_paused') == '1',
                    process_id=self.process.pid,
                    retained_prefix_states=int(status.get('prefix_states', '0')),
                    checkpoint_round=number,
                    checkpoint_previous_group=previous_group,
                    checkpoint_storage='in_process_execution_state',
                    replacement_bitcode=(str(self.build / 'policy.bc') if number > 1 else None))

    def stop(self):
        if self.process is None:
            return 0
        if self.process.poll() is None:
            resume = self.handshake / ('resume-' + str(self.round + 1) + '.txt')
            temporary = resume.with_suffix('.tmp')
            temporary.write_text('STOP\n', encoding='utf-8')
            temporary.replace(resume)
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
                raise RuntimeError('Checkpointed KLEE did not stop')
        for handle in self.handles:
            handle.close()
        atexit.unregister(self.stop)
        return self.process.returncode

    def abort(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        for handle in self.handles:
            if not handle.closed:
                handle.close()
        atexit.unregister(self.stop)
