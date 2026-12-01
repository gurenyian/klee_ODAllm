"""Differential replay of existing KTests; never invent a symbolic input domain.

Each side starts the same harness in a fresh process. Candidate entry/exit
snapshots bind comparisons to actual calls, allocations and pointer offsets.
Incomplete traces remain unverified. This is finite execution evidence only.
"""
import copy
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import subprocess
import time

from examples.online_summary.entry_contract import parse_capture
from examples.online_summary.relation_spec import return_type, type_info
from examples.online_summary.direction_models import case_counts, direction_replay_report, summary_execution_counts


def original_input_test(test, directory):
    """Keep original KTest input bytes; omit only reserved summary-local witnesses."""
    from oda_commit import read_ktest
    objects=read_ktest(test)
    witnesses=[name for name,_ in objects if name.startswith('oda_summary_')]
    if not witnesses:return Path(test),[]
    raw=Path(test).read_bytes();offset=9
    def number():
        nonlocal offset
        value=struct.unpack('>I',raw[offset:offset+4])[0];offset+=4
        return value
    for _ in range(number()):
        size=number();offset+=size
    version=struct.unpack('>I',raw[5:9])[0]
    if version>=2:offset+=8
    header=raw[:offset]
    kept=[(name,bytes.fromhex(data)) for name,data in objects if not name.startswith('oda_summary_')]
    word=lambda value:struct.pack('>I',value)
    blob=lambda data:word(len(data))+data
    contents=header+word(len(kept))+b''.join(blob(name.encode())+blob(data) for name,data in kept)
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    result=directory/(hashlib.sha256(raw).hexdigest()+'.ktest')
    result.write_bytes(contents)
    return result,witnesses


def target_conditions(tree, target, raw):
    from oda_commit import walk, condition_parts
    definitions=[node for node in tree.get('inner',[]) if node.get('kind')=='FunctionDecl' and
                 node.get('name')==target['name'] and any(c.get('kind')=='CompoundStmt' for c in node.get('inner',[]))]
    if len(definitions)!=1:
        raise ValueError('Target definition not uniquely located for concrete branch trace')
    conditions={};omitted=[]
    for node in walk(definitions[0]):
        kind=node.get('kind')
        parts=condition_parts(node)
        if kind=='ForStmt': parts=node.get('inner',[])[2:3]
        if not parts: continue
        condition=parts[-1]
        begin=condition.get('range',{}).get('begin',{})
        end=condition.get('range',{}).get('end',{})
        if 'offset' not in begin or 'offset' not in end:
            if condition.get('kind'): omitted.append(dict(kind=kind,reason='macro or unavailable source range'))
            continue
        start,stop=begin['offset'],end['offset']+end.get('tokLen',0)
        if not 0<=start<stop<=len(raw): raise ValueError('Invalid target condition source range')
        conditions[(start,stop)]=dict(start=start,stop=stop,switch=kind=='SwitchStmt',
                                     line=raw[:start].count(b'\n')+1)
        if kind=='SwitchStmt':
            cases=[]
            cases_complete=True
            def labels(part):
                for child in part.get('inner',[]):
                    if child.get('kind')=='SwitchStmt':continue
                    if child.get('kind')=='CaseStmt':yield child
                    yield from labels(child)
            for label in labels(node):
                value=label['inner'][0]
                a=value.get('range',{}).get('begin',{})
                b=value.get('range',{}).get('end',{})
                a=a.get('expansionLoc',a);b=b.get('expansionLoc',b)
                if 'offset' not in a or 'offset' not in b or label.get('isGNURange'):
                    cases_complete=False
                    omitted.append(dict(kind='CaseStmt',reason='Unavailable case range or GNU case range'))
                    continue
                offset=a['offset']
                cases.append(dict(offset=offset,line=raw[:offset].count(b'\n')+1,
                                  expression=raw[offset:b['offset']+b.get('tokLen',0)].decode()))
            conditions[(start,stop)]['cases']=cases
            conditions[(start,stop)]['cases_complete']=cases_complete
    return dict(conditions=list(conditions.values()),omitted=omitted,
                body_start=next(c for c in definitions[0]['inner'] if c['kind']=='CompoundStmt')['range']['begin']['offset'],
                scope='source-level condition outcomes and switch values; macro conditions explicitly omitted')


