"""Run a bounded same-process KLEE/LLM trigger feasibility experiment on Linux."""
import argparse
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from oda_commit import Runner, changed_lines, default_config, save


EXAMPLE = Path(__file__).resolve().parent


def command(arguments, cwd=None, env=None, timeout=120):
    return subprocess.run([str(argument) for argument in arguments], cwd=cwd, env=env,
                          text=True, capture_output=True, timeout=timeout, check=True)


def create_commit(source):
    source.mkdir()
    for name in ('target.c', 'dependency.c', 'harness.c'):
        shutil.copyfile(EXAMPLE / name, source / name)
    target = source / 'target.c'
    updated = target.read_text(encoding='utf-8')
    original = updated.replace('score == 4', 'score == 3')
    if original == updated:
        raise ValueError('Target fixture has no changed condition')
    target.write_text(original, encoding='utf-8')
    command(['git', 'init', '-q'], cwd=source)
    command(['git', 'config', 'user.name', 'ODA online demo'], cwd=source)
    command(['git', 'config', 'user.email', 'oda-online@example.invalid'], cwd=source)
    command(['git', 'add', '.'], cwd=source)
    command(['git', 'commit', '-qm', 'Initial classification'], cwd=source)
    target.write_text(updated, encoding='utf-8')
    command(['git', 'add', 'target.c'], cwd=source)
    command(['git', 'commit', '-qm', 'Change target boundary'], cwd=source)
    return command(['git', 'rev-parse', 'HEAD'], cwd=source).stdout.strip()


def build(source, output, clang, klee_root):
    build_dir = output / 'build'
    build_dir.mkdir()
    include = ['-I' + str(ROOT / 'include'), '-I' + str(Path(klee_root) / 'include')]
    for group in ('baseline', 'policy'):
        objects = []
        for name in ('target', 'dependency', 'harness'):
            object_path = build_dir / (group + '-' + name + '.bc')
            command([clang, '-std=c11', '-O0', '-g', '-emit-llvm', '-Xclang', '-disable-O0-optnone',
                     *include, *(['-DODA_POLICY'] if group == 'policy' else []),
                     '-c', source / (name + '.c'), '-o', object_path])
            objects.append(object_path)
        command(['llvm-link-13', *objects, '-o', build_dir / (group + '.bc')])
    command([clang, '-std=c11', '-O0', '-g', '-DODA_NATIVE', '-fprofile-instr-generate',
             '-fcoverage-mapping', *include, source / 'target.c', source / 'dependency.c',
             source / 'harness.c', '-L' + str(Path(klee_root) / 'lib'),
             '-Wl,-rpath,' + str(Path(klee_root) / 'lib'), '-lkleeRuntest',
             '-o', build_dir / 'native'])
    command([clang, '-std=c11', '-O0', '-DODA_REFERENCE', source / 'dependency.c',
             '-o', build_dir / 'reference'])
    command([clang, '-std=c11', '-O2', '-shared', '-fPIC', EXAMPLE / 'host_hook.c',
             '-o', build_dir / 'host_hook.so'])
    return build_dir


