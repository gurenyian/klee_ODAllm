#!/usr/bin/env python3
import argparse
import csv
import json
import os
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coverage_counts import count_coverage, mapped_lines


HERE = Path(__file__).resolve().parent
KLEE = os.environ.get('BASELINE_KLEE', '/snap/bin/klee')
KLEE_ROOT = Path(os.environ.get('BASELINE_KLEE_ROOT', '/snap/klee/current/usr/local'))
METRICS = ('changed_lines', 'changed_branches', 'module_lines')
ZLIB_FILES = {'adler32.c', 'crc32.c', 'deflate.c', 'inflate.c', 'inffast.c',
              'inftrees.c', 'trees.c', 'compress.c', 'uncompr.c', 'zutil.c',
              'infback.c'}


def save_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def command(argv, log, timeout=120, cwd=None, env=None, check=True):
    argv = [str(arg) for arg in argv]
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with log.with_suffix('.stdout').open('wb') as stdout, log.with_suffix('.stderr').open('wb') as stderr:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stdout,
                                   stderr=stderr, start_new_session=True)
        killed = threading.Event()

        def kill_overdue_process():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            killed.set()

        watchdog = threading.Timer(timeout, kill_overdue_process)
        watchdog.start()
        try:
            process.wait()
            elapsed = time.monotonic() - started
        finally:
            watchdog.cancel()
            watchdog.join()
    result = {'argv': argv, 'cwd': str(cwd or Path.cwd()), 'seconds': elapsed,
              'exit_code': process.returncode, 'watchdog_timeout': killed.is_set()}
    save_json(log.with_suffix('.json'), result)
    if check and (killed.is_set() or process.returncode):
        raise RuntimeError(f'{log.name} failed (exit {process.returncode}); see {log}.stderr')
    return result


def git(repository, *args):
    return subprocess.check_output(['git', '-C', repository, *args])


def extract(repository, sha, source, logs):
    archive = source.parent / 'source.tar'
    command(['git', '--git-dir', repository / '.git', 'archive', '-o', archive, sha], logs / 'archive')
    source.mkdir()
    command(['tar', '-xf', archive, '-C', source], logs / 'extract')
    archive.unlink()


def build_entries(project, source, build, logs):
    if project == 'lz4':
        return [(path, source, ['-DXXH_NAMESPACE=LZ4_'])
                for path in sorted((source / 'lib').glob('*.c'))]
    options = ['-DCMAKE_C_COMPILER=clang-13', '-DCMAKE_BUILD_TYPE=Debug',
               '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON', '-DBUILD_SHARED_LIBS=OFF']
    if project == 'libgit2':
        options += ['-DBUILD_TESTS=OFF', '-DBUILD_CLI=OFF', '-DBUILD_EXAMPLES=OFF',
                    '-DUSE_SSH=OFF', '-DUSE_HTTPS=OFF', '-DUSE_AUTH_NTLM=OFF',
                    '-DUSE_BUNDLED_ZLIB=ON', '-DREGEX_BACKEND=builtin',
                    '-DUSE_THREADS=OFF', '-DTHREADSAFE=OFF']
    else:
        options += ['-DZLIB_BUILD_TESTING=OFF', '-DZLIB_BUILD_SHARED=OFF',
                    '-DZLIB_BUILD_STATIC=ON', '-DZLIB_BUILD_MINIZIP=OFF']
    command(['cmake', '-S', source, '-B', build, *options], logs / 'configure')
    entries = {}
    for entry in json.loads((build / 'compile_commands.json').read_text()):
        path = Path(entry['file']).resolve()
        if project == 'zlib' and path.name not in ZLIB_FILES:
            continue
        if path.suffix != '.c':
            continue
        args = shlex.split(entry['command'])[1:]
        args = args[:args.index('-o')] if '-o' in args else args[:args.index('-c')]
        args = [arg for arg in args if not arg.startswith('-O') and arg != '-Werror']
        entries.setdefault(path, (path, Path(entry['directory']), args))
    if not entries:
        raise RuntimeError('No compiler entries')
    return list(entries.values())


