"""Run independent offline experiments; reject mode conflicts before starting the batch."""

import argparse
from argparse import Namespace
import json
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from oda_commit import load, save
from examples.online_summary.run_auto import run, offline_execution_mode


def run_cases(cases, output_root, klee):
    if not isinstance(cases, list) or not cases:
        raise ValueError('Cases must be a nonempty JSON array')
    names = [case.get('name') for case in cases if isinstance(case, dict)]
    if len(names) != len(cases) or len(set(names)) != len(cases) or any(
            not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name)
            for name in names):
        raise ValueError('Each case needs a unique simple name')
    # Validate every case first: never partly run a mixed-mode batch.
    for case in cases:
        offline_execution_mode(Namespace(**case))
    output_root = Path(output_root).resolve()
    if output_root.exists():
        raise ValueError('Use a fresh batch output directory')
    output_root.mkdir(parents=True)
    results = []
    for case in cases:
        output = output_root / case['name']
        args = Namespace(output=output, repo=Path(case['repo']), commit=case['commit'],
                         compile_commands=Path(case['compile_commands']),
                         sources=case.get('sources'), target_file=case.get('target_file'),
                         target=case.get('target'), ldflag=case.get('ldflag', []),
                         budget=case.get('budget', 180),
                         harness_max_attempts=case.get('harness_max_attempts', 4),
                         harness_required_lines=case.get('harness_required_lines', []),
                         harness_require_zero_return=case.get('harness_require_zero_return', False),
                         max_requests=case.get('max_requests'),
                         offline_rounds=case.get('offline_rounds', 3),
                         offline_direct_link=case.get('offline_direct_link', True),
                         offline_checkpoint_entry=case.get('offline_checkpoint_entry', False),
                         live_entry_summary=case.get('live_entry_summary', False),
                         focus_candidate=case.get('focus_candidate'),
                         abi_mode=case.get('abi_mode', 'generic'), abi_config=None,
                         validated_harness=Path(case['validated_harness'])
                         if case.get('validated_harness') else None,
                         klee=Path(klee))
        started = time.monotonic()
        entry = dict(name=case['name'], commit=case['commit'],
                     execution_mode=offline_execution_mode(args),
                     target_file=args.target_file, target=args.target,
                     output=str(output))
        try:
            report = run(args)
            entry.update(status='completed', report=str(output / 'report.json'),
                         workflow_diagnostics=report.get('workflow_diagnostics'),
                         coverage_comparison=report.get('coverage_comparison'),
                         groups={name: dict(real_replays=group.get('real_replays'),
                                            coverage=group.get('coverage'),
                                            charged_with_shared_harness_seconds=group.get(
                                                'charged_with_shared_harness_seconds'),
                                            censored=group.get('censored'))
                                 for name, group in report.get('groups', {}).items()})
        except Exception as error:
            harness = output.with_name(output.name + '.harness')
            state_file = harness / 'state.json'
            state = load(state_file) if state_file.is_file() else {}
            entry.update(status='harness_rejected' if state and state.get('stage') != 'validated'
                         else 'experiment_failed', error=type(error).__name__ + ': ' + str(error),
                         harness_evidence=str(harness) if harness.exists() else None,
                         harness_stage=state.get('stage'), harness_attempts=state.get('attempts'))
            validation_file = harness / 'attempts' / str(state.get('attempts', 0)) / 'validation.json'
            if validation_file.is_file():
                entry['harness_reason'] = load(validation_file).get('reason')
            entry['workflow_diagnostics'] = dict(
                stage='harness_rejected' if entry['status'] == 'harness_rejected'
                      else 'experiment_failed',
                next_action=('Inspect harness validation feedback and source-backed setup.'
                             if entry['status'] == 'harness_rejected' else
                             'Inspect experiment logs and preserve the validated harness.'),
                reason=entry.get('harness_reason', entry['error']))
        entry['elapsed_seconds'] = time.monotonic() - started
        results.append(entry)
        save(output_root / 'summary.json', dict(cases=results))
        diagnostics = entry.get('workflow_diagnostics') or {}
        counts = diagnostics.get('counts', {})
        print(case['name'] + ': ' + entry['status'] + ' / ' +
              diagnostics.get('stage', 'unknown') +
              (f" | scanned={counts['repository_dependencies_scanned']}"
               f" eligible={counts['eligible_dependencies']}"
               f" reached={counts['reached_sites']}"
               f" requests={counts['summary_requests']}"
               f" loaded={counts['stubs_loaded']}"
               f" used={counts['stub_uses']}" if counts else ''), flush=True)
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', required=True, type=Path)
    parser.add_argument('--output-root', required=True, type=Path)
    parser.add_argument('--klee', required=True, type=Path)
    options = parser.parse_args()
    try:
        rows = run_cases(json.loads(options.cases.read_text(encoding='utf-8')),
                        options.output_root, options.klee)
    except Exception as error:
        print(type(error).__name__ + ': ' + str(error), file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(0 if all(row['status'] == 'completed' for row in rows) else 1)