def execute_klee(output, build_dir, group, budget, klee, environment, bitcode_group=None,
                 extra_args=(), record_test_times=False):
    destination = output / 'klee' / group
    destination.parent.mkdir(exist_ok=True)
    started = time.time()
    monotonic_started = time.monotonic()
    arguments = [klee, '--libc=klee', '--external-calls=concrete',
                 '--external-call-warnings=all', '--silent-klee-assume',
                 '--only-output-states-covering-new', '--max-time=' + str(budget) + 's',
                 '--max-memory=2000', '--max-solver-time=10s',
                 '--max-tests=64', *extra_args, '--output-dir=' + str(destination),
                 str(build_dir / ((bitcode_group or group) + '.bc'))]
    # An explicit option overrides its default once; LLVM rejects duplicate
    # singleton options such as --libc. The final command is retained verbatim.
    overrides={arg.split('=',1)[0] for arg in extra_args if arg.startswith('--')}
    if overrides:
        default_count=len(arguments)-len(extra_args)-2
        arguments=[arg for index,arg in enumerate(arguments)
                   if index>=default_count or arg.split('=',1)[0] not in overrides]
    if environment.get('ODA_ONLINE_GENERIC_ABI') == '1':
        arguments.insert(1, '--oda-online-generic-abi')
    if record_test_times:
        seen = {}
        trace_events, trace_offset, trace_pending = [], 0, ''
        stdout_path = destination.parent / (group + '.stdout')
        stderr_path = destination.parent / (group + '.stderr')
        with stdout_path.open('w') as out, stderr_path.open('w') as err:
            process = subprocess.Popen(arguments, env=environment, stdout=out, stderr=err)
            watchdog_timeout = False
            while True:
                elapsed = time.monotonic() - monotonic_started
                for path in destination.glob('*.ktest'):
                    if path.name not in seen and path.stat().st_size > 0:
                        seen[path.name] = elapsed
                try:
                    with stderr_path.open(errors='replace') as trace:
                        trace.seek(trace_offset)
                        chunk = trace.read()
                        next_offset = trace.tell()
                except OSError as exc:
                    # WSL/DrvFS can briefly report ENODATA while KLEE appends.
                    # Retry the same offset on the next poll; keep the watchdog.
                    if exc.errno not in (errno.EAGAIN, getattr(errno, 'ENODATA', 61)):
                        raise
                else:
                    trace_pending += chunk
                    trace_offset = next_offset
                lines = trace_pending.split('\n')
                trace_pending = lines.pop()
                trace_events.extend(dict(observed_seconds=elapsed, event=line)
                    for line in lines if line.startswith('ODA_TRACE_STATE ') and
                    (' target_enter ' in line or ' target_exit ' in line or ' scenario ' in line))
                if process.poll() is not None: break
                if elapsed > budget + 10:
                    watchdog_timeout = True
                    process.kill()
                    process.wait()
                else:
                    time.sleep(0.1)
            return_code = process.returncode
        stdout, stderr = stdout_path.read_text(errors='replace'), stderr_path.read_text(errors='replace')
        (destination.parent / (group + '.test-times.json')).write_text(json.dumps(dict(
            clock='monotonic since launch', polling_interval_seconds=0.1,
            tests=seen), indent=2))
        (destination.parent / (group + '.trace-times.json')).write_text(json.dumps(dict(
            clock='monotonic since process launch; log-observation upper bounds',
            polling_interval_seconds=0.1, events=trace_events), indent=2))
    else:
        try:
            result = subprocess.run(arguments, env=environment, text=True, capture_output=True,
                                    timeout=budget + 10)
            stdout, stderr, return_code = result.stdout, result.stderr, result.returncode
            watchdog_timeout = False
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode(errors='replace') if isinstance(exc.stdout, bytes) else exc.stdout or ''
            stderr = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr or ''
            return_code = -1
            watchdog_timeout = True
    finished = time.time()
    (destination.parent / (group + '.stdout')).write_text(stdout, encoding='utf-8')
    (destination.parent / (group + '.stderr')).write_text(stderr, encoding='utf-8')
    errors = sorted(path.name for path in destination.glob('*.err'))
    return dict(started=started, finished=finished, seconds=time.monotonic() - monotonic_started,
                wall_clock_seconds=finished-started, elapsed_clock='monotonic',
                exit_code=return_code, errors=errors,
                tests=len(list(destination.glob('*.ktest'))), command=arguments,
                watchdog_timeout=watchdog_timeout,
                budget_exhausted=watchdog_timeout or 'HaltTimer' in stderr or
                'max-time exceeded' in stderr or 'halting execution' in stderr.lower())


