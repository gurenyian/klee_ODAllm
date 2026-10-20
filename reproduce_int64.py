"""Isolated int64 execution; replay saved LLM candidates or request fresh ones."""
from pathlib import Path
import argparse
import json
import os
import re
import shutil
import time

import commit_policy_experiment as experiment
from source_cache import ensure_source

ROOT = Path(__file__).resolve().parent
FROZEN = ROOT / 'fixtures/multicommit-policy-20261019/int64'
FUNCTION = 'git__strntol64'
STAGES = ('init', 'build', 'prepare', 'generate', 'refine', 'validate', 'evaluate', 'report')


def copy_frozen_model(directory):
    """Keep the original API receipt separately; this run charges zero new API time."""
    source = FROZEN / 'llm' / FUNCTION
    target = directory / 'int64/llm' / FUNCTION
    for suffix in ('', 'attempt-2'):
        original, destination = source / suffix, target / suffix
        if (destination / 'receipt.json').exists():
            continue
        destination.mkdir(parents=True, exist_ok=True)
        for name in ('context.json', 'prompt.txt', 'response.txt', 'candidate.json'):
            shutil.copyfile(original / name, destination / name)
        shutil.copyfile(original / 'receipt.json', destination / 'source-generation-receipt.json')
        receipt = experiment.load(original / 'receipt.json')
        receipt.update(source_generation_seconds=receipt['seconds'], seconds=0,
                       fresh_request=False, reused=True, source_evidence=str(original),
                       source_receipt_sha256=experiment.sha256((original/'receipt.json').read_bytes()))
        experiment.save(destination / 'receipt.json', receipt)


def init_run(args):
    output = experiment.OUT
    if (output / 'run.json').exists():
        previous = experiment.load(output / 'run.json')
        if previous['model_mode'] != ('fresh' if args.fresh_llm else 'cached'):
            raise ValueError('Run already exists with another model mode; choose a new --run name')
        print('Keeping existing reproduction:', output)
        return
    if output.exists():
        raise ValueError('Output already exists without run.json; choose a new --run name')
    case_dir = output / 'int64'
    case_dir.mkdir(parents=True)
    for name in ('commit.json', 'source-lock.json'):
        shutil.copyfile(FROZEN / name, case_dir / name)
    shutil.copyfile(ensure_source('int64'),case_dir/'source.tar.gz')
    lock = experiment.load(case_dir / 'source-lock.json')
    assert lock['commit'] == experiment.CASES[0]['sha']
    assert experiment.sha256((case_dir/'source.tar.gz').read_bytes()) == lock['archive_sha256']
    experiment.fetch()  # Metadata and source are already pinned locally; no download is needed.
    metadata = dict(run=args.run, commit=lock['commit'], created_unix=time.time(),
        model_mode='fresh' if args.fresh_llm else 'cached',
        candidate_mode='fixed historical selected dependency; fresh measured decision saved separately',
        candidate=FUNCTION, output=str(output), linux_work=experiment.WORK.as_posix(),
        source_evidence=str(FROZEN), online_injection=False)
    experiment.save(output / 'run.json', metadata)
    print(json.dumps(metadata, indent=2))


def prepare_run():
    case_dir = experiment.OUT / 'int64'
    experiment.prepare_cases()
    measured = case_dir / 'selection-measured.json'
    if not measured.exists():
        shutil.copyfile(case_dir / 'selection.json', measured)
    selection = experiment.load(measured)
    original = experiment.load(FROZEN / 'selection.json')
    assert original['decisions'][0]['request_llm']
    row = selection['decisions'][0]
    assert row['function'] == FUNCTION and row['nonleaf'] and not row['protected_changed_body']
    row.update(request_llm=True, decision='candidate',
               reason='fixed candidate from completed experiment, not a fresh automatic selection verdict')
    selection.update(reproduction_fixed_candidate=True,
                     measured_selection_file='selection-measured.json',
                     frozen_selection_sha256=experiment.sha256((FROZEN/'selection.json').read_bytes()))
    experiment.save(case_dir / 'selection.json', selection)
    print('Fixed reproduction candidate:', FUNCTION)
    print('Fresh measured eligibility:', experiment.load(measured)['decisions'][0]['request_llm'])


