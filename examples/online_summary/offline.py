"""Prepare a source-derived stub before KLEE, then repair from call-state traces."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from examples.online_summary.run import execute_klee


def last_call_context(trace_path, site):
    if not trace_path.is_file():
        return None
    trace = trace_path.read_text(encoding='utf-8', errors='replace')
    matches = list(re.finditer(r'^--- site=(\d+) visit=\d+ ---\n', trace, re.M))
    for index in range(len(matches) - 1, -1, -1):
        if int(matches[index][1]) == site:
            end = matches[index + 1].start() if index + 1 < len(matches) else len(trace)
            return trace[matches[index].end():end].strip() + '\n'
    return None


def run_offline(output, build, budget, klee, environment, rounds, request_script):
    inventory = json.loads(Path(environment['ODA_ONLINE_INVENTORY']).read_text(encoding='utf-8'))
    sites = [candidate['id'] for candidate in inventory]
    trace_path = output / 'selection-trace.jsonl'
    record = dict(seed_sites=sites, iterations=[], model_seconds=0.0, klee_seconds=0.0,
                  first_policy_uses_seed=True)
    policy = None
    group = None
    feedback = ''
    prior_context = None
    for iteration in range(rounds):
        events = []
        archive = output / 'offline' / f'iteration-{iteration + 1}'
        archive.mkdir(parents=True, exist_ok=True)
        for site in sites:
            bitcode = output / 'events' / f'stub-{site}.bc'
            bitcode.unlink(missing_ok=True)
            context = last_call_context(prior_context, site) if prior_context else None
            context_path = archive / f'call-state-{site}.txt'
            if context:
                if 'export_sequence: ' not in context or 'constraints (KQuery):' not in context:
                    raise RuntimeError('Offline call state lacks live KLEE constraints')
                context_path.write_text(context, encoding='utf-8')
            request_environment = dict(environment, ODA_ONLINE_VARIANT=str(site),
                                       ODA_OFFLINE_FEEDBACK=feedback)
            if context:
                request_environment['ODA_ONLINE_CONTEXT'] = str(context_path)
                request_environment.pop('ODA_OFFLINE_SEED', None)
            else:
                request_environment['ODA_OFFLINE_SEED'] = '1'
            started = time.time()
            result = subprocess.run([sys.executable, str(request_script), str(site)],
                                    env=request_environment, capture_output=True, text=True,
                                    timeout=120)
            record['model_seconds'] += time.time() - started
            event_path = output / 'events' / f'site-{site}-variant-{site}.json'
            if not event_path.is_file():
                raise RuntimeError('Offline model request lacks event: ' + result.stderr[-500:])
            event = json.loads(event_path.read_text(encoding='utf-8'))
            if result.returncode or bool(int(result.stdout.strip() or '0')) != event['adopted']:
                raise RuntimeError('Offline model request and event disagree: ' + str(event_path))
            for name in (f'site-{site}-variant-{site}.json',
                         f'prompt-{site}-variant-{site}.txt',
                         f'candidate-{site}-variant-{site}.c', f'stub-{site}.bc'):
                artifact = output / 'events' / name
                if artifact.is_file():
                    shutil.copyfile(artifact, archive / name)
            events.append(event)
        prepared = [event['site'] for event in events if event['adopted']]
        round_record = dict(number=iteration + 1, events=events, prepared_sites=prepared)
        record['iterations'].append(round_record)
        if set(prepared) != set(sites):
            round_record['failure'] = 'no_compiled_stub'
            feedback = '; '.join(event.get('reason', '') for event in events if not event['adopted'])[:4000]
            continue
        group = f'offline-policy-{iteration + 1}'
        prior_context = output / 'offline' / f'context-{iteration + 1}.txt'
        run_environment = dict(environment,
                               ODA_OFFLINE_PREPARED_DIR=str(output / 'events'),
                               ODA_ONLINE_TRACE=str(trace_path),
                               ODA_ONLINE_CONTEXT_TRACE=str(prior_context))
        policy = execute_klee(output, build, group, max(1, budget // rounds),
                              klee, run_environment, bitcode_group='policy')
        record['klee_seconds'] += policy['seconds']
        round_record['klee'] = policy
        round_record['call_state_trace'] = str(prior_context)
        stderr = (output / 'klee' / (group + '.stderr')).read_text(encoding='utf-8')
        loaded = {int(value) for value in re.findall(
            r'online C stub loaded: oda_online_generated_(\d+)', stderr)}
        round_record['loaded_sites'] = sorted(loaded)
        if not policy['errors'] and policy['exit_code'] == 0 and set(prepared) <= loaded:
            break
        error_details = '\n'.join(
            (output / 'klee' / group / name).read_text(encoding='utf-8', errors='replace')[:700]
            for name in policy['errors'][:3])
        feedback = ('KLEE errors: ' + ', '.join(policy['errors']) +
                    '\nError details:\n' + error_details +
                    '\nLoader rejected sites: ' + str(sorted(set(prepared) - loaded)) +
                    '\nLast observed call state:\n' +
                    (prior_context.read_text(encoding='utf-8', errors='replace')[-2500:]
                     if prior_context.exists() else 'unavailable'))[:4000]
        round_record['feedback'] = feedback
    if policy is None:
        reasons = [event.get('reason', '') for row in record['iterations']
                   for event in row['events'] if not event['adopted']]
        raise RuntimeError('No compiled offline seed stub; original dependency was not run: '
                           + '; '.join(reasons[-3:])[:1000])
    record['policy_group'] = group
    record['policy'] = policy
    return record
