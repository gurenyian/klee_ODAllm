"""Original-code replay feedback for the next bounded relation query."""
import json
import os
from pathlib import Path
import re
import subprocess
import time


def original_feedback(source, binary, tests, target, directory, budget=15):
    started = time.monotonic(); directory = Path(directory); directory.mkdir(parents=True, exist_ok=True)
    report = dict(status='unavailable', source='current policy tests replayed on original native code',
                  uncovered_lines=[], original_branch_conditions=[], replays=[], total_tests=len(tests))
    def run(args, name, env=None):
        remaining = budget-(time.monotonic()-started)
        if remaining <= 0: raise TimeoutError('Original coverage feedback budget exhausted')
        result = subprocess.run(list(map(str,args)), capture_output=True, text=True,
                                timeout=min(remaining, 5), env=env)
        (directory/(name+'.stdout')).write_text(result.stdout,encoding='utf-8')
        (directory/(name+'.stderr')).write_text(result.stderr,encoding='utf-8')
        return result
    profiles=[]
    try:
        for i,test in enumerate(tests):
            if budget-(time.monotonic()-started) < 3: break
            profile=directory/(str(i)+'.profraw')
            env=dict(os.environ,KTEST_FILE=str(test),LLVM_PROFILE_FILE=str(profile))
            env.pop('KLEE_RANDOM',None);env.pop('KLEE_RUN_TEST_ERRORS_NON_FATAL',None)
            result=run([binary],str(i),env)
            valid=result.returncode==0 and profile.is_file() and not re.search(
                r'KLEE_RUN_TEST_ERROR|invalid klee_assume|object name mismatch|KLEE-RUNTIME:.*(?:error|cannot|unable)',
                result.stdout+result.stderr,re.I)
            report['replays'].append(dict(test=str(test),valid=valid))
            if valid: profiles.append(profile)
        if not profiles: raise ValueError('No valid original replay profile')
        merged=directory/'coverage.profdata'
        result=run(['llvm-profdata-13','merge','-sparse',*profiles,'-o',merged],'merge')
        if result.returncode: raise ValueError('Original profile merge failed')
        path=source/target['file']
        args=['llvm-cov-13','export',binary,'-instr-profile='+str(merged),'-name='+target['name'],path]
        result=run(args,'export')
        if result.returncode: raise ValueError('Original coverage export failed')
        coverage=json.loads(result.stdout)
        files=[f for d in coverage['data'] for f in d['files'] if Path(f['filename']).resolve()==path.resolve()]
        if len(files)!=1: raise ValueError('Original target coverage mapping not found')
        source_lines=path.read_text().splitlines()
        for row in files[0].get('branches',[]):
            line,col,end_line,end_col,true_count,false_count,*_=row
            if not target['first_line']<=line<=target['last_line']: continue
            text=source_lines[line-1][col-1:end_col-1] if line==end_line else '<multiline>'
            report['original_branch_conditions'].append(dict(start_line=line,start_column=col,
                end_line=end_line,end_column=end_col,true_count=true_count,false_count=false_count,source=text))
        args[1]='show';result=run(args,'show')
        if result.returncode: raise ValueError('Original coverage show failed')
        for line in result.stdout.splitlines():
            match=re.match(r'^\s*(\d+)\|\s*([^|]*)\|',line)
            if not match or not target['first_line']<=int(match[1])<=target['last_line']:continue
            count=match[2].strip()
            if count and count!='-' and float(count.rstrip('kMGT'))==0:
                report['uncovered_lines'].append(target['file']+':'+match[1])
        report['status']='measured'
        report['sampled_tests']=len(report['replays'])<len(tests)
    except (ValueError,OSError,TimeoutError,subprocess.TimeoutExpired) as exc:
        report.update(status='unavailable',reason=str(exc))
    report['seconds']=time.monotonic()-started
    report['rule']='coverage goals only; never harness assumptions; sampled absence is not proof of unreachability'
    (directory/'feedback.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    return report


def has_uncovered_goal(candidate, feedback):
    coverage=feedback.get('branch_coverage_feedback',{})
    missing={int(p.rsplit(':',1)[1]) for p in coverage.get('uncovered_lines',[])
             if isinstance(p,str) and p.rsplit(':',1)[-1].isdigit()
             and p.rsplit(':',1)[0].replace('\\','/').endswith(candidate.get('target_file',''))}
    branches={(row['start_line'],row['start_column'],outcome)
              for row in coverage.get('original_branch_conditions',[])
              for outcome,key in ((True,'true_count'),(False,'false_count')) if row.get(key)==0}
    return any(goal['line'] in missing or any((p.get('line'),p.get('column'),p.get('outcome')) in branches
               for p in goal['path']) for goal in candidate.get('target_relation_analysis',{}).get('goals',[]))