def report_run():
    import pilot
    directory = experiment.OUT / 'int64'
    result = experiment.load(directory / 'result.json')
    run = experiment.load(experiment.OUT / 'run.json')
    functions = experiment.load(directory / 'functions.json')
    real, policy = (directory/'real.c').read_text(encoding='utf-8'), (directory/'policy.c').read_text(encoding='utf-8')
    target = next(x for x in functions if x['function'] == result['case']['target'])
    helper = next(x for x in functions if x['function'] == FUNCTION)
    assert target['code'] in real and target['code'] in policy
    assert experiment.input_code(result['case']) in real and experiment.input_code(result['case']) in policy
    main = experiment.symbolic_main(result['case'], experiment.invoke_code(result['case'], result['case']['target']))
    assert main in real and main in policy
    lock = experiment.load(directory / 'source-lock.json')
    assert experiment.sha256((directory/'source.tar.gz').read_bytes()) == lock['archive_sha256']
    receipts = []
    for suffix in ('', 'attempt-2'):
        modeldir = directory / 'llm' / FUNCTION / suffix
        receipt = experiment.load(modeldir / 'receipt.json')
        raw, prompt = (modeldir/'response.txt').read_text(encoding='utf-8'), (modeldir/'prompt.txt').read_text(encoding='utf-8')
        candidate = experiment.load(modeldir / 'candidate.json')
        context = experiment.load(modeldir / 'context.json')
        assert receipt.get('response_id') and not receipt.get('failure')
        assert experiment.sha256(raw.encode()) == receipt['response_sha256']
        assert experiment.sha256(prompt.encode()) == receipt['prompt_sha256']
        assert pilot.parse_json_reply(raw) == candidate
        assert context['commit'] == lock['commit'] and context['function']['sha256'] == helper['sha256']
        assert context['domain'] == experiment.domain(result['case'])
        if run['model_mode'] == 'cached':
            assert not receipt['fresh_request'] and receipt['seconds'] == 0
            assert experiment.sha256((modeldir/'source-generation-receipt.json').read_bytes()) == receipt['source_receipt_sha256']
        else:
            assert receipt['fresh_request']
        (modeldir/'summary.c').write_text(candidate['summary_code']+'\n', encoding='utf-8')
        receipts.append(receipt)
    adoption = experiment.load(directory/'adoption.json')['decisions'][0]
    code = experiment.load(directory/'llm'/FUNCTION/'attempt-2/candidate.json')['summary_code']
    assert experiment.sha256(code.encode()) == adoption['llm_code_sha256']
    assert code in (directory/('policy.c' if adoption['adopted'] else 'summary-probe-'+FUNCTION+'.c')).read_text(encoding='utf-8')
    for group in ('baseline', 'policy'):
        value = result[group]
        assert value['klee']['exit_code'] == 0 and value['klee']['tests'] > 0 and not value['klee']['errors']
        assert value['coverage']['native_replay_exit_code'] == 0 and value['coverage']['all_dependencies_real']
        assert value['total_charged_seconds'] <= result['budget_seconds'], 'Charged test budget exceeded'
    assert result['baseline']['coverage']['changed_lines_total'] == result['policy']['coverage']['changed_lines_total']
    summary = dict(status='passed', commit=lock['commit'], model_mode=run['model_mode'],
        fresh_model_requests=sum(bool(x['fresh_request']) for x in receipts),
        historical_model_receipts_reused=sum(bool(x.get('reused')) for x in receipts),
        source_and_model_hashes_match=True, target_unchanged=True, same_driver=True,
        fixed_candidate=FUNCTION, measured_selection=experiment.load(directory/'selection-measured.json')['decisions'][0]['request_llm'],
        adopted=adoption['adopted'], validation=adoption['validation'],
        baseline=result['baseline'], policy=result['policy'],
        note='A fixed-case reproduction; not a new automatic-selection evaluation. Cached requests cost zero in this run.')
    experiment.save(experiment.OUT/'summary.json', summary)
    print('Audit: passed')
    print('Model mode:', run['model_mode'], '| fresh API requests:', summary['fresh_model_requests'])
    print('Summary adopted:', adoption['adopted'], '|', adoption['validation'])
    for group in ('baseline', 'policy'):
        value=result[group];coverage=value['coverage']
        print(group, 'changed lines:', str(coverage['changed_lines_hit'])+'/'+str(coverage['changed_lines_total']),
              '| target branch sides:', str(coverage['target_branch_sides_hit'])+'/'+str(coverage['target_branch_sides_total']),
              '| inputs:', coverage['unique_inputs'], '| KLEE seconds:', round(value['klee']['seconds'],2),
              '| charged seconds:', round(value['total_charged_seconds'],2))
    print('Summary file:', experiment.OUT/'summary.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=STAGES)
    parser.add_argument('--run', required=True, help='new directory label; only letters, digits, dash and underscore')
    parser.add_argument('--fresh-llm', action='store_true', help='init only: make new model requests instead of replaying saved model output')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', args.run):
        parser.error('Invalid --run label')
    if args.fresh_llm and args.stage != 'init':
        parser.error('--fresh-llm applies only to init')
    experiment.CASES = [experiment.CASES[0]]
    experiment.OUT = ROOT / 'evidence/int64-repro' / args.run
    experiment.WORK = Path(os.environ.get('ODA_WORK_ROOT','/tmp/klee-odallm')) / 'int64-repro' / args.run
    if args.stage == 'init':
        init_run(args); return
    run = experiment.load(experiment.OUT/'run.json')
    if run['commit'] != experiment.CASES[0]['sha']:
        raise ValueError('Run commit mismatch')
    if args.stage in ('build', 'prepare', 'validate', 'evaluate') and os.name == 'nt':
        parser.error('Run this stage using WSL Ubuntu-22.04')
    if args.stage == 'prepare':
        prepare_run()
    elif args.stage == 'report':
        report_run()
    else:
        if args.stage == 'generate' and run['model_mode'] == 'cached':
            copy_frozen_model(experiment.OUT)
        getattr(experiment, args.stage)()


if __name__ == '__main__':
    main()
