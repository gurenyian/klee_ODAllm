"""Offline preparation followed by matched frozen-module KLEE A/B runs.

The manifest fixes source, harness, environment settings, candidate inventory and
budgets. A separate original-code probe supplies preparation evidence; no model
requests or repairs occur during the two measured runs. All coverage is replayed
on the same original native binary. This is a finite KTest-path evaluation.
"""
import argparse
import copy
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from types import SimpleNamespace

from examples.online_summary.run import execute_klee
from examples.online_summary.run_auto import offline_execution_mode, offline_tool_version
from examples.online_summary.run_dynamic import offline_environment
from examples.online_summary.direct_link import run_direct, collect_feedback
from examples.online_summary.ktest_validation import validate, original_input_test


def load(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def stats_series(path):
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute('SELECT * FROM stats ORDER BY rowid')]
    return dict(raw_columns=list(rows[0]) if rows else [], rows=rows,
                units='KLEE run.stats raw counters; time columns in microseconds')


def coverage_cost_comparison(arms, reference=None):
    """Compare actual coverage sets, never infer a speedup from early pruning."""
    result = dict(coverage={}, costs={}, reference_selection='predeclared' if reference else 'none',
        limitations=['Times are test availability bounds, confirmed by later original-code replay.',
                     'Whole-run cost differences do not isolate an individual summary effect.',
                     'Equal coverage does not prove equal explored input domains.'])
    for label in ('lines', 'branches'):
        a, b = (arms[arm]['coverage'].get('first_' + label, {}) for arm in ('A', 'B'))
        wanted = set((reference or {}).get(label, []))
        common = set(a) & set(b)
        def time_for(mapping, keys):
            return max(mapping[k] for k in keys) if keys and keys <= mapping.keys() and all(
                mapping[k] is not None for k in keys) else None
        result['coverage'][label] = dict(new_in_B=sorted(set(b)-set(a)), lost_in_B=sorted(set(a)-set(b)),
            reference=sorted(wanted), time_to_reference={arm:time_for(cov,wanted) for arm,cov in [('A',a),('B',b)]},
            time_to_A_set={arm:time_for(cov,set(a)) for arm,cov in [('A',a),('B',b)]},
            time_to_common_set={arm:time_for(cov,common) for arm,cov in [('A',a),('B',b)]},
            common_set_is_posthoc=True,
            per_target={k:{'A':a.get(k),'B':b.get(k)} for k in sorted(set(a)|set(b)|wanted)})
    for arm in ('A','B'):
        row=arms[arm]
        result['costs'][arm]=dict(trace_fork_events=len(row.get('cost',{}).get('guard_diagnostics',{}).get('fork_lineage',[])),
            execution_seconds=row['execution'].get('seconds'),
            budget_exhausted=row['execution'].get('budget_exhausted'),
            generated_tests=row['execution'].get('tests'),
            stats=row.get('cost',{}).get('solver_measurement',{}).get('klee_stats'),
            guard_blocked_calls=len(row.get('cost',{}).get('guard_diagnostics',{}).get('blocked_calls',[])))
    edges={}
    for arm in ('A','B'):
        for edge in arms[arm].get('cost',{}).get('measured_call_edges',[]):
            key=(edge['caller'],edge['callee'])
            edges.setdefault(key,dict(caller=key[0],callee=key[1]))[arm]=edge
    result['call_cost_comparison']=list(edges.values())
    result['call_cost_scope']='Inclusive call-edge query cost; nested edges must not be summed as exclusive time; absent is unobserved, not measured zero.'
    result['raw_original_replay']={label:dict(
        new_in_B=sorted(set(arms['B']['coverage'].get('raw_first_'+label,{}))-set(arms['A']['coverage'].get('raw_first_'+label,{}))),
        lost_in_B=sorted(set(arms['A']['coverage'].get('raw_first_'+label,{}))-set(arms['B']['coverage'].get('raw_first_'+label,{})))) for label in ('lines','branches')}
    result['raw_original_replay_scope']='Concrete original-code replay observations; do not imply summary behavior passed postchecking.'
    result['coverage_preserved_on_observed_tests']=all(not result['coverage'][label]['lost_in_B'] for label in ('lines','branches'))
    result['speedup_verdict']='requires matched target attainment and behavior evidence; no automatic speedup claim'
    return result


