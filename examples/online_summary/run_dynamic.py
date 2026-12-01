"""Run AST-discovered, reach-triggered dependency summaries with KLEE."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import sys


ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from examples.online_summary.dynamic import discover, instrument, reference_driver
from examples.online_summary.run import command, execute_klee
from oda_commit import Runner, changed_lines, copy_partial_checkout, default_config, save
from examples.online_summary.generic_abi import configuration, require_runtime
from examples.online_summary.offline import run_offline


def loaded_compiled_sites(events, stderr):
    loaded_variants = set(re.findall(r'online C stub loaded: oda_online_generated_(\d+)',
                                     stderr))
    adopted = [event['site'] for event in events if event['adopted'] and
               str(event['variant']) in loaded_variants]
    rejected = [event['site'] for event in events if event['adopted'] and
                str(event['variant']) not in loaded_variants]
    return adopted, rejected


def compare_coverage(groups):
    baseline = groups['baseline']
    policy = groups['policy']
    both_observed = baseline['real_replays'] > 0 and policy['real_replays'] > 0
    baseline_lines = set(baseline['coverage']['changed_lines_covered']) if both_observed else set()
    policy_lines = set(policy['coverage']['changed_lines_covered']) if both_observed else set()
    return dict(source='original_native_replay',
                baseline_observed=baseline['real_replays'] > 0,
                policy_observed=policy['real_replays'] > 0,
                policy_only_changed_lines=sorted(policy_lines - baseline_lines) if both_observed else None,
                baseline_only_changed_lines=sorted(baseline_lines - policy_lines) if both_observed else None,
                changed_lines_delta=len(policy_lines) - len(baseline_lines) if both_observed else None,
                policy_minus_baseline_charged_seconds=(policy['total_charged_seconds'] -
                                                       baseline['total_charged_seconds']),
                censored=baseline['censored'] or policy['censored'],
                causal_attribution='aggregate coverage does not attribute lines to a particular stub')


def workflow_diagnostics(selection_audit, candidates, trace, events, adopted, groups, comparison,
                         offline=None):
    all_events = ([event for iteration in offline['iterations'] for event in iteration['events']]
                  if offline else events)
    requests = ([event['site'] for event in all_events] if offline else
                [row['site'] for row in trace if row['decision'] == 'request'])
    reached = {row['site'] for row in trace}
    uses = sum(row['decision'] == 'stub_used' for row in trace)
    site_activity = [dict(key=candidate['key'], reached=index in reached,
                          requests=requests.count(index), loaded=adopted.count(index),
                          uses=sum(row['decision'] == 'stub_used' and row['site'] == index
                                   for row in trace))
                     for index, candidate in enumerate(candidates) if index in reached]
    reasons = Counter(row['reason'] for row in selection_audit if row['reason'] != 'selected')
    counts = dict(repository_dependencies_scanned=len(selection_audit),
                  eligible_dependencies=len(candidates), reached_sites=len(reached),
                  summary_requests=len(requests), model_attempts=sum(
                      len(event.get('attempts', [])) for event in all_events),
                  model_accepted=sum(bool(event.get('adopted')) for event in all_events),
                  stubs_loaded=len(adopted), stub_uses=uses,
                  valid_replays={name: group['real_replays'] for name, group in groups.items()},
                  changed_lines_hit={name: (group['coverage'] or {}).get('changed_lines_hit', 0)
                                     for name, group in groups.items()},
                  changed_lines_total=(groups['baseline']['coverage'] or {}).get('changed_lines_total'))
    klee_errors = {name: group.get('klee', {}).get('errors', [])
                   for name, group in groups.items() if group.get('klee', {}).get('errors')}
    if klee_errors:
        stage, action = 'klee_error', 'Inspect KLEE error files and the reported target line before comparing coverage.'
    elif not all(group['real_replays'] for group in groups.values()):
        stage, action = 'replay_incomplete', 'Inspect KLEE and native replay errors before comparing coverage.'
    elif (counts['changed_lines_total'] and all(
            hit == counts['changed_lines_total'] for hit in counts['changed_lines_hit'].values())):
        stage, action = 'changed_region_covered', 'This harness already covers all changed lines in both groups.'
    elif not candidates:
        stage, action = 'no_eligible_dependency', 'Inspect selection_audit reasons and target dependency signatures.'
    elif not reached:
        stage, action = 'candidate_not_reached', 'Improve source-backed harness inputs or setup to reach a candidate call.'
    elif not requests:
        stage, action = 'request_not_triggered', 'Inspect selection trace for budget or context decisions.'
    elif not adopted:
        stage, action = 'stub_not_loaded', 'Inspect event preflight reasons; original dependency was used.'
    elif not uses:
        stage, action = 'stub_loaded_unused', 'Inspect runtime binding and loader decisions at the reached site.'
    elif comparison['policy_only_changed_lines']:
        stage, action = 'new_coverage_observed', 'Confirm uncensored matched budgets and repeat the original-code replay.'
    else:
        stage, action = 'used_without_new_coverage', 'Inspect uncovered changed branches and harness input/state mapping.'
    return dict(stage=stage, next_action=action, counts=counts,
                site_activity=site_activity,
                uncovered_changed_lines={name: sorted(set((group['coverage'] or {}).get(
                    'changed_lines', [])) - set((group['coverage'] or {}).get(
                    'changed_lines_covered', []))) for name, group in groups.items()},
                selection_rejections=dict(reasons.most_common()),
                klee_errors=klee_errors,
                request_failures=dict(Counter(event.get('reason', event.get('failure'))
                    for event in all_events if not event.get('adopted'))),
                censored=any(group['censored'] for group in groups.values()))


def demo_checkout(source, stub=False, stress_demo=False, complex_demo=False):
    source.mkdir()
    fixture = ('complex_fixture' if complex_demo else 'stress_fixture' if stress_demo else
               'stub_fixture' if stub else 'dynamic_fixture')
    for name in ('target.c', 'dependency.c', 'harness.c'):
        shutil.copyfile(EXAMPLE / fixture / name, source / name)
    target = source / 'target.c'
    updated = target.read_text(encoding='utf-8')
    original = ((EXAMPLE / fixture / 'parent_target.c').read_text(encoding='utf-8') if complex_demo else
                updated.replace('return 100;', 'return 99;') if stress_demo else
                updated.replace('output == 3', 'output == 2') if stub else
                updated.replace('score == 4', 'score == 3'))
    if original == updated:
        raise ValueError('Demo fixture has no changed condition')
    target.write_text(original, encoding='utf-8')
    command(['git', 'init', '-q'], cwd=source)
    command(['git', 'config', 'user.name', 'ODA dynamic demo'], cwd=source)
    command(['git', 'config', 'user.email', 'oda-dynamic@example.invalid'], cwd=source)
    command(['git', 'add', '.'], cwd=source)
    command(['git', 'commit', '-qm', 'Initial target boundary'], cwd=source)
    target.write_text(updated, encoding='utf-8')
    command(['git', 'add', 'target.c'], cwd=source)
    command(['git', 'commit', '-qm', 'Change target boundary'], cwd=source)


def checkout(source, repo, commit):
    if copy_partial_checkout(repo, source, commit):
        return
    command(['git', 'clone', '-q', '--no-hardlinks', '--', repo, source])
    command(['git', 'checkout', '-q', '--detach', commit], cwd=source)


def compile_experiment(source, output, names, harness, candidates, clang, klee_root, cflags, ldflags,
                       state_aware=False, expression=False, stub=False, typed=False,
                       compiled_c=False, source_cflags=None, direct_link=False):
    build = output / 'build'
    build.mkdir()
    if not direct_link:
        instrument(source, names, candidates, build / 'policy_source', state_aware, expression,
                   stub, typed, compiled_c)
    if not stub and not typed:
        reference_driver(candidates, build / 'reference_driver.c')
    includes = ['-I' + str(ROOT / 'include'), '-I' + str(klee_root / 'include'), '-I' + str(EXAMPLE),
                *(['-I' + str(source / Path(name).parent) for name in names]
                  if source_cflags is None else [])]
    for group in ('baseline', 'policy'):
        if direct_link and group == 'policy':
            # run_direct builds the only policy module after generating the bodies.
            continue
        objects = []
        for index, name in enumerate(names):
            origin = source if group == 'baseline' else build / 'policy_source'
            bitcode = build / (group + '-' + str(index) + '.bc')
            flags = (source_cflags or {}).get(name, cflags)
            command([clang, '-std=c11', '-O0', '-g', '-emit-llvm', '-Xclang', '-disable-O0-optnone',
                     *includes, '-iquote', str((source / name).parent), *flags,
                     *(['-DODA_POLICY'] if group == 'policy' else []),
                     '-c', origin / name, '-o', bitcode])
            objects.append(bitcode)
        linked = build / (group + '-linked.bc')
        command(['llvm-link-13', *objects, '-o', linked])
        public_api = ['main']
        if group == 'policy' and any(candidate.get('state_binding_kind') == 'git_str_init'
                                     for candidate in candidates):
            public_api.extend(('oda_online_owned_realloc', 'oda_online_owned_free'))
        command(['opt-13', '-internalize', '-internalize-public-api-list=' + ','.join(public_api),
                 '-globaldce', linked, '-o', build / (group + '.bc')])
    native_objects = []
    for index, name in enumerate(names):
        native_object = build / ('native-' + str(index) + '.o')
        flags = (source_cflags or {}).get(name, cflags)
        command([clang, '-std=c11', '-O0', '-g', '-DODA_NATIVE', '-ffunction-sections',
                 '-fdata-sections', '-fprofile-instr-generate',
                 '-fcoverage-mapping', *includes, *flags, '-c', source / name,
                 '-o', native_object])
        native_objects.append(native_object)
    command([clang, *native_objects, '-fprofile-instr-generate', '-Wl,--gc-sections',
             '-L' + str(klee_root / 'lib'), '-Wl,-rpath,' + str(klee_root / 'lib'),
             '-lkleeRuntest', *ldflags, '-o', build / 'native'])
    if not stub and not typed:
        command([clang, '-std=c11', '-O0', *includes, *cflags,
                 *[source / name for name in names if name != harness],
                 build / 'reference_driver.c', *ldflags, '-o', build / 'reference'])
    if not direct_link:
        command([clang, '-std=c11', '-O2', '-shared', '-fPIC', EXAMPLE / 'dynamic_hook.c',
                 '-o', build / 'dynamic_hook.so'])
    return build


def offline_environment(environment):
    """Do not inherit online hooks/ABI settings into prelinked policy runs."""
    return {key: value for key, value in environment.items()
            if not key.startswith('ODA_ONLINE_') and key not in
            ('LD_PRELOAD', 'ODA_ENTRY_CONTEXT_DIR')}


def experiment(output, budget, repo=None, commit=None, names=None, harness='harness.c',
               target_file='target.c', target='process', cflags=(), ldflags=(),
               min_hits=2, max_requests=None, state_aware_klee=None, symbolic_expression=None,
               stub=False, stress_demo=False, complex_demo=False, typed=False,
               compiled_c=False, harness_source=None, source_cflags=None, generic_config=None,
               focus_candidate=None, outermost_only=False, offline_rounds=0,
               direct_link_offline=False, checkpoint_entry=False, live_entry_summary=False,
               coverage_feedback=True):
    if output.exists():
        raise ValueError('Use a new output directory')
    if max_requests is None and not direct_link_offline:
        max_requests = 4 if typed else 1
    if max_requests is not None and (max_requests < 1 or (not direct_link_offline and max_requests > 64)):
        raise ValueError('max_requests must be positive (at most 64 for runtime hooks)')
    if symbolic_expression is None:
        symbolic_expression = bool(state_aware_klee) and not stub and not typed
    if typed and (stub or symbolic_expression or not state_aware_klee):
        raise ValueError('Typed stubs require --state-aware-klee and no other summary mode')
    if typed and not repo:
        raise ValueError('Typed stubs require --repo and --commit')
    if compiled_c and not typed:
        raise ValueError('Compiled C stubs require --typed-stub')
    if offline_rounds and (not typed or not compiled_c or not state_aware_klee or
                           not 1 <= offline_rounds <= 3):
        raise ValueError('Offline rounds require compiled-C typed stubs, patched KLEE, and 1..3 rounds')
    if direct_link_offline and (not offline_rounds or generic_config is not None):
        raise ValueError('Direct-link mode requires offline rounds without generic ABI')
    if checkpoint_entry and not direct_link_offline:
        raise ValueError('Entry checkpoints require direct-link offline mode')
    if live_entry_summary and not checkpoint_entry:
        raise ValueError('Live entry generation requires entry checkpoints')
    if generic_config is not None:
        generic_config = configuration(generic_config)
        if not compiled_c or not typed or not state_aware_klee:
            raise ValueError('Generic ABI requires compiled-C mode and patched KLEE')
        require_runtime(state_aware_klee)
    if stub and (symbolic_expression or not state_aware_klee):
        raise ValueError('C stubs require --state-aware-klee and cannot use expression mode')
    if stress_demo and (repo or not stub):
        raise ValueError('Stress demo requires --stub and cannot use --repo')
    if complex_demo and (repo or not stub or stress_demo):
        raise ValueError('Complex demo requires --stub and cannot use --repo or --stress-demo')
    if symbolic_expression and not state_aware_klee:
        raise ValueError('Symbolic expressions require --state-aware-klee')
    output.mkdir(parents=True)
    source = output / 'source'
    if repo:
        checkout(source, repo, commit)
    else:
        demo_checkout(source, stub, stress_demo, complex_demo)
    if harness_source is not None:
        harness_path = source / harness
        if harness_path.exists() or harness_path.resolve().parent != source.resolve():
            raise ValueError('Generated harness must use a new root-level C filename')
        shutil.copyfile(harness_source, harness_path)
    names = list(names or ('target.c', 'dependency.c', harness))
    if harness not in names or target_file not in names:
        raise ValueError('Sources must include the harness and target file')
    commit = command(['git', 'rev-parse', 'HEAD'], cwd=source).stdout.strip()
    changes = {name: changed_lines(command(
        ['git', 'diff', '--unified=0', 'HEAD^', 'HEAD', '--', name], cwd=source).stdout)
        for name in names}
    if not changes[target_file]:
        raise ValueError('Target file has no changed lines')
    modified_files = command(['git', 'diff', '--name-only', 'HEAD^', 'HEAD'], cwd=source).stdout.splitlines()
    if harness in modified_files:
        raise ValueError('Harness changed in the target commit')
    shared_changes = ['header:' + name for name in modified_files if Path(name).suffix in ('.h', '.inc')]
    clang = os.environ.get('ODA_CLANG', 'clang-13')
    klee_root = Path(os.environ.get('ODA_KLEE_ROOT', '/snap/klee/current/usr/local'))
    if direct_link_offline:
        from examples.online_summary.predicate_relations import require_z3
        require_z3()
    functions, candidates = discover(source, [name for name in names if name != harness],
                                     target_file + '::' + target, changes, clang,
                                     shared_changes, modified_files, stub, typed,
                                     [*cflags, *['-I' + str(source / Path(name).parent) for name in names]],
                                     compiled_c, source_cflags, generic_config,
                                     outermost_only=outermost_only,
                                     direct_link=direct_link_offline)
    direct_keys = set(next(function for function in functions
                           if function['key'] == target_file + '::' + target)['edges'])
    eligible_keys = {candidate['key'] for candidate in candidates}
    if focus_candidate is not None:
        focused = [candidate for candidate in candidates if candidate['key'] == focus_candidate]
        if len(focused) != 1:
            raise ValueError('Focused candidate is not eligible: ' + focus_candidate)
        candidates = focused
        candidates[0]['id'] = 0
    elif direct_link_offline and max_requests is not None:
        candidates = candidates[:max_requests]
    changed_target = next(function for function in functions if function['key'] == target_file + '::' + target)
    if not changed_target['changed']:
        raise ValueError('Target function has no changed lines')
    if not candidates and not typed:
        raise ValueError('No supported internal dependency candidates')
    if len(candidates) > 64 and not direct_link_offline:
        raise ValueError('The bounded runtime hook supports at most 64 candidates')
    measurement_gate = bool(harness_source is not None and
        'int oda_harness_measure_active = 0;' in Path(harness_source).read_text(encoding='utf-8'))
    for candidate in candidates:
        candidate['measurement_gate'] = measurement_gate
    selection_audit = []
    if typed:
        selected = {candidate['key']: candidate for candidate in candidates}
        for function in functions:
            if function['key'] == changed_target['key'] or not function['reachable']:
                continue
            if outermost_only and function['key'] not in direct_keys:
                continue
            reason = ('selected' if function['key'] in selected else
                      'excluded by focus' if focus_candidate is not None and
                      function['key'] in eligible_keys else
                      'candidate cap' if direct_link_offline and
                      function['key'] in eligible_keys else
                      'modified dependency subtree' if function['protected'] else
                      'changed file' if generic_config is None and function['file'] in modified_files else
                      'no relevant changed-target data/control flow' if not function['relevant_reasons'] else
                      'no internal or external callee' if generic_config is not None and
                      not function['edges'] and not function['external_calls'] else
                      'no internal callee' if not function['edges'] and generic_config is None else
                      function.get('generic_abi_rejection', 'unsupported typed ABI'))
            selection_audit.append(dict(key=function['key'], signature=function['signature'],
                                        reason=reason,
                                        **({'summary_mode': selected[function['key']].get(
                                                'summary_mode', 'direct_link_provisional'),
                                            **({'effect_verification': 'unverified'}
                                               if direct_link_offline else
                                               {'unbound_state': selected[function['key']].get(
                                                   'unbound_state', [])})}
                                           if function['key'] in selected else {})))
        save(output / 'selection-audit.json', selection_audit)
    if direct_link_offline:
        save(output / 'dependency-inventory.json', dict(
            scope='direct_target_callees' if outermost_only else 'all_reachable_repository_dependencies',
            candidate_cap=max_requests, focus_candidate=focus_candidate,
            candidates=[c['key'] for c in candidates], functions=selection_audit,
            unresolved_calls=[dict(caller=f['key'], callee=name,
                reason='No definition resolved in the compiler source inventory; not replaced')
                for f in functions if f['reachable'] for name in f['external_calls']]))
    target_lines = (source / target_file).read_text(encoding='utf-8').splitlines()
    predicate = '\n'.join(f'{line}: {target_lines[line - 1]}' for line in sorted(changes[target_file])
                          if 0 < line <= len(target_lines))
    for candidate in candidates:
        candidate['target_source'] = changed_target['source']
        candidate['target_predicate'] = predicate
        if candidate.get('abi') == 'generic' and any(
                parameter.get('aggregate') for parameter in
                candidate['generic_signature']['parameters']):
            candidate['type_includes'] = [line.strip() for line in
                                          (source / candidate['file']).read_text(encoding='utf-8').splitlines()
                                          if line.lstrip().startswith('#include ')]
            candidate['type_include_dir'] = str((source / candidate['file']).parent)
            candidate['type_cflags'] = list((source_cflags or {}).get(candidate['file'], cflags))
            declarations = []
            for include in candidate['type_includes']:
                match = re.fullmatch(r'#include\s+"([^"\n]+)"', include)
                if not match:
                    continue
                header = ((source / candidate['file']).parent / match[1]).resolve()
                if header.is_file() and header.is_relative_to(source.resolve()):
                    declarations.append(header.read_text(encoding='utf-8', errors='replace')[:8192])
            candidate['type_declarations'] = '\n'.join(
                [*candidate['local_type_declarations'], *declarations])[:16384]
        if stub:
            candidate['proof_cflags'] = list(cflags)
    save(output / 'site-inventory.json', candidates)
    if direct_link_offline:
        from examples.online_summary.direct_link import run_direct
        build = compile_experiment(source, output, names, harness, [], clang, klee_root,
                                   cflags, ldflags, bool(state_aware_klee),
                                   symbolic_expression, stub, typed, compiled_c, source_cflags,
                                   direct_link=True)
        environment = offline_environment(os.environ)
        snap_libraries = klee_root.parent / 'lib/x86_64-linux-gnu'
        if snap_libraries.is_dir():
            environment['LD_LIBRARY_PATH'] = str(snap_libraries) + (
                os.pathsep + environment['LD_LIBRARY_PATH']
                if environment.get('LD_LIBRARY_PATH') else '')
        return run_direct(source, output, build, candidates, names, harness, target,
                          changed_target, changes, commit, budget, offline_rounds,
                          str(state_aware_klee), clang, klee_root, cflags,
                          source_cflags, environment, selection_audit, ldflags,
                          checkpoint_entry=checkpoint_entry, live_entry_summary=live_entry_summary,
                          coverage_feedback=coverage_feedback,
                          dependency_scope=('direct_target_callees' if outermost_only else
                                            'all_reachable_repository_dependencies'))
    build = compile_experiment(source, output, names, harness, candidates, clang, klee_root,
                               cflags, ldflags, bool(state_aware_klee), symbolic_expression,
                               stub, typed, compiled_c, source_cflags)
    environment = dict(os.environ)
    environment.pop('LD_PRELOAD', None)
    snap_libraries = klee_root.parent / 'lib/x86_64-linux-gnu'
    if snap_libraries.is_dir():
        previous = environment.get('LD_LIBRARY_PATH')
        environment['LD_LIBRARY_PATH'] = str(snap_libraries) + (os.pathsep + previous if previous else '')
    klee = str(state_aware_klee) if state_aware_klee else os.environ.get('ODA_KLEE_BIN', str(klee_root / 'bin/klee'))
    baseline = (None if offline_rounds else
                execute_klee(output, build, 'baseline', budget, klee, environment))
    site_request_cap = (max_requests if len(candidates) <= 1 else
                        max(1, (max_requests + 1) // 2))
    policy_environment = dict(environment, LD_PRELOAD=str(build / 'dynamic_hook.so'),
                              ODA_ONLINE_REQUEST=str(EXAMPLE / ('typed_request.py' if typed else
                                                                'stub_request.py' if stub else
                                                                'expression_request.py' if symbolic_expression
                                                                else 'dynamic_request.py')),
                              ODA_ONLINE_INVENTORY=str(output / 'site-inventory.json'),
                              ODA_ONLINE_REFERENCE=str(build / 'reference'),
                              ODA_ONLINE_EVENT_DIR=str(output / 'events'),
                              ODA_ONLINE_TRACE=str(output / 'selection-trace.jsonl'),
                              ODA_ONLINE_SITE_COUNT=str(len(candidates)),
                              ODA_ONLINE_MAX_REQUESTS=str(max_requests),
                              ODA_ONLINE_SITE_REQUEST_CAP=str(site_request_cap),
                              ODA_ONLINE_TIMEOUT_MS=str(min(60000, budget * 1000)))
    if typed:
        policy_environment['ODA_ONLINE_HARNESS'] = str(source / harness)
        policy_environment['ODA_ONLINE_PYTHON'] = sys.executable
        if compiled_c:
            policy_environment['ODA_ONLINE_BITCODE'] = '1'
            policy_environment['ODA_ONLINE_BITCODE_DIR'] = str(output / 'events')
            policy_environment['ODA_CLANG'] = clang
            if generic_config is not None:
                policy_environment['ODA_ONLINE_GENERIC_ABI'] = '1'
    if stub or typed:
        policy_environment['ODA_STATE_AWARE_KLEE'] = klee
    else:
        policy_environment['ODA_ONLINE_MIN_HITS'] = str(min_hits)
    if state_aware_klee:
        policy_environment['ODA_ONLINE_CONTEXT'] = str(output / 'live-context.txt')
        policy_environment['ODA_ONLINE_CONTEXT_TRACE'] = str(output / 'live-context-trace.txt')
    offline = (run_offline(output, build, budget, klee, policy_environment, offline_rounds,
                           EXAMPLE / 'typed_request.py') if offline_rounds else None)
    policy = offline['policy'] if offline else execute_klee(
        output, build, 'policy', budget, klee, policy_environment)
    if baseline is None:
        baseline = execute_klee(output, build, 'baseline', budget, klee, environment)
    policy_group = offline['policy_group'] if offline else 'policy'
    trace_path = output / 'selection-trace.jsonl'
    trace = [json.loads(line) for line in trace_path.read_text(encoding='utf-8').splitlines()] if trace_path.exists() else []
    events = ([json.loads(path.read_text(encoding='utf-8'))
               for path in sorted((output / 'events').glob('site-*.json'))]
              if offline else
              [json.loads(path.read_text(encoding='utf-8'))
               for path in sorted((output / 'events').glob('*.json'))])
    requests = ([row['site'] for row in trace if row['decision'] == 'offline_prepared']
                if offline else [row['site'] for row in trace if row['decision'] == 'request'])
    adopted = [row['site'] for row in trace if row['decision'] == 'adopted']
    policy_bitcode = str(build / 'policy.bc')
    stderr = (output / 'klee' / (policy_group + '.stderr')).read_text(encoding='utf-8')
    loader_rejected = []
    if compiled_c:
        adopted, loader_rejected = loaded_compiled_sites(events, stderr)
    typed_hooks = {('oda_online_generic_request' if candidate['abi'] == 'generic' else
                    'oda_online_scalar_stub_state' if candidate['abi'] == 'scalar_output'
                    else 'oda_online_typed_stub_state')
                   for candidate in candidates if candidate['id'] in requests}
    if typed:
        expected_hook_seen = all('calling external: ' + hook + '(' in stderr
                                 for hook in typed_hooks)
    else:
        expected_hook = ('oda_online_stub_state' if stub else
                         'oda_online_program_state' if symbolic_expression else
                         'oda_online_mask_state' if state_aware_klee else
                         'oda_online_mask')
        expected_hook_seen = 'calling external: ' + expected_hook + '(' in stderr
    if offline:
        if (not set(requests) <= set(offline['seed_sites']) or
                any(event.get('offline_seed') and event.get('context') for event in events) or
                any(row['decision'] in ('request', 'offline_capture', 'offline_fallback')
                    for row in trace) or
                (requests and not expected_hook_seen)):
            raise RuntimeError('Offline prepared KLEE run lacks selection evidence')
    elif requests:
        if (len(events) != len(requests) or {event['site'] for event in events} != set(requests)
                or any(not policy['started'] <= event['trigger_time'] <= policy['finished']
                       or policy_bitcode not in event['parent_argv'] for event in events)
                or not expected_hook_seen
                or (state_aware_klee and any('constraints (KQuery):' not in event.get(
                    'context' if symbolic_expression or stub or typed else 'klee_context', '')
                                             for event in events))
                or (typed and any(('input_binding: generic_arguments' if
                                   candidates[event['site']]['abi'] == 'generic' else
                                   'input_binding: scalar_value' if
                                   candidates[event['site']]['abi'] == 'scalar_output' else
                                   'input_binding: complete_object') not in event.get('context', '')
                                  for event in events if event['adopted']))):
            raise RuntimeError('Runtime KLEE selection lacks request evidence; inspect trace and stderr')
    elif events:
        raise RuntimeError('Model event exists without a runtime selection trace')
    final_stub_uses = sum(row['decision'] == 'stub_used' and
                          (not offline or policy['started'] <= row['time'] <= policy['finished'])
                          for row in trace)
    runner = Runner(output)
    runner.state = dict(config=default_config(dict(target=target, replay_timeout=3)),
                        target_key=changed_target['key'], functions=[changed_target], changes=changes)
    groups = {}
    for label, execution in (('baseline', baseline), ('policy', policy)):
        tests = runner.tests(dict(directory=str(output / 'klee' /
                                                (policy_group if label == 'policy' else label))))
        replay = runner.replay(build / 'native', tests, label, require_marker=not typed) if tests else []
        if not typed and any(not row['valid'] for row in replay):
            raise RuntimeError(label + ' real native replay failed')
        if typed:
            for index, row in enumerate(replay):
                if not row['valid']:
                    (output / 'replay' / label / f'{index}.profraw').unlink(missing_ok=True)
        replay_seconds = sum(row['seconds'] for row in replay)
        valid_replays = sum(row['valid'] for row in replay)
        groups[label] = dict(klee=execution, real_replays=valid_replays,
                             invalid_replays=len(replay) - valid_replays,
                             replay_seconds=replay_seconds,
                             total_charged_seconds=(offline['klee_seconds'] +
                                                    offline['model_seconds'] + replay_seconds
                                                    if offline and label == 'policy' else
                                                    execution['seconds'] + replay_seconds),
                             coverage=runner.coverage(build / 'native', label) if valid_replays else None,
                             censored=bool(execution['budget_exhausted'] or execution['exit_code']
                                           or execution['errors'] or not valid_replays or
                                           (offline and label == 'policy' and any(
                                               row.get('klee', {}).get('budget_exhausted')
                                               for row in offline['iterations']))),
                             termination=('budget_exhausted' if execution['budget_exhausted'] else
                                          'klee_error' if execution['exit_code'] or execution['errors'] else
                                          'no_valid_replays' if not valid_replays else 'completed'))
    available = next((row['coverage'] for row in groups.values() if row['coverage']), None)
    if available:
        for row in groups.values():
            if row['coverage'] is None:
                row['coverage'] = dict(changed_lines_total=available['changed_lines_total'],
                                       changed_lines_hit=0, changed_lines=available['changed_lines'],
                                       changed_lines_covered=[], all_dependencies_real=True,
                                       observed_from_replay=False)
    if any(group['censored'] for group in groups.values()):
        status = 'partial'
    elif typed:
        status = ('no_candidate' if not candidates else
                  'provisional' if adopted and final_stub_uses else
                  'adopted_unused' if adopted else 'fallback' if requests else 'no_selection')
    else:
        status = ('passed' if adopted and all(event['validated'] for event in events)
                  else 'fallback' if requests else 'no_selection')
    report = dict(status=status, commit=commit, target=changed_target['key'],
                  dependency_scope=('direct_target_callees' if outermost_only else
                                    'transitive_reachable'),
                  transitive_context_dependencies=sum(
                      function['reachable'] and function['key'] != changed_target['key']
                      for function in functions),
                  generic_abi_config=generic_config,
                  budget_seconds=budget, candidates=[candidate['key'] for candidate in candidates],
                  selection_audit=selection_audit if typed else None,
                  runtime_selection=dict(heuristic=('internal-callee call graph; first reached eligible site'
                                                     if stub or typed else 'reached candidate entry count'),
                                         min_hits=None if stub or typed else min_hits, max_requests=max_requests,
                                         per_site_request_cap=site_request_cap if typed else None,
                                         reached_sites=sorted({row['site'] for row in trace}),
                                         requested_sites=requests, adopted_sites=adopted,
                                         loader_rejected_sites=loader_rejected,
                                         stub_uses=final_stub_uses),
                  events=events, groups=groups, coverage_comparison=compare_coverage(groups),
                  state_aware=bool(state_aware_klee), symbolic_expression=symbolic_expression,
                  stub=stub, typed=typed, compiled_c=compiled_c, offline=offline,
                  limitations=[('generic ABI supports integer/void returns and single-level scalar or aggregate pointers; aggregate values, nested pointers and varargs remain unsupported'
                                if generic_config is not None else
                                'compiled-C typed mode supports parser, 32-bit scalar-output and bounded scalar-array ABIs; unsupported commits report no candidate'
                                if compiled_c else
                                'typed VM mode supports only int(int64_t*,const char*,size_t,const char**,int); unsupported commits report no candidate'
                                if typed else
                                'only int(unsigned, unsigned *) non-leaf dependencies with pure internal helpers and one output pointer are instrumented'
                                if stub else 'only pure int(unsigned) leaf dependencies are instrumented'),
                               ('typed stubs are provisionally compiled, not equivalent; only valid original-code native replays count'
                                if typed else 'accepted stubs require a complete bounded KLEE equivalence proof'
                                if stub else 'expression has a model-chosen guarded interval of at most 4096 values'
                                if symbolic_expression else
                                'summaries cover inputs 0..15; all other inputs run original code'),
                               *(['nonlocal state and external effects are not bound in the live KLEE request; affected typed summaries are speculative, and only original-code native replay can credit coverage']
                                 if typed else []),
                               ('call-graph structure is not dependency-specific solver cost'
                                if stub or typed else 'visit pressure is not dependency-specific solver cost'),
                               'path constraints require the patched KLEE 3.2 binary',
                               ('compiled C bitcode is loaded into the same KLEE process; generic ABI exports bounded direct pointee bytes, not transitive objects or global state'
                                if generic_config is not None else
                                'compiled C bitcode is loaded into the same KLEE process; parser input bytes and scalar values are exported, but arbitrary memory snapshots are not'
                                if compiled_c else
                                'typed memory effects limited to input bytes, int64 output, and endptr; no arbitrary C hot loading'
                                if typed else 'restricted C-stub subset; no arbitrary C hot loading or general memory effects'
                                if stub else 'no symbolic-memory-effect summaries or arbitrary C function replacement')])
    report['workflow_diagnostics'] = workflow_diagnostics(
        selection_audit, candidates, trace, events, adopted, groups,
        report['coverage_comparison'], offline)
    save(output / 'report.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--budget', type=int, default=90)
    parser.add_argument('--repo')
    parser.add_argument('--commit')
    parser.add_argument('--sources', nargs='+')
    parser.add_argument('--harness', default='harness.c')
    parser.add_argument('--target-file', default='target.c')
    parser.add_argument('--target', default='process')
    parser.add_argument('--cflag', action='append', default=[])
    parser.add_argument('--ldflag', action='append', default=[])
    parser.add_argument('--min-hits', type=int)
    parser.add_argument('--max-requests', type=int)
    parser.add_argument('--state-aware-klee', type=Path)
    parser.add_argument('--symbolic-expression', action='store_true')
    parser.add_argument('--legacy-table', action='store_true')
    parser.add_argument('--stub', action='store_true')
    parser.add_argument('--typed-stub', action='store_true')
    parser.add_argument('--compiled-c', action='store_true')
    parser.add_argument('--offline-rounds', type=int, default=0,
                        help='capture call states, generate stubs between KLEE runs, then replay (1..3)')
    parser.add_argument('--abi-mode', choices=('generic', 'legacy'), default='legacy')
    parser.add_argument('--abi-config', type=Path)
    parser.add_argument('--stress-demo', action='store_true')
    parser.add_argument('--complex-demo', action='store_true')
    args = parser.parse_args()
    parser.error('Historical online experiment CLI is disabled. Use run_offline.py; '
                 'online mode requires a separately confirmed mode change.')
    if os.name == 'nt':
        parser.error('Run on Linux/WSL with Clang 13 and KLEE')
    if args.budget < 30:
        parser.error('Budget must be at least 30 seconds')
    if bool(args.repo) != bool(args.commit):
        parser.error('--repo and --commit must be supplied together')
    if (args.min_hits is not None and not 1 <= args.min_hits <= 64) or (
            args.max_requests is not None and not 1 <= args.max_requests <= 64):
        parser.error('--min-hits and --max-requests must be between 1 and 64')
    if (args.stub or args.typed_stub) and args.min_hits is not None:
        parser.error('--min-hits is not used by --stub; selection is call-graph-based')
    if args.symbolic_expression and args.legacy_table:
        parser.error('--symbolic-expression and --legacy-table are mutually exclusive')
    if (args.stub or args.typed_stub) and (args.symbolic_expression or args.legacy_table):
        parser.error('--stub cannot be combined with expression/table modes')
    if args.stub and args.typed_stub:
        parser.error('--stub and --typed-stub are mutually exclusive')
    if args.compiled_c and not args.typed_stub:
        parser.error('--compiled-c requires --typed-stub')
    if args.offline_rounds and (not 1 <= args.offline_rounds <= 3 or
                                not args.typed_stub or not args.compiled_c):
        parser.error('--offline-rounds requires --typed-stub --compiled-c and 1..3 rounds')
    if args.abi_config and args.abi_mode != 'generic':
        parser.error('--abi-config requires --abi-mode generic')
    try:
        result = experiment(args.output.resolve(), args.budget, args.repo, args.commit,
                            args.sources, args.harness, args.target_file, args.target,
                            args.cflag, args.ldflag, args.min_hits or 2, args.max_requests,
                            args.state_aware_klee,
                            False if args.legacy_table else True if args.symbolic_expression else None,
                            args.stub, args.stress_demo, args.complex_demo, args.typed_stub,
                            args.compiled_c,
                            generic_config=(configuration(json.loads(args.abi_config.read_text(encoding='utf-8'))
                                                          if args.abi_config else None)
                                             if args.abi_mode == 'generic' else None),
                             offline_rounds=args.offline_rounds)
    except Exception as exc:
        args.output.mkdir(parents=True, exist_ok=True)
        save(args.output / 'failure.json', dict(type=type(exc).__name__, reason=str(exc)))
        print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        raise SystemExit(1)
    offline = result['offline']
    print(json.dumps(dict(status=result['status'], runtime_selection=result['runtime_selection'],
                           coverage={name: row['coverage'] for name, row in result['groups'].items()},
                           offline=(dict(seed_sites=offline['seed_sites'],
                                         iterations=[dict(number=row['number'],
                                                          prepared_sites=row['prepared_sites'],
                                                          loaded_sites=row.get('loaded_sites', []),
                                                          errors=row.get('klee', {}).get('errors', []),
                                                          failure=row.get('failure'))
                                                     for row in offline['iterations']],
                                         model_seconds=offline['model_seconds'],
                                         klee_seconds=offline['klee_seconds'])
                                    if offline else None)), indent=2))