def instrument_conditions(raw, candidates, conditions):
    insertions={}
    for condition in conditions:
        start,stop=condition['start'],condition['stop']
        variable='oda_path_pred_'+str(start)
        prefix='({ __auto_type '+variable+' = ('
        value=variable if condition['switch'] else '!!'+variable
        suffix='); klee_print_expr("ODA_TARGET_BRANCH '+str(start)+'", (long long)('+value+')); '
        if condition['switch']:
            comparisons=[]
            for index, case in enumerate(condition.get('cases', [])):
                comparison='('+variable+' == ('+case['expression']+'))'
                comparisons.append(comparison)
                suffix += 'klee_print_expr("ODA_TARGET_SWITCH_CASE '+str(start)+' '+str(index)+'", (long long)'+comparison+'); '
            if condition.get('cases_complete',True):
                unmatched=' & '.join('!'+comparison for comparison in comparisons) or '1'
                suffix += 'klee_print_expr("ODA_TARGET_SWITCH_CASE '+str(start)+' default", (long long)('+unmatched+')); '
        suffix += variable+'; })'
        insertions.setdefault(start,[]).append((stop-start,prefix))
        insertions.setdefault(stop,[]).append((-(stop-start),suffix))
    edits={offset:''.join(value for _,value in sorted(parts,reverse=True)).encode()
           for offset,parts in insertions.items()}
    adjusted=copy.deepcopy(candidates)
    for candidate in adjusted:
        for key in ('body_begin','body_end'):
            candidate[key]+=sum(len(value) for offset,value in edits.items() if offset<candidate[key])
    for offset,value in sorted(edits.items(),reverse=True): raw=raw[:offset]+value+raw[offset:]
    return raw,adjusted