def build_program(case, source, work, logs):
    project = case['project']
    entries = build_entries(project, source, work / 'configure', logs)
    if case.get('harness'):
        harness_src = Path(case['harness'])
        if not harness_src.is_absolute():
            harness_src = HERE / harness_src
    else:
        harness_src = HERE / f'{project}.c'
    shutil.copyfile(harness_src, work / 'harness.c')
    shutil.copyfile(harness_src, logs.parent / 'harness.c')
    include = {'zlib': [source, work / 'configure'], 'lz4': [source / 'lib'],
               'libgit2': [work / 'configure' / 'include', source / 'include']}[project]
    harness_flags = [f'-I{directory}' for directory in include]
    if case.get('internal_headers'):
        harness_flags += [f'-I{source / "src/util"}', f'-I{source / "src/libgit2"}',
                          f'-I{work / "configure" / "src/util"}',
                          f'-I{work / "configure" / "gen_headers"}', '-DGIT_STATIC']
    harness_flags += [f'-I{KLEE_ROOT / "include"}', f'-DWORKLOAD={case["workload"]}']
    entries.append((work / 'harness.c', work, harness_flags))
    def compile_entry(item):
        index, (path, directory, args) = item
        common = ['clang-13', *args, '-O0', '-fno-builtin', '-c', path]
        bc, obj = work / f'{index}.bc', work / f'{index}.o'
        command([*common, '-g0', '-emit-llvm', '-Xclang', '-disable-O0-optnone', '-o', bc],
                logs / f'bc-{index}', cwd=directory)
        command([*common, '-g', '-ffunction-sections', '-fdata-sections', '-fprofile-instr-generate',
                 '-fcoverage-mapping', '-o', obj], logs / f'native-{index}', cwd=directory)
        return bc, obj

    with ThreadPoolExecutor(max_workers=4) as pool:
        bitcodes, objects = zip(*pool.map(compile_entry, enumerate(entries)))
    linked, program, native = (work / name for name in ('linked.bc', 'program.bc', 'replay'))
    command(['llvm-link-13', *bitcodes, '-o', linked], logs / 'llvm-link')
    command(['opt-13', '-internalize', '-internalize-public-api-list=main', '-globaldce',
             linked, '-o', program], logs / 'prune')
    library = KLEE_ROOT / 'lib'
    command(['clang-13', *objects, '-fprofile-instr-generate', '-Wl,--gc-sections',
             f'-L{library}', f'-Wl,-rpath,{library}', '-lkleeRuntest',
             '-pthread', '-ldl', '-lm', '-o', native], logs / 'native-link')
    return program, native


def module_file(project, path):
    if project == 'zlib':
        return path in ZLIB_FILES
    if project == 'lz4':
        return path.startswith('lib/') and path.endswith('.c')
    return path.startswith(('src/util/', 'src/libgit2/')) and path.endswith('.c')


def coverage(case, source, native, profiles, directory):
    merged = directory / 'coverage.profdata'
    profile_list = directory / 'profiles.txt'
    profile_list.write_text(''.join(f'{path}\n' for path in profiles))
    command(['llvm-profdata-13', 'merge', '-sparse', '-f', profile_list,
             '-o', merged], directory / 'merge', timeout=300)
    base = [native, f'-instr-profile={merged}']
    source_files = sorted(path for path in source.rglob('*.c')
                          if module_file(case['project'], path.relative_to(source).as_posix()))
    command(['llvm-cov-13', 'export', '--skip-expansions', '--skip-functions',
             '--num-threads=1', *base, *source_files], directory / 'export')
    data = json.loads((directory / 'export.stdout').read_text())
    totals = {metric: [0, 0] for metric in METRICS}
    audit = []
    for group in data['data']:
        for record in group['files']:
            filename = Path(record['filename']).resolve()
            if not filename.is_relative_to(source):
                continue
            relative = filename.relative_to(source).as_posix()
            if not module_file(case['project'], relative):
                continue
            changed = set(case['changes'].get(relative, []))
            file_lines = mapped_lines(record['segments'])
            totals['module_lines'][0] += sum(count > 0 for count in file_lines.values())
            totals['module_lines'][1] += len(file_lines)
            if not changed:
                continue
            log = directory / 'listings' / f'{len(audit):03d}'
            command(['llvm-cov-13', 'show', '--show-branches=count', *base, filename], log)
            listing = log.with_suffix('.stdout').read_text(errors='replace')
            counts = count_coverage(listing, record.get('branches', []), changed)
            if counts['module_lines'] != (sum(count > 0 for count in file_lines.values()), len(file_lines)):
                raise RuntimeError(f'Coverage line count mismatch for {relative}')
            for metric, (hit, total) in counts.items():
                if metric != 'module_lines':
                    totals[metric][0] += hit
                    totals[metric][1] += total
            audit.append({'file': relative, 'changed': sorted(changed), 'counts': counts,
                          'listing': str(log.relative_to(directory)) + '.stdout'})
    save_json(directory / 'coverage-audit.json', audit)
    if not totals['changed_lines'][1]:
        raise RuntimeError('No changed executable line in the coverage map')
    result = {}
    for metric, (hit, total) in totals.items():
        result.update({f'{metric}_hit': hit, f'{metric}_total': total,
                       f'{metric}_pct': 100 * hit / total if total else 'N/A'})
    return result