def replay_coverage(plan, tests, directory, availability, eligibility=None):
    directory.mkdir(parents=True)
    source, native = Path(plan['source']), Path(plan['original_build'])/'native'
    targets = plan['targets']
    files = sorted({str(source/t['file']) for t in targets})
    def within(file, line):
        return any(t['file']==file and t['first_line']<=line<=t['last_line'] for t in targets)
    result = dict(inputs=[], first_lines={}, first_branches={}, raw_first_lines={},
                  raw_first_branches={}, line_universe=[], branch_universe=[])
    line_universe, branch_universe = set(), set()
    for index, test in enumerate(sorted(tests, key=lambda p:availability.get(p.name, float('inf')))):
        row = dict(test=str(test), available_seconds=availability.get(test.name),
                   eligible=eligibility is None or str(test) in eligibility)
        replay_test, witnesses = original_input_test(test, directory/'original-inputs')
        row['summary_local_objects'] = witnesses
        profile = directory/f'{index}.profraw'
        env = offline_environment(os.environ)
        env.update(KTEST_FILE=str(replay_test), LLVM_PROFILE_FILE=str(profile))
        for key in ('KLEE_RANDOM','KLEE_RUN_TEST_ERRORS_NON_FATAL'): env.pop(key, None)
        try:
            process = subprocess.run([native], env=env, capture_output=True, text=True, timeout=10)
            (directory/f'{index}.stdout').write_text(process.stdout)
            (directory/f'{index}.stderr').write_text(process.stderr)
            row['valid'] = process.returncode == 0 and profile.exists() and not re.search(
                r'KLEE_RUN_TEST_ERROR|KLEE-RUNTIME:.*(?:error|cannot|unable)',process.stdout+process.stderr,re.I)
            if row['valid']:
                data = profile.with_suffix('.profdata')
                subprocess.run(['llvm-profdata-13','merge','-sparse',str(profile),'-o',str(data)],
                               check=True,capture_output=True)
                lcov = subprocess.check_output(['llvm-cov-13','export',str(native),
                    '-instr-profile='+str(data),'-format=lcov','-num-threads=1',*files],text=True)
                covered_lines, covered_branches, current = [], [], None
                for line in lcov.splitlines():
                    if line.startswith('SF:'):
                        try: current=Path(line[3:]).relative_to(source).as_posix()
                        except ValueError: current=None
                    elif line.startswith('DA:') and current:
                        n,count,*_=line[3:].split(',')
                        if within(current,int(n)):
                            key=current+':'+n;line_universe.add(key)
                            if int(count)>0: covered_lines.append(key)
                    elif line.startswith('BRDA:') and current:
                        n,block,side,count=line[5:].split(',')
                        if within(current,int(n)):
                            key=current+':'+n+':'+block+':'+side;branch_universe.add(key)
                            if count!='-' and int(count)>0:covered_branches.append(key)
                row.update(lines=covered_lines,branches=covered_branches)
                for label, keys in [('lines',covered_lines),('branches',covered_branches)]:
                    for key in keys:
                        result['raw_first_'+label].setdefault(key,row['available_seconds'])
                        if row['eligible']:result['first_'+label].setdefault(key,row['available_seconds'])
        except (OSError,subprocess.SubprocessError) as exc:
            row.update(valid=False,error=str(exc))
        result['inputs'].append(row)
    result.update(line_universe=sorted(line_universe),branch_universe=sorted(branch_universe))
    result['curve'] = [dict(seconds=t, lines=sum(v is not None and v<=t for v in result['first_lines'].values()),
        branches=sum(v is not None and v<=t for v in result['first_branches'].values()))
        for t in (1,5,10,30,60,120,200,300,400)]
    save(directory/'coverage.json',result)
    return result