def instrument(raw, candidates, bodies, source_path='unit.c'):
    hooks = {}
    for ordinal, candidate in reversed(list(enumerate(sorted(candidates, key=lambda c: c['body_begin'])))):
        params = candidate['parameter_declarations']
        for param in params:
            spelling = param.get('resolved_type', param['c_type'])
            type_info('unsigned int' if spelling == 'unsigned' else spelling)
        result_type = return_type(candidate)
        helper = 'oda_path_body_' + str(candidate['id'])
        declaration = ', '.join(p['c_type'] + ' ' + p['name'] for p in params) or 'void'
        arguments = ', '.join(p['name'] for p in params)
        start, end = candidate['body_begin'], candidate['body_end']
        assert raw[start:end].decode() == candidate['original_body']
        # Definitions are compiler-selected, not searched by the LLM. Insert a
        # private helper immediately before this definition, preserving scope.
        prefix = raw[:start].decode()
        supplied=candidate.get('source','')
        signature=supplied[:supplied.find(candidate['original_body'])] if candidate['original_body'] in supplied else ''
        if signature and raw[:start].endswith(signature.encode()):
            definition=start-len(signature.encode())
        else:
            matches = list(re.finditer(r'(?m)(?:^|(?<=[;}]))[^;{}#\n]*\b' + re.escape(candidate['name']) +
                                      r'\s*\([^;{}]*\)\s*$', prefix))
            if not matches:
                raise ValueError('Cannot locate definition header: ' + candidate['key'])
            definition = len(prefix[:matches[-1].start()].encode())
        calls = []
        for phase in ('entry', 'exit'):
            hook_id = 1000000 + int(candidate['id']) * 2 + (phase == 'exit')
            observed = copy.deepcopy(params)
            values = [p['name'] for p in params]
            if phase == 'exit':
                if result_type != 'void':
                    observed.append(dict(name='oda_path_result', c_type=result_type))
                    values.append('oda_path_result')
                for p in params:
                    if p['c_type'].count('*') == 2:
                        observed.append(dict(name='oda_path_value_' + p['name'],
                                             c_type=p['c_type'].replace('*', '', 1)))
                        values.append('(' + p['name'] + ' ? *' + p['name'] + ' : 0)')
            hook = dict(candidate, id=hook_id, parameter_declarations=observed,
                        phase=phase, original_id=candidate['id'])
            hooks[hook_id] = hook
            types = ', '.join(['unsigned', 'unsigned', *[p['c_type'] for p in observed]])
            calls.append('klee_print_expr("ODA_WITNESS_BOUNDARY", '+str(hook_id)+');\n'
                'extern unsigned long long oda_online_generic_context_entry_' + str(hook_id) +
                '(' + types + ');\n(void)oda_online_generic_context_entry_' + str(hook_id) +
                '(4096u,16384u' + (', ' + ', '.join(values) if values else '') + ');\n')
        invoke = helper + '(' + arguments + ');\n'
        if result_type != 'void':
            invoke = result_type + ' oda_path_result = ' + invoke
        wrapper = '{\n' + calls[0] + invoke + calls[1] + (
            'return oda_path_result;\n' if result_type != 'void' else 'return;\n') + '}'
        body = bodies.get(candidate['key'], candidate['original_body'])
        helper_text = ('\n#line 1 "oda-path-helper-' + str(candidate['id']) + '.c"\nstatic ' +
                       result_type + ' ' + helper + '(' + declaration + ') ' + body + '\n')
        reset = '\n#line '+str(raw[:definition].count(b'\n')+1)+' '+json.dumps(str(source_path))+'\n'
        tail = '\n#line '+str(raw[:end].count(b'\n')+1)+' '+json.dumps(str(source_path))+'\n'
        raw = raw[:definition] + helper_text.encode() + reset.encode() + raw[definition:start] + wrapper.encode() + tail.encode() + raw[end:]
    return raw, hooks


def normalize(records, hooks, outermost_only=False):
    objects = {}
    trace = []
    stack=[]
    for path in sorted(records, key=lambda p: int(p.stem.split('-')[-1])):
        text = path.read_text()
        hook_id = int(re.search(r'^capture_hook: oda_online_generic_context_entry_(\d+)', text)[1])
        hook = hooks[hook_id]
        if outermost_only:
            if hook['phase']=='entry':
                nested=bool(stack)
                stack.append(hook['key'])
            else:
                if not stack or stack.pop()!=hook['key']:
                    raise ValueError('Unpaired candidate boundary in concrete replay')
                nested=bool(stack)
            if nested:
                continue
        record = parse_capture(path, hook)
        if not record['direct_memory_complete']:
            raise ValueError('Incomplete actual-object snapshot: ' + str(path))
        values = []
        dynamic_gaps = []
        for binding in record['bindings']:
            data = binding['captured']
            declaration=next(p for p in hook['parameter_declarations'] if p['name']==binding['formal'])
            depth = binding['c_type'].count('*')
            if not depth:
                if 'solver_unique' not in data:
                    raise ValueError('Nonconcrete scalar in replay: ' + binding['formal'])
                # The exporter records an unsigned bit pattern. Keep the C
                # observation type so witness comparisons can interpret -1.
                values.append(dict(name=binding['formal'], value=int(data['solver_unique']),
                                   width=data['width'], c_type=declaration['c_type']))
                if 'required_value' in declaration and int(data['solver_unique']) != declaration['required_value']:
                    dynamic_gaps.append(declaration['incomplete_reason'])
                continue
            if data.get('binding') == 'null':
                values.append(dict(name=binding['formal'], pointer=None)); continue
            if data.get('binding') != 'object':
                raise ValueError('Unresolved actual pointer: ' + binding['formal'])
            object_id = data['object_id']
            objects.setdefault(object_id, len(objects))
            value = dict(name=binding['formal'], object=objects[object_id],
                         offset=int(data['offset']), remaining=int(data['remaining']), readonly=data['readonly'])
            if depth == 1 and not declaration.get('identity_only'):
                memory = []
                for index in range(int(data['remaining'])):
                    byte = data.get('byte[' + str(index) + ']')
                    if byte is None or not re.fullmatch(r'\d+', byte):
                        raise ValueError('Nonconcrete memory in replay: ' + binding['formal'])
                    memory.append(int(byte))
                value['bytes'] = memory
                if declaration.get('opaque_pointee'):
                    value['opaque_pointee'] = True
            # Pointer-storage bytes contain process addresses. Its value is
            # captured separately on exit and compared by object + offset.
            values.append(value)
        row=dict(candidate=hook['key'], phase=hook['phase'], values=values)
        if hook.get('observation_gaps') or dynamic_gaps:
            row['observation_gaps']=hook.get('observation_gaps', []) + dynamic_gaps
        trace.append(row)
    if outermost_only and stack:
        raise ValueError('Candidate boundary did not return')
    return trace