def execute_once(case, source, program, native, directory, seconds):
    output = program.parent / directory.name
    stats = command([KLEE, '--libc=uclibc', '--max-memory=2048',
                     f'--max-time={seconds}s', f'--output-dir={output}', program],
                    directory / 'klee-command', timeout=seconds + 180, cwd=program.parent, check=False)
    diagnostic = (directory / 'klee-command.stderr').read_text(errors='replace')
    if output.is_dir():
        archive_tmp = program.parent / f'{directory.name}-klee.tar.gz'
        with tarfile.open(archive_tmp, 'w:gz', compresslevel=1) as tf:
            tf.add(output, arcname='klee')
        shutil.copyfile(archive_tmp, directory / 'klee.tar.gz')
        archive_tmp.unlink()
    tests = sorted(output.glob('*.ktest'))
    errors = sorted(path.name for path in output.glob('*.err'))
    row = dict(klee_seconds=stats['seconds'], generated=len(tests), replayed=0,
               klee_errors=len(errors), status='failed')
    time_limited = bool(re.search(r'HaltTimer|max-time exceeded', diagnostic, re.I))
    memory_limited = bool(re.search(r'memory cap|over memory limit', diagnostic, re.I))
    if stats['watchdog_timeout'] or stats['exit_code'] or not tests:
        return dict(row, reason='klee_process_failure_or_no_tests')
    if re.search(r'external calls? disallowed|failed external call|external call with symbolic argument', diagnostic, re.I):
        return dict(row, reason='unsupported_external_call')

    replay_started = time.monotonic()
    replay_dir = program.parent / f'{directory.name}-replay'
    replay_dir.mkdir()
    base_env = dict(os.environ)
    base_env.pop('KLEE_RANDOM', None)
    base_env.pop('KLEE_RUN_TEST_ERRORS_NON_FATAL', None)

    def replay_one(item):
        index, test = item
        profile = replay_dir / f'{index}.profraw'
        env = dict(base_env, KTEST_FILE=str(test), LLVM_PROFILE_FILE=str(profile))
        try:
            proc = subprocess.run([str(native)], env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=3)
            stderr = proc.stderr.decode('utf-8', errors='replace')
            ok = (proc.returncode == 0 and profile.is_file() and not re.search(
                r'KLEE_RUN_TEST_ERROR|KLEE-RUNTIME:.*(?:error|cannot|unable)', stderr, re.I))
            return (profile if ok else None,
                    None if ok else {'index': index, 'test': test.name,
                                     'exit_code': proc.returncode, 'stderr': stderr[:500]})
        except subprocess.TimeoutExpired:
            return (None, {'index': index, 'test': test.name, 'exit_code': -9, 'stderr': 'timeout'})

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(replay_one, enumerate(tests)))
    profiles = [p for p, _ in results if p is not None]
    failures = [f for _, f in results if f is not None]
    row.update(replayed=len(profiles), replay_seconds=time.monotonic() - replay_started)
    if failures:
        save_json(directory / 'replay-failures.json', failures[:50])
    try:
        if len(profiles) != len(tests):
            return dict(row, reason='incomplete_native_replay')
        try:
            row.update(coverage(case, source, native, profiles, directory))
        except (OSError, ValueError, RuntimeError) as error:
            return dict(row, reason=str(error))
        limits = ','.join(limit for limit, reached in (('time', time_limited), ('memory', memory_limited))
                          if reached)
        return dict(row, status='budget_exhausted' if limits else 'finished', reason=limits)
    finally:
        shutil.rmtree(replay_dir, ignore_errors=True)
        shutil.rmtree(output, ignore_errors=True)