def experiment(output, budget):
    if output.exists():
        raise ValueError('Use a new output directory')
    output.mkdir(parents=True)
    source = output / 'source'
    commit = create_commit(source)
    clang = os.environ.get('ODA_CLANG', 'clang-13')
    klee_root = os.environ.get('ODA_KLEE_ROOT', '/snap/klee/current/usr/local')
    build_dir = build(source, output, clang, klee_root)
    environment = dict(os.environ)
    environment.pop('LD_PRELOAD', None)
    klee_root = Path(klee_root)
    snap_libraries = klee_root.parent / 'lib/x86_64-linux-gnu'
    if snap_libraries.is_dir():
        current_libraries = environment.get('LD_LIBRARY_PATH')
        environment['LD_LIBRARY_PATH'] = str(snap_libraries) + (
            os.pathsep + current_libraries if current_libraries else '')
    klee = os.environ.get('ODA_KLEE_BIN', str(klee_root / 'bin/klee'))
    baseline = execute_klee(output, build_dir, 'baseline', budget,
                            klee, environment)
    policy_environment = dict(environment, LD_PRELOAD=str(build_dir / 'host_hook.so'),
                              ODA_ONLINE_REQUEST=str(EXAMPLE / 'request.py'),
                              ODA_ONLINE_DEPENDENCY=str(source / 'dependency.c'),
                              ODA_ONLINE_REFERENCE=str(build_dir / 'reference'),
                              ODA_ONLINE_EVENT=str(output / 'request.json'),
                              ODA_ONLINE_TIMEOUT_MS=str(min(60000, budget * 1000)))
    policy = execute_klee(output, build_dir, 'policy', budget,
                          klee, policy_environment)
    event_path = output / 'request.json'
    event = json.loads(event_path.read_text(encoding='utf-8')) if event_path.exists() else None
    policy_bitcode = str(build_dir / 'policy.bc')
    if (not event or not policy['started'] <= event['trigger_time'] <= policy['finished']
            or policy_bitcode not in event['parent_argv']
            or 'calling external: oda_online_mask(' not in
            (output / 'klee/policy.stderr').read_text(encoding='utf-8')):
        raise RuntimeError('KLEE did not reach and invoke the live summary hook; inspect klee/policy.stderr')

    target_lines = (source / 'target.c').read_text(encoding='utf-8').splitlines()
    first_line = next(index for index, line in enumerate(target_lines, 1) if line.startswith('int process('))
    patch = command(['git', 'diff', '--unified=0', 'HEAD^', 'HEAD', '--', 'target.c'], cwd=source).stdout
    runner = Runner(output)
    runner.state = dict(config=default_config(dict(target='process', replay_timeout=3)),
                        target_key='target.c::process',
                        functions=[dict(key='target.c::process', file='target.c',
                                        first_line=first_line, last_line=len(target_lines))],
                        changes={'target.c': changed_lines(patch)})
    groups = {}
    for name, execution in (('baseline', baseline), ('policy', policy)):
        if execution['exit_code'] or execution['errors'] or not execution['tests']:
            raise RuntimeError(name + ' KLEE failed; inspect klee/' + name + '.stderr')
        tests = runner.tests(dict(directory=str(output / 'klee' / name)))
        replay = runner.replay(build_dir / 'native', tests, name)
        if not replay or not all(row['valid'] for row in replay):
            raise RuntimeError(name + ' real native replay failed')
        replay_seconds = sum(row['seconds'] for row in replay)
        groups[name] = dict(klee=execution, real_replays=len(replay),
                            replay_seconds=replay_seconds,
                            total_charged_seconds=execution['seconds'] + replay_seconds,
                            coverage=runner.coverage(build_dir / 'native', name))
    report = dict(status='passed' if event['validated'] else 'fallback',
                  commit=commit, target='target.c::process', budget_seconds=budget,
                  online_trigger=event, groups=groups,
                  limitations=['16-input exhaustive toy summary only',
                               'the hook receives a constant site context, not KLEE path constraints',
                               'feasibility experiment; coverage improvement is not assumed'])
    save(output / 'report.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--budget', type=int, default=90)
    args = parser.parse_args()
    parser.error('Historical online experiment CLI is disabled. Use run_offline.py; '
                 'online mode requires a separately confirmed mode change.')
    if os.name == 'nt':
        parser.error('Run on Linux/WSL with Clang 13 and KLEE')
    if args.budget < 30:
        parser.error('Budget must be at least 30 seconds')
    try:
        result = experiment(args.output.resolve(), args.budget)
    except Exception as exc:
        args.output.mkdir(parents=True, exist_ok=True)
        save(args.output / 'failure.json', dict(type=type(exc).__name__, reason=str(exc)))
        print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(dict(status=result['status'], online_trigger=result['online_trigger'],
                          coverage={name: row['coverage'] for name, row in result['groups'].items()}),
                     indent=2))
