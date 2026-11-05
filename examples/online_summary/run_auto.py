"""Build a commit-bound online experiment from repository build evidence."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness_auto import HarnessBuilder, verify_generation
from oda_commit import changed_lines, extract_functions, load, save
from examples.online_summary.run_dynamic import experiment


def compilation_entries(database):
    rows = json.loads(Path(database).read_text(encoding='utf-8'))
    entries = {}
    for row in rows:
        directory = Path(row['directory']).resolve()
        source = (directory / row['file']).resolve()
        arguments = row.get('arguments') or shlex.split(row['command'])
        if source in entries:
            raise ValueError('Ambiguous compile commands for ' + str(source))
        entries[source] = (directory, arguments)
    return entries


def source_closure(entries, repository, target_file, maximum=128, entry_symbol=None,
                   include_entry_constructors=False):
    repository = Path(repository).resolve()
    symbols = {}
    providers = {}
    for source, (directory, arguments) in entries.items():
        if not source.is_relative_to(repository) or source.suffix != '.c':
            continue
        if '-o' not in arguments or arguments.index('-o') + 1 >= len(arguments):
            raise ValueError('Compile command has no object output: ' + str(source))
        object_path = (directory / arguments[arguments.index('-o') + 1]).resolve()
        if not object_path.is_file():
            raise ValueError('Build object missing; supply --sources or build first: ' + str(object_path))
        if object_path.stat().st_mtime < source.stat().st_mtime:
            raise ValueError('Build object older than source; rebuild or supply --sources: ' +
                             str(object_path))
        result = subprocess.run(['llvm-nm-13', '-P', '-g', str(object_path)],
                                check=True, text=True, capture_output=True)
        defined, unresolved = set(), set()
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            if parts[1] == 'U':
                unresolved.add(parts[0])
            elif parts[1].upper() in ('T', 'D', 'B', 'R', 'C', 'W', 'V'):
                defined.add(parts[0])
        symbols[source] = (defined, unresolved)
        for symbol in defined:
            providers.setdefault(symbol, set()).add(source)
    target = (repository / target_file).resolve()
    if target not in symbols:
        raise ValueError('Target has no built C object in the compile database')
    if entry_symbol:
        if entry_symbol not in symbols[target][0]:
            raise ValueError('Automatic source closure requires an exported target symbol')
        selected = reachable_source_closure(entries, repository, target, entry_symbol,
                                            providers, maximum)
        if include_entry_constructors:
            parts = entry_symbol.split('_')
            prefix = '_'.join(parts[:2]) if len(parts) > 2 else parts[0]
            local_constructors = sorted({prefix + '_new', prefix + '_free'}.intersection(
                symbols[target][0]))
            if local_constructors:
                selected = reachable_source_closure(entries, repository, target,
                    ','.join([entry_symbol, *local_constructors]), providers, maximum)
            constructors = set()
            retained_constructors = []
            for called in symbols[target][1]:
                options = providers.get(called, set()).intersection(selected)
                if len(options) != 1:
                    continue
                parts = called.split('_')
                prefix = '_'.join(parts[:2]) if len(parts) > 2 else parts[0]
                matches = sorted(symbol for symbol in symbols[next(iter(options))][0]
                                 if symbol.startswith(prefix + '_') and re.search(
                                     r'(?:^|_)(?:alloc|init|open|new|create|free)$', symbol))
                constructors.update(matches[:12])
            if constructors and not local_constructors:
                try:
                    expanded = reachable_source_closure(entries, repository, target,
                        ','.join([entry_symbol, *local_constructors, *sorted(constructors)]),
                        providers, maximum)
                except ValueError as error:
                    if 'exceeds limit' not in str(error):
                        raise
                else:
                    if len(expanded) <= 2 * len(selected):
                        selected = expanded
                        retained_constructors = sorted(constructors)
            allocator = repository / 'src/util/alloc.c'
            errors = repository / 'src/util/errors.c'
            startup_symbols = ('git_allocator_global_init', 'git_error_global_init',
                               'git_runtime_init')
            if allocator in selected and errors in selected and all(
                    symbol in providers for symbol in startup_symbols):
                selected = reachable_source_closure(entries, repository, target,
                    ','.join((entry_symbol, *local_constructors,
                              *retained_constructors, *startup_symbols)),
                    providers, maximum)
        return [target_file, *sorted(source.relative_to(repository).as_posix()
                                     for source in selected if source != target)]
    selected = {target}
    pending = [target]
    while pending:
        source = pending.pop()
        for symbol in symbols[source][1]:
            options = providers.get(symbol, set())
            chosen = options.intersection(selected) or options
            if len(chosen) > 1:
                raise ValueError('Ambiguous internal symbol provider: ' + symbol)
            for provider in chosen:
                if provider not in selected:
                    selected.add(provider)
                    pending.append(provider)
                    if len(selected) > maximum:
                        raise ValueError('Inferred source closure exceeds limit; specify --sources')
    return [target_file, *sorted(source.relative_to(repository).as_posix()
                                 for source in selected if source != target)]


def reachable_source_closure(entries, repository, target, entry_symbol, providers, maximum):
    selected = {target}
    objects = {}
    with tempfile.TemporaryDirectory(prefix='oda-source-closure-') as directory:
        scratch = Path(directory)
        while True:
            for source in sorted(selected - objects.keys()):
                flags = compile_flags(entries, repository, repository,
                                      [source.relative_to(repository).as_posix()])
                bitcode = scratch / f'{len(objects)}.bc'
                subprocess.run(['clang-13', *flags, '-O0', '-emit-llvm', '-c', str(source),
                                '-o', str(bitcode)], check=True, capture_output=True, text=True)
                objects[source] = bitcode
            linked = scratch / 'linked.bc'
            pruned = scratch / 'reachable.bc'
            subprocess.run(['llvm-link-13', *map(str, objects.values()), '-o', str(linked)],
                           check=True, capture_output=True, text=True)
            subprocess.run(['opt-13', '-internalize', '-internalize-public-api-list=' + entry_symbol,
                            '-globaldce', str(linked), '-o', str(pruned)],
                           check=True, capture_output=True, text=True)
            unresolved = subprocess.run(['llvm-nm-13', '-P', '-u', str(pruned)],
                                        check=True, capture_output=True, text=True).stdout
            additions = set()
            for line in unresolved.splitlines():
                parts = line.split()
                if not parts:
                    continue
                options = providers.get(parts[0], set())
                chosen = options.intersection(selected) or options
                if len(chosen) > 1:
                    raise ValueError('Ambiguous internal symbol provider: ' + parts[0])
                additions.update(chosen - selected)
            if not additions:
                return selected
            selected.update(additions)
            if len(selected) > maximum:
                raise ValueError('Reachable source closure exceeds limit; specify --sources')


def compile_flags(entries, repository, checkout, sources):
    repository = Path(repository).resolve()
    checkout = Path(checkout).resolve()
    common = None
    for name in sources:
        original = (repository / name).resolve()
        if not original.is_relative_to(repository) or original.suffix != '.c':
            raise ValueError('Source must be a C file inside the repository: ' + name)
        if original not in entries:
            raise ValueError('No compile command for ' + name)
        directory, arguments = entries[original]
        flags = []
        position = 1
        while position < len(arguments):
            argument = arguments[position]
            prefix = next((item for item in ('-isystem', '-iquote', '-include', '-I', '-D', '-U', '-std=')
                           if argument == item or argument.startswith(item)), None)
            if prefix:
                if argument == prefix:
                    position += 1
                    if position >= len(arguments):
                        raise ValueError('Incomplete compiler option: ' + prefix)
                    value = arguments[position]
                else:
                    value = argument[len(prefix):]
                if prefix in ('-I', '-isystem', '-iquote', '-include'):
                    path = (directory / value).resolve()
                    generated_build = False
                    if path.is_relative_to(repository):
                        generated_build = any((parent / 'CMakeCache.txt').is_file()
                                              for parent in (path, *path.parents)
                                              if parent.is_relative_to(repository))
                        if not generated_build:
                            path = checkout / path.relative_to(repository)
                    elif not path.exists():
                        raise ValueError('Missing external build header path: ' + str(path))
                    if generated_build and not path.exists():
                        raise ValueError('Missing generated build header path: ' + str(path))
                    value = str(path)
                flags.append(prefix + value)
            elif argument in ('-c', '-MD', '-MMD', '-MP', '-pipe'):
                pass
            elif argument in ('-o', '-MF', '-MT', '-MQ'):
                position += 1
                if position >= len(arguments):
                    raise ValueError('Incomplete compiler option: ' + argument)
            elif argument == '-pthread' or argument == '-nostdinc' or argument.startswith(('-f', '-m')):
                if argument.startswith(('-fprofile', '-fcoverage')):
                    pass
                elif argument.startswith(('-flto', '-fsanitize')):
                    raise ValueError('Unsupported compilation mode: ' + argument)
                else:
                    flags.append(argument)
            elif argument.startswith(('-W', '-O', '-g')) or argument == str(original) or (
                    (directory / argument).resolve() == original):
                pass
            else:
                raise ValueError('Unsupported compile command argument for ' + name + ': ' + argument)
            position += 1
        if common is None:
            common = flags
        elif flags != common:
            raise ValueError('Source compile flags differ; per-file flags are not supported')
    return common or []


def changed_targets(repository, commit, entries):
    changed = subprocess.run(['git', '-C', str(repository), 'diff', '--name-only',
                              commit + '^', commit, '--', '*.c'], check=True,
                             text=True, capture_output=True).stdout.splitlines()
    candidates = []
    for name in changed:
        path = (repository / name).resolve()
        if path not in entries or not path.is_file():
            continue
        patch = subprocess.run(['git', '-C', str(repository), 'diff', '--unified=0',
                                commit + '^', commit, '--', name], check=True,
                               text=True, capture_output=True).stdout
        flags = compile_flags(entries, repository, repository, [name])
        parsed = subprocess.run(['clang-13', *flags, '-Xclang', '-ast-dump=json',
                                 '-fsyntax-only', str(path)], check=True,
                                text=True, capture_output=True)
        functions = extract_functions(json.loads(parsed.stdout), path, name)
        modified = set(changed_lines(patch))
        for function in functions:
            if modified.intersection(range(function['first_line'], function['last_line'] + 1)):
                candidates.append((name, function['name']))
    return candidates


def run(args):
    from examples.online_summary.generic_abi import configuration, require_runtime
    generic_config = None
    if getattr(args, 'abi_mode', 'generic') == 'generic':
        config_path = getattr(args, 'abi_config', None)
        generic_config = configuration(json.loads(config_path.read_text(encoding='utf-8'))
                                       if config_path else None)
        require_runtime(args.klee)
    elif getattr(args, 'abi_config', None):
        raise ValueError('--abi-config requires --abi-mode generic')
    output = args.output.resolve()
    repository = args.repo.resolve()
    commit = subprocess.run(['git', '-C', str(repository), 'rev-parse', args.commit],
                            check=True, text=True, capture_output=True).stdout.strip()
    head = subprocess.run(['git', '-C', str(repository), 'rev-parse', 'HEAD'],
                          check=True, text=True, capture_output=True).stdout.strip()
    if head != commit:
        raise ValueError('The compile database source checkout must be at the requested commit')
    if (output.exists() or output.with_name(output.name + '.harness').exists() or
            output.with_name(output.name + '.auto-manifest.json').exists()):
        raise ValueError('Use a fresh output and harness evidence directory')
    entries = compilation_entries(args.compile_commands)
    target_file, target = args.target_file, args.target
    if not target_file or not target:
        candidates = changed_targets(repository, commit, entries)
        if len(candidates) != 1:
            raise ValueError('Specify --target-file and --target; changed functions: ' +
                             ', '.join(file + '::' + name for file, name in candidates))
        target_file, target = candidates[0]
    sources = args.sources or source_closure(entries, repository, target_file,
                                            entry_symbol=target, include_entry_constructors=True)
    if target_file not in sources:
        raise ValueError('The target translation unit must be in --sources')
    harness_output = output.with_name(output.name + '.harness')
    harness_name = 'oda_generated_harness.c'
    manifest = output.with_name(output.name + '.auto-manifest.json')
    harness_source_flags = {name: compile_flags(entries, repository, harness_output / 'source',
                                               [name]) for name in sources}
    harness_flags = [flag for flag in harness_source_flags[target_file]
                     if not flag.startswith('-std=')] + ['-std=gnu11']
    config = dict(repo=str(repository), commit=commit, target=target,
                  target_file=target_file, sources=sources, cflags=harness_flags,
                  source_cflags=harness_source_flags,
                   ldflags=args.ldflag, harness='auto', budget_seconds=args.budget,
                   allow_concrete_probe_externals=True)
    save(manifest, config)
    reused = getattr(args, 'validated_harness', None)
    required_lines = getattr(args, 'harness_required_lines', []) or []
    require_zero_return = bool(getattr(args, 'harness_require_zero_return', False))
    if reused:
        started = time.monotonic()
        previous = Path(reused).resolve()
        old_config = load(previous / 'generated-experiment.json')
        generated = previous / 'harness.c'
        record = old_config['harness_generation']
        verify_generation(record, generated, old_config)
        old_source = str(previous / 'source')
        new_source = str(harness_output / 'source')
        remapped = {name: [flag.replace(old_source, new_source) for flag in flags]
                    for name, flags in old_config['source_cflags'].items()}
        if (Path(old_config['repo']).resolve() != repository or old_config['commit'] != commit or
                old_config['target_file'] != target_file or old_config['target'] != target or
                old_config['sources'] != sources or old_config['ldflags'] != args.ldflag or
                old_config['budget_seconds'] != args.budget or remapped != harness_source_flags):
            raise ValueError('Validated harness does not match this commit, target or build')
        validation = load(previous / 'state.json')['validation']
        if required_lines and (set(required_lines) - set(validation['coverage']['changed_lines_covered'])):
            raise ValueError('Reused harness does not cover required changed lines')
        if require_zero_return and not validation.get('require_zero_return'):
            raise ValueError('Reused harness has no validated zero-return replay')
        generation_seconds = record['seconds'] + time.monotonic() - started
        harness_evidence = previous
    else:
        builder = HarnessBuilder(harness_output)
        harness_options = {'max_attempts': getattr(args, 'harness_max_attempts', 4)}
        if required_lines:
            harness_options['required_changed_lines'] = required_lines
        if require_zero_return:
            harness_options['require_zero_return'] = True
        builder.prepare(manifest, {'harness_options': harness_options})
        while True:
            builder.generate()
            result = builder.validate()
            if result != 2:
                break
        if result:
            raise RuntimeError('Automatic harness validation failed; online KLEE was not started')
        generated = builder.out / 'harness.c'
        validation = builder.state['validation']
        generation_seconds = builder.state['seconds']
        harness_evidence = builder.out
    online_source_flags = {name: compile_flags(entries, repository, output / 'source',
                                              [name]) for name in sources}
    online_flags = online_source_flags[target_file]
    online_source_flags[harness_name] = [flag for flag in online_flags
                                         if not flag.startswith('-std=')] + ['-std=gnu11']
    remaining = args.budget - generation_seconds
    if remaining < 30:
        raise TimeoutError('Less than 30 seconds remain after validated harness generation')
    report = experiment(output, int(remaining), str(repository), commit,
                        [*sources, harness_name], harness_name, target_file, target,
                        online_flags, args.ldflag, state_aware_klee=args.klee,
                        max_requests=args.max_requests, typed=True, compiled_c=True,
                        harness_source=generated, source_cflags=online_source_flags,
                        generic_config=generic_config,
                        focus_candidate=getattr(args, 'focus_candidate', None),
                        outermost_only=True)
    report['automatic_harness'] = dict(evidence=str(harness_evidence), seconds=generation_seconds,
                                       manifest=str(manifest), validated=True,
                                       reused=bool(reused),
                                       seed_target_calls=validation.get('seed_target_calls', 0),
                                       probe_changed_lines_hit=validation['coverage']['changed_lines_hit'],
                                       probe_changed_lines_total=validation['coverage']['changed_lines_total'],
                                       required_changed_lines=required_lines,
                                       require_zero_return=require_zero_return)
    harness_state = harness_evidence / 'state.json'
    report.setdefault('workflow_diagnostics', {})['harness'] = dict(
        validated=True, attempts=(load(harness_state).get('attempts')
                                  if harness_state.is_file() else None),
        seed_target_calls=validation.get('seed_target_calls', 0),
        probe_changed_lines_hit=validation['coverage']['changed_lines_hit'],
        probe_changed_lines_total=validation['coverage']['changed_lines_total'],
        required_changed_lines=required_lines,
        require_zero_return=require_zero_return,
        branch_headroom=validation['coverage']['changed_lines_hit'] <
                        validation['coverage']['changed_lines_total'])
    report['total_budget_seconds'] = args.budget
    for group in report['groups'].values():
        group['charged_with_shared_harness_seconds'] = (group['total_charged_seconds'] +
                                                        generation_seconds)
    save(output / 'report.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--compile-commands', required=True, type=Path)
    parser.add_argument('--sources', nargs='+')
    parser.add_argument('--target-file')
    parser.add_argument('--target')
    parser.add_argument('--ldflag', action='append', default=[])
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--budget', type=int, default=180)
    parser.add_argument('--harness-max-attempts', type=int, default=4)
    parser.add_argument('--harness-required-line', dest='harness_required_lines',
                        action='append', type=int, default=[])
    parser.add_argument('--harness-require-zero-return', action='store_true')
    parser.add_argument('--max-requests', type=int, default=4)
    parser.add_argument('--focus-candidate', help='Evaluate only this eligible dependency key')
    parser.add_argument('--abi-mode', choices=('generic', 'legacy'), default='generic')
    parser.add_argument('--abi-config', type=Path)
    parser.add_argument('--validated-harness', type=Path)
    parser.add_argument('--klee', type=Path, default=Path(os.environ.get(
        'ODA_KLEE_BIN', '/tmp/oda-klee-build/bin/klee')))
    args = parser.parse_args()
    if os.name == 'nt':
        parser.error('Run in Linux/WSL with Clang 13 and patched KLEE')
    if bool(args.target_file) != bool(args.target):
        parser.error('Supply both --target-file and --target, or neither')
    if args.budget < 60:
        parser.error('Budget must be at least 60 seconds')
    try:
        print(json.dumps(run(args), indent=2))
    except Exception as exc:
        print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        raise SystemExit(1)