def report(output, rows, selected):
    keys = ['project', 'sha', 'workload', 'repeat', 'status', 'reason',
            'build_seconds', 'klee_seconds', 'replay_seconds', 'generated', 'replayed', 'klee_errors']
    keys += [f'{metric}_{field}' for metric in METRICS for field in ('hit', 'total', 'pct')]
    with (output / 'runs.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)
    summary = []
    for project, shas in selected.items():
        for sha in shas:
            matching = [row for row in rows if row['sha'] == sha and row['status'] != 'failed']
            item = {'project': project, 'sha': sha, 'valid_repeats': len(matching)}
            for field in ('klee_seconds', *(f'{metric}_pct' for metric in METRICS)):
                values = [row[field] for row in matching if isinstance(row.get(field), (int, float))]
                item[field] = {'median': statistics.median(values), 'min': min(values),
                               'max': max(values)} if values else 'N/A'
            summary.append(item)
    save_json(output / 'summary.json', summary)
    with (output / 'summary.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        fields = ('klee_seconds', *(f'{metric}_pct' for metric in METRICS))
        writer.writerow(['project', 'sha', 'valid_repeats',
                         *(f'{field}_{stat}' for field in fields for stat in ('median', 'min', 'max'))])
        for item in summary:
            writer.writerow([item['project'], item['sha'], item['valid_repeats'],
                             *(item[field][stat] if isinstance(item[field], dict) else 'N/A'
                               for field in fields for stat in ('median', 'min', 'max'))])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--sources', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--seconds', type=int, default=120)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--per-project', type=int, default=10)
    parser.add_argument('--project', action='append', default=None)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(args.manifest, output / 'manifest.json')
    reproducibility = output / 'implementation'
    reproducibility.mkdir()
    for filename in ('baseline.py', 'coverage_counts.py', 'author_commit_harnesses.py', 'zlib.c', 'lz4.c', 'libgit2.c'):
        shutil.copyfile(HERE / filename, reproducibility / filename)
    manifest = json.loads(args.manifest.read_text(encoding='utf-8-sig'))
    for name, argv in [('klee', [KLEE, '--version']), ('clang', ['clang-13', '--version']),
                       ('cov', ['llvm-cov-13', '--version']), ('system', ['uname', '-a'])]:
        command(argv, output / 'environment' / name)
    save_json(output / 'settings.json', {'seconds': args.seconds, 'repeats': args.repeats,
                                        'per_project': args.per_project})
    rows, selected = [], {}
    for project, project_manifest in manifest['projects'].items():
        if args.project and project not in args.project:
            continue
        selected[project] = []
        for case in project_manifest['cases']:
            if len(selected[project]) >= args.per_project:
                break
            case = dict(case, project=project)
            sha = case['sha']
            case_output = output / project / sha
            case_output.mkdir(parents=True)
            identity = {key: case[key] for key in ('project', 'sha', 'workload')}
            batch = []
            print(f'{project} {sha[:12]} {case["workload"]}', flush=True)
            work_root = '/var/snap/klee/common' if KLEE == '/snap/bin/klee' else None
            with tempfile.TemporaryDirectory(prefix='klee-baseline-', dir=work_root) as temp:
                work = Path(temp)
                source = work / 'source'
                started = time.monotonic()
                try:
                    extract(args.sources.resolve() / project, sha, source, case_output / 'build')
                    program, native = build_program(case, source, work, case_output / 'build')
                except (OSError, RuntimeError, ValueError) as error:
                    batch.append(dict(identity, repeat=0, status='failed', reason=str(error),
                                      build_seconds=time.monotonic() - started))
                else:
                    build_seconds = time.monotonic() - started
                    for repeat in range(1, args.repeats + 1):
                        row = execute_once(case, source, program, native,
                                           case_output / f'run-{repeat}', args.seconds)
                        batch.append(dict(identity, repeat=repeat, build_seconds=build_seconds, **row))
                        save_json(case_output / f'run-{repeat}' / 'result.json', batch[-1])
                        print(f'  {repeat}: {row["status"]} {row["reason"]}', flush=True)
            save_json(case_output / 'results.json', batch)
            if len(batch) == args.repeats and all(row['status'] != 'failed' for row in batch):
                selected[project].append(sha)
            rows.extend(batch)
            report(output, rows, selected)
    return 0 if all(len(shas) == args.per_project for shas in selected.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