def compare_traces(original, summary):
    if not original or not summary:
        return dict(status='unverified', reason='No candidate calls observed')
    for index in range(max(len(original), len(summary))):
        left = original[index] if index < len(original) else None
        right = summary[index] if index < len(summary) else None
        if left != right:
            entries=[]
            for previous in original[:index]:
                if previous['phase']=='entry': entries.append(previous)
                elif entries: entries.pop()
            actual_input=left if left and left['phase']=='entry' else (entries[-1] if entries else None)
            def without_opaque_bytes(row):
                row=copy.deepcopy(row)
                if row:
                    for value in row.get('values',[]):
                        if value.get('opaque_pointee'): value.pop('bytes',None)
                return row
            if without_opaque_bytes(left)==without_opaque_bytes(right):
                return dict(status='unverified', failure_kind='opaque_memory_difference',
                    reason='Opaque pointee bytes differ; typed layout is unavailable to distinguish addresses from data',
                    mismatch=dict(index=index,original_input=actual_input,original=left,summary=right))
            return dict(status='rejected', failure_kind='concrete_call_mismatch',
                reason='Actual call entry/exit differs on this KTest',
                mismatch=dict(index=index, original_input=actual_input,original=left, summary=right))
    stack = []
    for row in original:
        if row['phase'] == 'entry':
            stack.append(row['candidate'])
        elif not stack or stack.pop() != row['candidate']:
            return dict(status='unverified', reason='Unpaired candidate exit')
    if stack:
        return dict(status='unverified', reason='Candidate did not return')
    gaps=sorted({gap for row in original+summary for gap in row.get('observation_gaps',[])})
    if gaps:
        return dict(status='unverified',reason='Observed values agree, but call-state observation is incomplete',
                    observation_gaps=gaps,observed_values_agree=True)
    return dict(status='path_checked', calls=len(original)//2, all_inputs_verified=False)


def validate(source, build, candidates, names, bodies, tests, directory,
             clang, klee, klee_root, cflags, source_cflags, environment, budget=30,
             target=None,libc='klee',original_only=False):
    started = time.monotonic()
    directory = Path(directory); directory.mkdir(parents=True)
    report = dict(status='unverified', mode=('original_witness_replay' if original_only else
                                           'concrete_ktest_differential_replay'),
        all_inputs_verified=False, total_tests=len(tests), tests=[], accepted_tests=[], rejected_tests=[],
        scope=('actual original candidate call boundaries on supplied KTests' if original_only else
               'actual outermost active-summary call boundaries and target paths on supplied KTests; composed replacements, not independent per-function proofs'),
        limitations=['Global/TLS and opaque external state are not equivalence-checked.',
                     'Passing calls do not prove unseen inputs or unseen paths correct.'])
    deadline = started + budget
    def run(command, log, env=None):
        remaining = deadline-time.monotonic()
        if remaining <= 0: raise TimeoutError('Post-KTest validation budget exhausted')
        command_started=time.monotonic()
        with log.open('w') as stream:
            result = subprocess.run(list(map(str, command)), stdout=stream,
                stderr=subprocess.STDOUT, env=env, timeout=remaining)
        report.setdefault('commands',[]).append(dict(log=str(log),seconds=time.monotonic()-command_started,
                                                     exit_code=result.returncode))
        if result.returncode: raise ValueError(log.read_text(errors='replace')[-1600:])
    try:
        branch_instrumentation=None
        if target:
            original=source/target['file']
            flags=(source_cflags or {}).get(target['file'],cflags)
            ast_path=directory/'target-ast.json'
            remaining=deadline-time.monotonic()
            if remaining<=0: raise TimeoutError('No budget for target branch extraction')
            with ast_path.open('w') as stream:
                ast_run=subprocess.run([clang,'-I'+str(klee_root/'include'),
                    '-I'+str(Path(__file__).resolve().parents[2]/'include'),*flags,
                    '-fsyntax-only','-Xclang','-ast-dump=json',str(original)],
                    stdout=stream,stderr=subprocess.PIPE,text=True,timeout=remaining)
            if ast_run.returncode: raise ValueError('Target branch extraction failed: '+ast_run.stderr[-1000:])
            branch_instrumentation=target_conditions(json.loads(ast_path.read_text()),target,original.read_bytes())
            report['branch_instrumentation']=branch_instrumentation
            # Keep the compact ranges as evidence, not a large duplicate AST.
            ast_path.unlink()
        variants = {}
        witness_sites=[]
        if original_only and target:
            from examples.online_summary.witness_trace import sites_for
            witness_sites=sites_for(candidates[0])
            report['witness_call_sites']=witness_sites
        for variant in (('original',) if original_only else ('original', 'summary')):
            root = directory/variant; root.mkdir()
            objects, hooks = [], {}
            for index, name in enumerate(names):
                selected = [c for c in candidates if c['file'] == name]
                cached = build/('baseline-' + str(index) + '.bc')
                is_target=bool(target and name==target['file'])
                call_sites=[s for s in witness_sites if s['file']==name]
                if not selected and not is_target and not call_sites and cached.exists():
                    objects.append(cached); continue
                original = source/name
                raw=original.read_bytes()
                if original_only and target:
                    from examples.online_summary.witness_trace import instrument as instrument_witness
                    raw,selected=instrument_witness(raw,selected,call_sites,
                        branch_instrumentation['body_start'] if is_target else None,
                        branch_instrumentation['conditions'] if is_target else ())
                elif is_target:
                    raw,selected=instrument_conditions(raw,selected,branch_instrumentation['conditions'])
                def direct_capture(candidate):
                    if candidate.get('c_stub_report') or '...' in candidate.get('signature',''):return True
                    try:
                        return_type(candidate)
                        for p in candidate['parameter_declarations']: type_info(p.get('resolved_type',p['c_type']))
                        return False
                    except ValueError:return True
                if selected and any(direct_capture(c) for c in selected):
                    from examples.online_summary.c_path_capture import instrument as instrument_c
                    def parse_tree(contents):
                        ast_source=root/(str(index)+'-ast-input.c')
                        ast_source.write_bytes(contents)
                        ast_file=root/(str(index)+'-ast.json')
                        remaining=deadline-time.monotonic()
                        if remaining<=0:raise TimeoutError('No budget for C call instrumentation')
                        flags=(source_cflags or {}).get(name,cflags)
                        with ast_file.open('w') as stream:
                            result=subprocess.run([clang,'-std=c11','-DODA_POLICY',
                                '-I'+str(klee_root/'include'),'-iquote',str(original.parent),
                                '-I'+str(Path(__file__).resolve().parents[2]/'include'),
                                '-include','klee/klee.h',*flags,'-fsyntax-only','-Xclang','-ast-dump=json',str(ast_source)],
                                stdout=stream,stderr=subprocess.PIPE,text=True,timeout=remaining)
                        if result.returncode:raise ValueError('C observation compile failed: '+result.stderr[-1600:])
                        tree=json.loads(ast_file.read_text());ast_file.unlink()
                        return tree
                    raw,mapping=instrument_c(raw,selected,bodies if variant=='summary' else {},parse_tree,original)
                else:
                    raw, mapping = instrument(raw, selected,
                        bodies if variant == 'summary' else {}, original)
                hooks.update(mapping)
                path = root/(str(index)+'.c')
                path.write_bytes(('#include <klee/klee.h>\n#line 1 '+json.dumps(str(original))+'\n').encode() + raw)
                bitcode = root/(str(index)+'.bc')
                flags = (source_cflags or {}).get(name, cflags)
                run([clang,'-std=c11','-O0','-g','-emit-llvm','-DODA_POLICY',
                    '-I'+str(Path(__file__).resolve().parents[2]/'include'),
                    '-I'+str(klee_root/'include'),'-iquote',original.parent,
                    *flags,'-c',path,'-o',bitcode],root/(str(index)+'.log'))
                objects.append(bitcode)
            module = root/'module.bc'
            run(['llvm-link-13',*objects,'-o',module], root/'link.log')
            run(['opt-13','-internalize','-internalize-public-api-list=main','-globaldce',
                 module,'-o',module],root/'opt.log')
            variants[variant]=(module,hooks)
        for index, test in enumerate(tests):
            row = dict(ktest=str(test), sha256=hashlib.sha256(Path(test).read_bytes()).hexdigest())
            report['tests'].append(row)
            try:
                original_test,witnesses=original_input_test(test,directory/'original-inputs')
                row['original_input_ktest']=str(original_test)
                row['summary_local_objects']=witnesses
                traces={}
                for variant,(module,hooks) in variants.items():
                    root=directory/variant/str(index);root.mkdir()
                    captures=root/'captures';captures.mkdir()
                    env={k:v for k,v in environment.items() if not k.startswith('ODA_ONLINE_') and k!='LD_PRELOAD'}
                    env['ODA_ENTRY_CONTEXT_DIR']=str(captures)
                    replay_limit=max(5,math.ceil(budget)) if original_only else 5
                    command=[klee,'--oda-online-generic-abi','--libc='+libc,'--external-calls=concrete',
                        '--output-source=false','--output-stats=false','--use-call-paths=false',
                        '--replay-ktest-file='+str(original_test if variant=='original' else test),
                        '--write-cov','--max-time='+str(replay_limit)+'s',
                        '--max-solver-time='+str(replay_limit if original_only else 2)+'s',
                        '--output-dir='+str(root/'klee'),module]
                    row[variant+'_command']=list(map(str,command))
                    run(command,root/'run.log',env)
                    log=(root/'run.log').read_text(errors='replace')
                    row[variant+'_target_branches']=[line for line in log.splitlines() if line.startswith('ODA_TARGET_BRANCH ')]
                    row[variant+'_target_switch_cases']=[line for line in log.splitlines() if line.startswith('ODA_TARGET_SWITCH_CASE ')]
                    if variant=='summary':
                        row['summary_case_counts'] = {c['key']: case_counts(log, c) for c in candidates}
                        row['summary_execution_counts']={c['key']:summary_execution_counts(log, c) for c in candidates}
                        row['fast_keys']=[c['key'] for c in candidates if
                            'ODA_RELATION_FAST '+c['key'] in log or
                            'ODA_WITNESS_FAST '+c['key']+':' in log]
                        row['summary_keys']=[c['key'] for c in candidates if (
                            row['summary_execution_counts'][c['key']]['modeled'] > 0
                            if c.get('exploration_domain') else 'ODA_C_STUB '+c['key']+':' in log)]
                    if (captures/'TRUNCATED').exists() or list((root/'klee').glob('*.err')) or any(
                            text in log for text in ('HaltTimer','replay count mismatch','KLEE: WARNING: replay')):
                        raise ValueError('Incomplete or failed '+variant+' concrete replay: '+str(root))
                    # A parent summary may legitimately remove calls to a child
                    # summary. Compare the composed observable boundary, not
                    # equality of the internal call sequence being simplified.
                    traces[variant]=normalize(captures.glob('entry-*.txt'),hooks,outermost_only=True)
                    (root/'trace.json').write_text(json.dumps(traces[variant],indent=2))
                    if target:
                        filename=str(source/target['file'])
                        expected_path=Path(filename).resolve()
                        resolved_names={}
                        covered=set()
                        for coverage in (root/'klee').glob('*.cov'):
                            for line in coverage.read_text().splitlines():
                                path,sep,number=line.rpartition(':')
                                if (not path or not sep or not number.isdigit() or
                                        not target['first_line']<=int(number)<=target['last_line']):
                                    continue
                                if path not in resolved_names:
                                    resolved_names[path]=Path(path).resolve()
                                if resolved_names[path]==expected_path: covered.add(int(number))
                        row[variant+'_target_lines']=sorted(covered)
                if original_only:
                    original_trace=traces['original']
                    gaps=sorted({gap for item in original_trace
                                 for gap in item.get('observation_gaps',[])})
                    if not original_trace:
                        row.update(status='unverified',reason='No candidate calls observed')
                    elif gaps:
                        row.update(status='unverified',reason='Original call-state observation is incomplete',
                                   observation_gaps=gaps)
                    else:
                        row.update(status='path_checked',calls=len(original_trace)//2,
                                   all_inputs_verified=False)
                else:
                    row.update(compare_traces(traces['original'],traces['summary']))
                    if not traces['original'] and not traces['summary'] and not row.get('fast_keys'):
                        row.update(status='original_only',reason='No substituted call executed on this input')
                if target and not original_only and row.get('status') in ('path_checked','original_only'):
                    if (row['original_target_lines']!=row['summary_target_lines'] or
                            row['original_target_branches']!=row['summary_target_branches'] or
                            row['original_target_switch_cases']!=row['summary_target_switch_cases']):
                        row.update(status='rejected',failure_kind='target_path_mismatch',
                                   reason='Original and summary replay cover different target lines')
                    elif not row['original_target_lines']:
                        row.update(status='unverified',reason='Target execution was not observed')
                if row['status'] in ('path_checked','original_only'): report['accepted_tests'].append(str(test))
                elif row['status']=='rejected': report['rejected_tests'].append(str(test))
                row['checked_at']=time.time()
            except (ValueError,OSError,TimeoutError,subprocess.TimeoutExpired) as exc:
                row.update(status='unverified',reason=str(exc))
                if time.monotonic() >= deadline:
                    break
        statuses={r.get('status') for r in report['tests']}
        report['status']='rejected' if 'rejected' in statuses else (
            'path_checked' if statuses and statuses<= {'path_checked','original_only'} and
            len(report['tests'])==len(tests) else 'unverified')
    except (ValueError,OSError,TimeoutError,subprocess.TimeoutExpired) as exc:
        report.update(reason=str(exc), status='unverified')
        if report['tests']:
            report['tests'][-1].setdefault('status','unverified')
            report['tests'][-1]['reason']=str(exc)
    report['unchecked_tests']=len(tests)-len(report['tests'])
    if report['rejected_tests']:
        report['status']='rejected'
    report['checked_fast_keys']=sorted({key for row in report['tests'] if row.get('status')=='path_checked'
        for key in row.get('fast_keys',[])})
    witness_keys={c['key'] for c in candidates if c.get('confirmed_witness')}
    report['checked_summary_keys']=sorted({key for row in report['tests'] if row.get('status')=='path_checked'
        for key in row.get('summary_keys',[]) if key not in witness_keys or key in row.get('fast_keys',[])})
    report['seconds']=time.monotonic()-started
    report['direction_replay'] = direction_replay_report(candidates, report)
    (directory/'report.json').write_text(json.dumps(report,indent=2))
    return report