def main(plan_path):
    plan = load(plan_path)
    # Fail before any probe/build work if the selected Python is incomplete.
    for package in ('openai', 'z3'):
        if importlib.util.find_spec(package) is None:
            raise RuntimeError('Experiment Python lacks '+package+'; use the configured experiment environment')
    mode = offline_execution_mode(SimpleNamespace(offline_direct_link=True,offline_rounds=plan.get('preparation_rounds',1),
        live_entry_summary=False,offline_checkpoint_entry=False,no_branch_coverage_feedback=True))
    if offline_tool_version()['fingerprint'] != plan['tool_version']['fingerprint']:
        raise ValueError('Tool differs from the disclosed frozen configuration')
    for path, expected in plan['immutable_files'].items():
        if sha(path)!=expected:raise ValueError('Frozen artifact changed: '+path)
    root=Path(plan['evidence_directory']); root.mkdir(parents=True,exist_ok=True)
    save(root/'python-environment.json', dict(executable=os.sys.executable,
        packages={p:importlib.metadata.version(p) for p in ('openai','z3-solver')}))
    if (root/'prepare').exists():raise ValueError('Use a fresh evidence directory')
    start=time.monotonic()
    cfg=load(plan['inputs']);inventory=load(plan['inventory'])
    candidates=copy.deepcopy(inventory['candidates']);target=inventory['target']
    env=offline_environment(os.environ)
    env['KLEE_RUNTIME_LIBRARY_PATH']=plan['runtime']+'/lib/klee/runtime'
    os.environ['ODA_LLM_WORKER_PYTHON']=plan['worker_python']
    options=plan['common_klee_options']
    prepare=root/'prepare';prepare.mkdir();build=prepare/'build';build.mkdir()
    frozen=Path(plan['original_build'])
    for name in ('baseline.bc','native'):(build/name).symlink_to(frozen/name)
    for i,name in enumerate(cfg['names']):
        (build/f'baseline-{i}.bc').symlink_to(cfg['bitcode_objects'].get(name,str(frozen/'harness.bc')))
    def event(phase, **fields):
        record=dict(phase=phase,elapsed_seconds=time.monotonic()-start,**fields)
        save(root/'progress.json',record); print(json.dumps(record),flush=True)
    event('independent_original_probe' if plan['probe_seconds'] else 'entry_probe_only_no_baseline_prerequisite')
    probe=(execute_klee(prepare,build,'baseline',plan['probe_seconds'],plan['engine'],env,
        extra_args=options,record_test_times=True) if plan['probe_seconds'] else {})
    save(prepare/'probe-execution.json',probe)
    feedback=(collect_feedback(prepare,'baseline',probe) if probe else dict(measured_call_edges=[]))
    save(prepare/'probe-cost.json',feedback)
    probe_tests=sorted((prepare/'klee/baseline').glob('*.ktest'))
    probe_times=load(prepare/'klee/baseline.test-times.json')['tests'] if probe else {}
    probe_cov=replay_coverage(plan,probe_tests,prepare/'original-replay',probe_times)
    candidate_audit=[]
    for c in candidates:
        edges=[e for e in feedback['measured_call_edges'] if e['callee']==c['name']]
        candidate_audit.append(dict(key=c['key'],statically_selected=True,
            probe_observed=bool(edges),entry_edges=edges,target_goals=c.get('target_goals',[]),
            target_relation_scope='static candidate relation, not proof of dynamic branch influence'))
    save(root/'candidate-participation.json',candidate_audit)
    hot=[e for e in feedback['measured_call_edges'] if e['callee']==plan.get('bottleneck_function')]
    if plan.get('require_bottleneck_probe', True) and (not hot or max(e['query_seconds'] for e in hot)<plan['minimum_hotspot_query_seconds']):
        raise RuntimeError('Probe did not confirm the predeclared bottleneck; no formal run started')
    save(root/'predeclared-goals.json',dict(
        reference_lines=plan.get('reference_lines', sorted(probe_cov['first_lines'])),
        reference_branches=plan.get('reference_branches', sorted(probe_cov['first_branches'])),
        selected_target_lines=plan['target_lines'],
        selection='explicit predeclared source goals' if 'reference_lines' in plan else 'independent original probe'))
    event('offline_generation',candidates=len(candidates),hotspot_edges=hot)
    prepared=run_direct(Path(plan['source']),prepare,build,candidates,cfg['names'],plan['harness'],
        target['name'],target,plan['changes'],plan['commit'],plan['preparation_budget_seconds'],plan.get('preparation_rounds',1),
        plan['engine'],'clang-13',Path(plan['runtime']),cfg['flags'],cfg['source_flags'],env,[],['-lz'],
        checkpoint_entry=False,live_entry_summary=False,coverage_feedback=False,
        extra_klee_args=options,baseline_result=probe,dependency_scope='all_reachable_repository_dependencies',
        main_klee_budget=(plan.get('preparation_diagnostic_seconds',0)*plan.get('preparation_rounds',1) or plan['budget_seconds']),
        postcheck_budget=plan['postcheck_budget_seconds'],prepare_only=True,
        prepare_diagnostic_seconds=plan.get('preparation_diagnostic_seconds',0))
    bodies=load(prepare/'prepared-summaries.json');candidates=load(prepare/'prepared-candidates.json')
    freeze=dict(mode=mode,tool_version=plan['tool_version'],harness_sha256=sha(plan['harness']),
        baseline_sha256=sha(build/'baseline.bc'),policy_sha256=sha(build/'policy.bc'),
        active_keys=sorted(bodies),preparation_seconds=time.monotonic()-start,
        engine_budget_per_arm=plan['budget_seconds'],rounds_per_arm=1,options=options)
    save(root/'frozen-modules.json',freeze)
    arms=[('A','baseline'),('B','policy')]
    arm_bodies={'B':bodies};arm_candidates={'B':candidates}
    if plan.get('reference'):
        reference=plan['reference']
        (build/'reference.bc').symlink_to(reference['module'])
        arm_bodies['R']=load(reference['bodies'])
        arm_candidates['R']=load(reference['candidates'])
        freeze['reference_sha256']=sha(build/'reference.bc')
        freeze['reference_provenance']=reference['provenance']
        save(root/'frozen-modules.json',freeze)
        arms.append(('R','reference'))
    reports={}
    for arm,module in arms:
        out=root/arm;out.mkdir()
        assert sha(build/(module+'.bc'))==freeze[module+'_sha256']
        event('formal_'+arm,active_summaries=len(arm_bodies.get(arm,{})))
        execution=execute_klee(out,build,'main',plan['budget_seconds'],plan['engine'],env,
            bitcode_group=module,extra_args=options,record_test_times=True)
        save(out/'execution.json',execution)
        measured=collect_feedback(out,'main',execution)
        if arm in arm_candidates:
            from examples.online_summary.guard_diagnostics import diagnose
            measured['guard_diagnostics']=diagnose((out/'klee/main.stderr').read_text(errors='replace'),arm_candidates[arm])
        save(out/'cost.json',measured)
        save(out/'stats-series.json',stats_series(out/'klee/main/run.stats'))
        reports[arm]=dict(execution=execution,cost=measured)
    # Postchecking starts only after both measured processes have exited.
    all_checks={}
    for arm,active in arm_bodies.items():
        if not active:continue
        event('post_ktest_validation_'+arm)
        all_checks[arm]=validate(Path(plan['source']),build,
            [c for c in arm_candidates[arm] if c['key'] in active],
            cfg['names'],active,sorted((root/arm/'klee/main').glob('*.ktest')),root/arm/'path-validation',
            'clang-13',plan['engine'],Path(plan['runtime']),cfg['flags'],cfg['source_flags'],env,
            budget=plan['postcheck_budget_seconds'],target=target,libc='uclibc')
    checks=all_checks.get('B')
    for arm,_ in arms:
        tests=sorted((root/arm/'klee/main').glob('*.ktest'))
        times=load(root/arm/'klee/main.test-times.json')['tests']
        eligible=None if arm=='A' or not arm_bodies.get(arm) else set(all_checks[arm].get('accepted_tests',[]))
        reports[arm]['coverage']=replay_coverage(plan,tests,root/arm/'original-replay',times,eligible)
    goals=load(root/'predeclared-goals.json')
    comparison={}
    for label in ('lines','branches'):
        a,b=(reports[arm]['coverage']['first_'+label] for arm in ('A','B'))
        comparison[label]=dict(new_in_B=sorted(set(b)-set(a)),missing_in_B=sorted(set(a)-set(b)))
        wanted=set(goals['reference_'+label])
        comparison[label]['time_to_reference_set']={arm:(max(cov[k] for k in wanted) if wanted and
            wanted<=set(cov) and all(cov[k] is not None for k in wanted) else None)
            for arm,cov in [('A',a),('B',b)]}
    for arm,_ in arms:
        reports[arm]['selected_target_first_lines']={str(n):reports[arm]['coverage']['first_lines'].get(
            target['file']+':'+str(n)) for n in plan['target_lines']}
    save(root/'report.json',dict(status='complete',plan=plan,freeze=freeze,arms=reports,
        target_cost_comparison=coverage_cost_comparison(reports, {'lines':goals['reference_lines'], 'branches':goals['reference_branches']}),
        postcheck=checks,postchecks=all_checks,comparison=comparison,total_seconds=time.monotonic()-start,
        time_scope='test-availability time in engine; coverage confirmed post hoc on original native code',
        limitations=['single paired repetition','null target time means not reached within budget',
                    'generation and postchecking costs reported separately; not matched total-cost arms']))
    event('complete',comparison=comparison)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan')
    main(parser.parse_args().plan)
