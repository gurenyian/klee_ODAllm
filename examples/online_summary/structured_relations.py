"""Source -> structured hypothesis -> compiled proof -> counterexample repair."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import time

from examples.online_summary.predicate_relations import solve_relations
from examples.online_summary.relation_spec import (Compiler, SCHEMA_HELP, parse_spec,
    repair_json_punctuation, apply_json_delimiter_edits)
from examples.online_summary.relation_verify import verify


class ResponseText(str):
    def __new__(cls, text, transport):
        value=super().__new__(cls,text)
        value.transport=transport
        return value


class RequestFailure(ValueError):
    pass


def _request_worker(connection, model, prompt, token_budget=None):
    try:
        # Configs are picklable; do not share an HTTP connection pool after fork.
        from llm_integration.llm_client import LLMConfig, OpenAICompatLLM
        if isinstance(model, LLMConfig): model = OpenAICompatLLM(model)
        if token_budget:
            from llm_integration.token_budget import install_budget_hooks
            install_budget_hooks(model._client._client, token_budget)
        # Request JSON-object transport in this isolated worker. Local parsing
        # and schema checks remain mandatory; this is not a strict-schema proof.
        os.environ['ODA_LLM_JSON']='1'
        transport=dict(requested='json_object',fallback=False)
        try:
            response = model.generate(prompt, system='Follow the supplied generation request. Return one valid JSON object only.')
        except Exception as exc:
            message=str(exc).lower()
            # Only an explicit format-capability rejection permits fallback;
            # authentication, balance and network failures are not retried here.
            if ('response_format' not in message or
                    not any(word in message for word in ('unsupported','not support','unknown parameter'))):
                raise
            os.environ['ODA_LLM_JSON']='0'
            transport.update(fallback=True,reason='Provider explicitly rejected response_format capability')
            response=model.generate(prompt,system='Return one valid JSON object only; no Markdown.')
        if getattr(model, '_chat_actual_parameters', None):
            transport['actual_chat_parameters']=model._chat_actual_parameters
        connection.send(('ok',response,transport))
    except Exception as exc:
        connection.send(('error',type(exc).__name__+': '+str(exc)[-1200:]))
    finally:
        connection.close()


def request(model, prompt, timeout):
    """A request (including client retries/fallback) cannot overrun its budget."""
    from llm_integration.llm_client import OpenAICompatLLM
    if isinstance(model, OpenAICompatLLM): model = model._cfg
    worker_python=os.environ.get('ODA_LLM_WORKER_PYTHON')
    token_budget=json.loads(os.environ['ODA_LLM_TOKEN_BUDGET']) if os.environ.get('ODA_LLM_TOKEN_BUDGET') else None
    if worker_python:
        from dataclasses import asdict
        script=str(Path(__file__).resolve().parents[2]/'llm_integration/request_worker.py')
        if os.name!='nt' and worker_python.lower().endswith('.exe'):
            script=subprocess.check_output(['wslpath','-w',script],text=True).strip()
            if token_budget:
                token_budget['ledger']=subprocess.check_output(
                    ['wslpath','-w',token_budget['ledger']],text=True).strip()
        try:
            completed=subprocess.run([worker_python,script],
                input=json.dumps(dict(config=asdict(model),prompt=prompt,token_budget=token_budget)),text=True,
                capture_output=True,timeout=max(.01,timeout))
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError('Configured model worker exceeded remaining budget') from exc
        if completed.returncode:
            raise RequestFailure('Configured model worker failed; exit='+str(completed.returncode))
        message=json.loads(completed.stdout)
        if message[0]!='ok': raise RequestFailure(message[1])
        return ResponseText(message[1],dict(message[2],worker='explicit_python_host'))
    context = multiprocessing.get_context('spawn')
    receiving, sending = context.Pipe(duplex=False)
    process = context.Process(target=_request_worker,args=(sending,model,prompt,token_budget))
    process.start(); sending.close()
    try:
        if not receiving.poll(max(0.01,timeout)):
            raise TimeoutError('Model request exceeded remaining budget')
        message = receiving.recv()
        status, value = message[:2]
        if status != 'ok': raise RequestFailure(value)
        return ResponseText(value,message[2])
    finally:
        if process.is_alive(): process.terminate()
        process.join(timeout=2)
        receiving.close()


def repair_feedback(validation):
    """Send evidence and obligations, not thousands of build/audit log lines."""
    if not validation:
        return validation
    compact = {k: validation[k] for k in (
        'status', 'failure_kind', 'reason', 'repeated_specification',
        'repair_instruction', 'language_capabilities', 'localization', 'repair_diagnosis',
        'guard_specification', 'rejected_checks', 'counterexample_read_errors', 'phase') if k in validation}
    compact['counterexamples'] = [
        {k: example[k] for k in ('decoded', 'detail') if k in example}
        for example in validation.get('counterexamples', [])[:3]]
    compact['repair_obligations'] = [
        'Derive a source-level predicate explaining the failing input CLASS; do not blacklist concrete witnesses.',
        'Separate domain validity from output computation. Nonempty storage is not proof of a valid element or successful operation.',
        'Check every source stopping/validity condition needed by the chosen partition, not just the final accumulated range.',
        'Preserve every source-written parameter on this partition, including pointer outputs and unchanged outputs on failure.',
        'For unsupported effects choose a useful source-derived partition that bypasses them; all other inputs run original code.',
        'Never infer universal input bounds from sampled outputs or target predicates. Guard any justified specialization at runtime.',
    ]
    return compact


def prompt_for(candidate, harness, feedback, solved, previous=None, validation=None):
    if validation and validation.get('failure_kind') in {'json_syntax','schema_error'}:
        return ('Repair ONLY the serialization/schema of the RAW RESPONSE below. Return one complete '
            'JSON object. Keep its intended algorithm, partition, constants and outputs; do not '
            'invent a new summary or replace it with an empty guard. Fix the reported delimiter, '
            'arity, names or types. The original failed text is included in full.\n'+SCHEMA_HELP+
            '\nPARAMETERS:\n'+json.dumps(candidate['parameter_declarations'])+
            '\nERROR AND LOCATION:\n'+json.dumps({k:validation[k] for k in ('reason','parse_error') if k in validation})+
            '\nRAW RESPONSE:\n'+validation.get('raw_response',''))
    validation = repair_feedback(validation)
    if candidate.get('relation_plan',{}).get('partitions'):
        return ('Serialize ONE useful partition of this semantic plan into the relation IR. '
            'Check the plan against source; the plan may contain mistakes. Strengthen its '
            'runtime guard as needed. Do not implement the complete function: the compiler '
            'automatically executes the original body outside guard/requires. In particular '
            'you may exclude whitespace/sign/prefix/error/overflow subcases if your guard '
            'checks their absence; you need not handle every possible input format. '
            'Do not use concrete witness strings as guards. Preserve all observed outputs '
            'on the chosen class. Explicitly account for every output pointer, including '
            'termination/end offsets. An input length is not a valid-element count: derive '
            'validity and the stopping position from source predicates before accumulating. '
            'Use source and integer ranges to derive safe bounds. '
            'A first fold can compute an index or validity flag; later folds/lets may use '
            'it; requires can reference all computed lets. Scalar-only formulas need no '
            'memory writes. select supports conditional mapping and, with explicit type, '
            'conditional loads. The verifier will provide actual counterexamples; propose '
            'the best source-justified hypothesis instead of rejecting because the residual '
            'function has unmodeled effects. Favor the compiler-observed call constants.\n'+
            SCHEMA_HELP+'\nPLAN (hypothesis):\n'+json.dumps(candidate['relation_plan'])+
            '\nPARAMETERS:\n'+json.dumps(candidate['parameter_declarations'])+
            '\nORIGINAL SOURCE:\n'+candidate.get('source','')+
            '\nCOMPILER-ACTIVE SOURCE:\n'+candidate.get('compiler_active_source','')+
            '\nCALLER:\n'+candidate.get('target_source','')+
            '\nCALL CONSTANTS:\n'+json.dumps(candidate.get('caller_constant_arguments',[]))+
            '\nCALLER OUTPUT REQUIREMENTS (not assumed inputs):\n'+json.dumps(solved)+
            '\nRUNTIME FEEDBACK:\n'+json.dumps(feedback)+
            '\nOBSERVED ENTRY STATES (samples, not universal preconditions):\n'+json.dumps(candidate.get('entry_contract'))+
            '\nPREVIOUS SPECIFICATION:\n'+json.dumps(previous)+
            '\nVERIFICATION/SCHEMA FEEDBACK (repair these errors):\n'+json.dumps(validation))
    return ('Derive a cheaper behavior relation for the candidate function from its SOURCE and '
        'the caller-observable needs. You do NOT rewrite its C body. Propose the structured '
        'specification below; a deterministic compiler emits guards, reads, writes, return and '
        'exact original fallback. Do not guess parser/algorithm semantics from the function name '
        'or signature. Avoid specializing to concrete example bytes or process addresses. '
        'For each target_goals predicate, use predicate_outcome_cases to distinguish true '
        'and false target outcomes and path_predicate_cases for required entry paths. Each '
        'alternative is a separate possible route; do not conjoin alternatives. Follow '
        'caller_context call-site actual/formal bindings before proposing a source-backed '
        'input guard and output relation for this candidate. An unresolved inverse is a '
        'missing derivation, not permission to assume the desired output. '
        'Target predicates describe desired coverage, never assumed entry facts. Preserve all '
        'parameter memory and return values on your guard, including failure outputs. The proof '
        'checks every symbolic value in the bounded domain, rejects executed unknown effects and '
        'records concrete counterexamples. Scope fast paths away from unmodeled TLS/allocation '
        'effects using justified guards; outside guards original code runs. A supported relation '
        'need not cover the whole function. You must DISCOVER an applicability guard; '
        'it does not need to be implied by the caller or observed entry state. A guard is an '
        'executable if-condition, NOT an assumption that deletes other inputs. You may choose '
        'a source-defined input class/range that bypasses complex branches and prove a cheap '
        'relation only there; all other classes run the original function. Do not reject a '
        'function merely because its full behavior includes unsupported error/state paths. '
        'In particular, bounded valid-input partitions can exclude error/overflow paths when '
        'their validity is CHECKED in the guard, and type bounds can justify removing repeated '
        'checks. This is precisely the requested synthesis task, not prohibited specialization. '
        'Caller-specific specialization IS allowed when its '
        'condition is checked by the runtime guard; it is not a claim about every call. '
        'Removing per-element forks counts as simplification even when a bounded loop remains: '
        'for example an accumulator increment conditional on P can use an added Boolean 0/1 '
        'when this preserves types and effects. A bitwise classification fold need not find a '
        'closed form for the whole array to reduce symbolic branching. '
        'Bounds must follow source arithmetic, caller constraints '
        'and target needs; do not arbitrarily select a trivial empty/single-value domain to pass. '
        'Your reduction must remove real work (repeated decisions, iterations or expensive checks); '
        'do not restate the original algorithm with renamed locals. C promotion, signed overflow, '
        'unsigned wrap, end pointers and unchanged storage matter. Use casts to appropriate '
        'wide unsigned or signed types when the source-derived range proves the calculation. '
        'Implement ONE useful partition from the semantic plan first; you may strengthen its '
        'runtime guard to make the relation simpler and verifiable. Do not try to implement '
        'the entire parser/algorithm or all planned partitions. A guard fold can aggregate '
        'byte predicates using &/| without per-byte short circuit. A fold CAN implement '
        'bounded searches and conditional updates: select changes the accumulator according '
        'to a predicate, and a second fold may use the computed index as its end. For example '
        'a first-match-index fold starts at the bound and keeps its old accumulator after '
        'the first match. Early break is unnecessary. Alternatively strengthen a guard to '
        'require a homogeneous input class and use a simple arithmetic fold. '
        'Absence of solved caller goals does NOT prohibit a source-derived relation; use the '
        'candidate source and caller source directly and let the verifier decide correctness. '
        'No-pointer/scalar-return functions use memory:{} and writes:[]; these are supported. '
        'No independent symbolic outputs or arbitrary assume predicates: expressions bind outputs '
        'deterministically, so input totality is structural.\n'+SCHEMA_HELP+
        '\nCANDIDATE:\n'+json.dumps({k:candidate.get(k) for k in (
            'key','signature','parameter_declarations','source','support_sources','dependency_context',
            'target_source','target_goals','caller_context','effect_inventory','measured_cost','entry_contract',
            'compiler_active_source','compiler_context_status','relation_plan','caller_constant_arguments')})+
        '\nSOLVED CALLER OUTPUT REQUIREMENTS (not an input relation):\n'+json.dumps(solved)+
        '\nHARNESS:\n'+harness+'\nRUNTIME/COVERAGE FEEDBACK:\n'+json.dumps(feedback)+
        ('\nPREVIOUS SPECIFICATION:\n'+json.dumps(previous)+
         '\nVERIFICATION FEEDBACK AND COUNTEREXAMPLES:\n'+json.dumps(validation)+
         '\nRepair the SPECIFICATION using this evidence. For a mismatch correct the relation '
         'or derive a justified input partition. For timeout reduce proof complexity with a '
         'source-derived guard relevant to caller targets; never claim a timeout is proof. '
         'For unsupported effects retain original on that partition. Explain the correction.'
         if validation is not None else ''))


def semantic_changes(before, after, path=''):
    """JSON paths actually changed, excluding prose-only edits."""
    if before == after:return []
    if isinstance(before,dict) and isinstance(after,dict):
        return [p for k in sorted(before.keys()|after.keys())
                if k not in {'reason','reduction'} for p in semantic_changes(before.get(k),after.get(k),path+'/'+k)]
    if isinstance(before,list) and isinstance(after,list) and len(before)==len(after):
        return [p for i,(a,b) in enumerate(zip(before,after)) for p in semantic_changes(a,b,path+'/'+str(i))]
    return [path or '/']


def parse_candidate_response(response, attempt, row, candidate, request_fn, model, remaining):
    """Two separate format repairs, with edit-only escalation on repetition."""
    seen=set(); rows=[]
    for repair_no in range(3):
        try:
            return parse_spec(response)
        except json.JSONDecodeError as error:
            repair=repair_json_punctuation(response)
            if repair is not None:
                (attempt/'syntax-repair.json').write_text(json.dumps(repair,indent=2),encoding='utf-8')
                (attempt/'syntax-repaired-response.txt').write_text(repair['response'],encoding='utf-8')
                row['syntax_repair']={k:v for k,v in repair.items() if k!='response'}
                return parse_spec(repair['response'])
            # Use the exact parser document so offsets also work with fenced responses.
            document=error.doc
            digest=hashlib.sha256(document.encode()).hexdigest()
            repeated=digest in seen; seen.add(digest)
            if repair_no==2 or remaining()<2:
                row['format_exhausted']=True
                row['format_stop_reason']='format_attempt_limit' if repair_no==2 else 'budget_exhausted'
                raise
            directory=attempt/('format-'+str(repair_no+1)); directory.mkdir()
            feedback=dict(failure_kind='json_syntax',raw_response=document,reason=str(error),
                parse_error=dict(line=error.lineno,column=error.colno,offset=error.pos))
            if repeated:
                prompt=('Return JSON with edits:[{offset:integer,delete:string,insert:string}]. '
                    'The previous full-response repair repeated the identical invalid text. '
                    'Give 1..8 explicit delimiter edits instead. Offsets are zero-based Unicode '
                    'character positions in the exact RAW RESPONSE, not bytes. Only []{}:, '
                    'may be inserted/deleted outside strings. Preserve every value, identifier '
                    'and operator. Do not return the complete specification.\nERROR:\n'+str(error)+
                    '\nRAW RESPONSE:\n'+document)
            else:
                prompt=prompt_for(candidate,'',{},None,None,feedback)
            (directory/'prompt.txt').write_text(prompt,encoding='utf-8')
            started=time.monotonic()
            reply=request_fn(model,prompt,min(30,remaining()-1))
            (directory/'response.txt').write_text(reply,encoding='utf-8')
            entry=dict(strategy='delimiter_edits' if repeated else 'reserialize',
                       repeated_input=repeated,input_sha256=digest,seconds=time.monotonic()-started,
                       transport=getattr(reply,'transport',{'requester':'custom'}))
            rows.append(entry); row['format_repairs']=rows
            if repeated:
                try:
                    response=apply_json_delimiter_edits(document,json.loads(reply))
                except (ValueError,TypeError,KeyError,AttributeError) as exc:
                    entry['error']=str(exc)
                    response=document
                else:
                    (directory/'edited-response.txt').write_text(response,encoding='utf-8')
            else:
                response=reply


def repair_route(validation):
    """Select next work from evidence, never from a function name or test input."""
    if not validation:return 'generate', 'Generate a source-backed partial relation.'
    kind=validation.get('failure_kind','')
    reason=validation.get('reason','').lower()
    if kind=='request_error':
        if any(x in reason for x in ('402','401','403','api key','unauthorized','insufficient balance')):
            return 'stop_service', 'Service authorization/balance failure; do not repeat requests.'
        return 'retry_request', 'Retry the transient request within the remaining budget.'
    if validation.get('format_exhausted'):
        return 'replan', 'Discard the malformed serialization; rebuild from source and the last parseable spec. Preserve historical counterexamples.'
    if kind in {'solver_timeout','incomplete_proof','budget_exhausted'}:
        return 'simplify_proof', 'No mismatch was proved. Propose a simpler source-derived guarded partition or equivalent simpler expressions; do not repair arbitrary solver witness values as counterexamples.'
    if kind in {'verification_setup_error','counterexample_artifact_error'}:
        return 'stop_infrastructure', 'Keep source/build/artifact evidence; do not invent a different relation to hide infrastructure failures.'
    if kind in {'empty_guard','unsupported_relation','unsupported_effect'} or validation.get('repeated_specification'):
        return 'change_partition', 'Use a different nonempty source-backed partition or strengthen a justified guard; retain original fallback and all observed outputs.'
    if kind in {'json_syntax','schema_error','compile_error'}:
        return 'repair_schema', 'Fix the exact format/type/compiler diagnostic while preserving intended behavior and historical repair obligations.'
    return 'repair_relation', 'Use actual failing inputs and source predicates to repair the relation; rerun history before full proof.'


def control_json(response, kind):
    text=response.strip()
    if text.startswith('```'):text=text.split('\n',1)[1].rsplit('```',1)[0]
    value=json.loads(text)
    if not isinstance(value,dict):raise ValueError('Expected '+kind+' object')
    alias='kind' not in value and value.get('type')==kind
    if alias:value=dict(value,kind=kind)
    if value.get('kind')!=kind or ('type' in value and value['type'] not in {kind,'json_object'}):
        raise ValueError('Expected '+kind+' discriminator without conflicts')
    if kind=='relation_plan' and not isinstance(value.get('partitions'),list):
        raise ValueError('relation_plan requires partitions array')
    if kind=='repair_diagnosis' and not isinstance(value.get('target_paths',[]),list):
        raise ValueError('repair_diagnosis target_paths must be an array')
    return value,alias


def repair_control_response(response, kind, directory, request_fn, model, remaining):
    """The same bounded protocol repair for plans and diagnoses."""
    directory.mkdir(parents=True,exist_ok=True); evidence=[]
    for index in range(3):
        try:
            value,alias=control_json(response,kind)
            (directory/'normalized.json').write_text(json.dumps(value,indent=2),encoding='utf-8')
            return value,dict(alias='type -> kind' if alias else None,repairs=evidence)
        except (ValueError,TypeError) as exc:
            row=dict(error=str(exc),response_sha256=hashlib.sha256(response.encode()).hexdigest())
            evidence.append(row)
            (directory/'errors.json').write_text(json.dumps(evidence,indent=2),encoding='utf-8')
            if index==2 or remaining()<2:raise
            prompt=('Repair the control JSON protocol only. Return kind="'+kind+'"; '
                'relation_plan requires partitions array; repair_diagnosis uses target_paths array. '
                'Preserve source-derived observations and obligations. Do not invent facts. '
                'Return a complete valid JSON object.\nERROR:\n'+str(exc)+'\nRAW RESPONSE:\n'+response)
            (directory/f'repair-{index+1}-prompt.txt').write_text(prompt,encoding='utf-8')
            response=request_fn(model,prompt,min(20,remaining()-1))
            (directory/f'repair-{index+1}-response.txt').write_text(response,encoding='utf-8')


def staged_verify(verify_fn, candidate, spec, source, build, names, directory,
                  clang, klee, klee_root, cflags, source_cflags, budget, history):
    started=time.monotonic(); phases=[]
    common=(candidate,spec,source,build,names)
    sequence=[('guard','reachable')]+([('regression','regression_passed')] if history else [])+[('full','verified')]
    for phase,expected in sequence:
        left=budget-(time.monotonic()-started)
        if left<1:
            result=dict(status='unverified',failure_kind='budget_exhausted',reason='No budget for '+phase,phase=phase)
            (directory/phase).mkdir(parents=True,exist_ok=True)
            (directory/phase/'verification.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        else:
            # Leave most proof time for equivalence; no phase extends the cap.
            cap=min(left,12 if phase!='full' else left)
            result=verify_fn(*common,directory/phase,clang,klee,klee_root,cflags,source_cflags,
                             budget=cap,phase=phase,replay_cases=history if phase=='regression' else None)
        phases.append(dict(phase=phase,status=result['status'],report=str(directory/phase/'verification.json')))
        if result['status']!=expected:break
    return dict(result,stages=phases,staged_seconds=time.monotonic()-started,
                regression_skip_reason='no historical counterexamples' if not history else None)


def synthesize(candidate, harness, feedback, source, build, names, directory, model,
               clang, klee, klee_root, cflags=(), source_cflags=None, budget=90,
               max_attempts=3, requester=None, verifier=None, verification_budget=45, solver_timeout=10,
               request_budget=45, planning_budget=60, repair_attempts=2,
               validation_mode='bounded_equivalence'):
    if validation_mode not in ('bounded_equivalence', 'ktest_paths'):
        raise ValueError('Unknown summary validation mode: ' + validation_mode)
    start=time.monotonic(); directory=Path(directory); directory.mkdir(parents=True,exist_ok=True)
    request_fn, verify_fn = requester or request, verifier or verify
    if solver_timeout != 10:
        from functools import partial
        verify_fn = partial(verify_fn, solver_timeout=solver_timeout)
    candidate.pop('input_relation_verification',None)
    report=dict(status='not_generated',candidate=candidate['key'],attempts=[],budget_seconds=budget,
        verification_budget_seconds=verification_budget, solver_timeout_seconds=solver_timeout,
        request_budget_seconds=request_budget, planning_budget_seconds=planning_budget,
        primary_attempt_limit=max_attempts, repair_reserve_limit=repair_attempts, transitions=[],
        validation_mode=validation_mode,
        generation='model-proposed structured relation; no algorithm template selection',
        response_contract='JSON-object requested in production worker; local schema validation and raw-response repair',
        lifecycle=dict(generated=False,verified=False,loaded=False,fast_path_executed=False))
    prior=candidate.get('structured_relation_report') or {}
    previous=prior.get('last_spec') or prior.get('spec')
    validation=prior.get('last_feedback')
    checked_specs=dict(prior.get('failed_specifications',{}))
    history=list(prior.get('counterexample_history',[]))
    last_semantic_feedback=prior.get('last_semantic_feedback')
    seen_failures={}
    request_failures=0
    replan_count=0
    def persist():
        report.update(seconds=time.monotonic()-start,last_feedback=validation,
                      last_semantic_feedback=last_semantic_feedback,counterexample_history=history)
        candidate['structured_relation_report']=report
        (directory/'report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    partition_index=0
    if not candidate.get('compiler_active_source'):
        try:
            flags=(source_cflags or {}).get(candidate['file'],cflags)
            result=subprocess.run([clang,*flags,'-E','-P',str(Path(source)/candidate['file'])],
                capture_output=True,text=True,timeout=max(0.1,min(10,budget)))
            if result.returncode: raise ValueError(result.stderr[-1000:])
            match=re.search(r'\b'+re.escape(candidate['name'])+r'\s*\([^;{}]*\)\s*\{',result.stdout)
            if not match: raise ValueError('Preprocessed definition not located')
            begin=result.stdout.index('{',match.start()); level=1; end=begin+1
            while level and end<len(result.stdout):
                level+=(result.stdout[end]=='{')-(result.stdout[end]=='}'); end+=1
            candidate['compiler_active_source']=result.stdout[match.start():end]
            candidate['compiler_context_status']='compiler-active preprocessed definition; braces in literals may limit extraction'
            (directory/'compiler-active.c').write_text(candidate['compiler_active_source'],encoding='utf-8')
        except (ValueError,OSError,subprocess.TimeoutExpired) as exc:
            candidate['compiler_context_status']='unavailable: '+str(exc)[-1200:]
    solved=solve_relations(candidate,feedback)
    candidate['solved_output_relations']=solved
    candidate['caller_constant_arguments']=[site.get('constant_arguments',{})
        for goal in candidate.get('target_relation_analysis',{}).get('goals',[])
        for site in goal.get('call_sites',[]) if site.get('constant_arguments')]
    candidate['caller_constant_arguments']=list({json.dumps(v,sort_keys=True):v
        for v in candidate['caller_constant_arguments']}.values())
    (directory/'caller-relations.json').write_text(json.dumps(solved,indent=2),encoding='utf-8')
    # Separate semantic discovery from serialization into the executable IR.
    # The plan is a model hypothesis, never an assumption or a proof fact.
    planning_prompt=('Analyze the candidate SOURCE and CALLER and propose an on-demand partial '
        'behavior summary. This is semantic planning, NOT C code generation. Return JSON with '
        'kind="relation_plan", observations, partitions (each with runtime_guard, input_output_relation, '
        'source_justification, removed_work), residual_domain and unknown_effects. '
        'Find a broad nonempty input class on which expensive decisions/checks/iterations can be '
        'replaced by simpler expressions. The guard is checked at runtime; it does NOT need to '
        'hold for every caller input or the currently captured state. The original function '
        'executes for all other inputs. Thus arbitrary caller inputs do not prohibit a partial '
        'summary, and complicated error paths do not prohibit a success-domain summary. '
        'Read each source branch and identify which can be decided once from entry properties '
        'or a cheap aggregated validity predicate. Range proofs may eliminate repeated checks; '
        'Boolean arithmetic may remove per-element branches; algebra may summarize loops. '
        'A loop doing cheap arithmetic can remain when costly checks disappear. Derive the '
        'guard/range and return/memory relations yourself; do not require the user to supply '
        'input constraints. Prefer domains useful to the caller goals. Preserve original '
        'outputs, end offsets and unchanged storage. If no partition can be justified, give '
        'specific missing semantics instead of merely listing full-function complexity.\n'
        'SOURCE:\n'+candidate.get('compiler_active_source',candidate.get('source',''))+
        '\nDECLARATION AND ORIGINAL SOURCE:\n'+candidate.get('source','')+
        '\nDIRECT CALLEES:\n'+json.dumps(candidate.get('support_sources',{}))+
        '\nCALLER:\n'+candidate.get('target_source','')+
        '\nCOMPILER-EXTRACTED CONSTANT ACTUAL ARGUMENTS (do not invent other caller values):\n'+
        json.dumps(candidate['caller_constant_arguments'])+
        '\nCALLER REQUIREMENTS:\n'+json.dumps(solved)+
        '\nOBSERVED ENTRY STATES (samples, not universal preconditions):\n'+json.dumps(candidate.get('entry_contract'))+
        '\nCOVERAGE/RUNTIME FEEDBACK:\n'+json.dumps(feedback)+
        '\nPREVIOUS FAILED SPECIFICATION:\n'+json.dumps(previous)+
        '\nREPAIR OBLIGATIONS AND COUNTEREXAMPLES:\n'+json.dumps(repair_feedback(validation)))
    (directory/'plan-prompt.txt').write_text(planning_prompt,encoding='utf-8')
    planned=time.monotonic()
    try:
        remaining=budget-(planned-start)
        if remaining<2: raise TimeoutError('No budget for semantic planning')
        report['planning_request_budget_seconds']=min(planning_budget,remaining-1)
        response=request_fn(model,planning_prompt,report['planning_request_budget_seconds'])
        report['planning_transport']=getattr(response,'transport',{'requester':'custom'})
        (directory/'plan-response.txt').write_text(response,encoding='utf-8')
        plan,normalization=repair_control_response(response,'relation_plan',directory/'plan-protocol',
            request_fn,model,lambda:budget-(time.monotonic()-start))
        report['plan_normalization']=normalization
        (directory/'plan-normalized.json').write_text(json.dumps(plan,indent=2),encoding='utf-8')
        candidate['relation_plan']=plan
        report['semantic_plan']=plan
    except (ValueError,TypeError,OSError,TimeoutError,EOFError) as exc:
        report['semantic_plan_error']=str(exc)[-1500:]
        # Do not silently retain a stale plan from a previous generation round.
        candidate.pop('relation_plan',None)
        if repair_route(dict(failure_kind='request_error',reason=str(exc)))[0]=='stop_service':
            validation=dict(status='unverified',failure_kind='request_error',reason=str(exc))
            report['stop_reason']='stop_service';persist()
            return None,report['seconds'],str(exc)
    report['planning_seconds']=time.monotonic()-planned
    persist()
    for number in range(1,max_attempts+repair_attempts+1):
        remaining=budget-(time.monotonic()-start)
        if remaining<2:
            report.update(status='budget_exhausted'); break
        attempt=directory/('attempt-'+str(number)); attempt.mkdir()
        action,instruction=repair_route(validation)
        if action in {'stop_service','stop_infrastructure'}:
            report['stop_reason']=action;break
        if action=='retry_request':
            request_failures+=1
            if request_failures>1:report['stop_reason']='request_retry_exhausted';break
        row=dict(number=number,repair_reserve=number>max_attempts); report['attempts'].append(row)
        transition=dict(attempt=number,action=action,from_failure=(validation or {}).get('failure_kind'),
                        remaining_seconds=remaining,instruction=instruction)
        report['transitions'].append(transition)
        if action in {'change_partition','replan'}:
            partitions=report.get('semantic_plan',candidate.get('relation_plan',{})).get('partitions',[])
            partition_index+=1
            if action!='replan' and partition_index<len(partitions):
                candidate['relation_plan']=dict(candidate['relation_plan'],partitions=[partitions[partition_index]])
            else:
                candidate['relation_plan']=dict(kind='relation_plan',partitions=[],
                    instruction='Discover a different source-derived input partition; do not repeat failed serialization or relations.')
                if replan_count<2 and remaining>5:
                    replan_count+=1
                    replan_prompt=(planning_prompt+'\nLATEST REPAIR EVIDENCE:\n'+json.dumps(repair_feedback(validation))+
                        '\nLAST PARSEABLE SPEC:\n'+json.dumps(previous)+'\nNEXT ACTION:\n'+instruction)
                    (attempt/'replan-prompt.txt').write_text(replan_prompt,encoding='utf-8')
                    try:
                        response=request_fn(model,replan_prompt,min(planning_budget,budget-(time.monotonic()-start)-1))
                        (attempt/'replan-response.txt').write_text(response,encoding='utf-8')
                        plan,normalization=repair_control_response(response,'relation_plan',attempt/'replan-protocol',
                            request_fn,model,lambda:budget-(time.monotonic()-start))
                        candidate['relation_plan']=plan;report['semantic_plan']=plan;partition_index=0
                        row['replanning']=dict(status='accepted',normalization=normalization)
                    except (ValueError,TypeError,OSError,TimeoutError,EOFError) as exc:
                        row['replanning']=dict(status='failed',reason=str(exc))
                        if isinstance(exc,RequestFailure) and repair_route(dict(failure_kind='request_error',reason=str(exc)))[0]=='stop_service':
                            validation=dict(status='unverified',failure_kind='request_error',reason=str(exc))
                            report['stop_reason']='stop_service';persist();break
            report.setdefault('partition_switches',[]).append(dict(attempt=number,reason=action))
        if validation:
            if action=='replan':
                validation=dict(last_semantic_feedback or {},failure_kind='format_restart',
                    reason='Serialization repair stagnated; regenerate from source and last parseable specification',
                    counterexamples=history)
            validation=dict(validation,repair_instruction=instruction)
            if action=='simplify_proof':validation.pop('repair_diagnosis',None)
        remaining=budget-(time.monotonic()-start)
        persist()
        if remaining<2:
            report['status']='budget_exhausted';row['status']='budget_exhausted_after_replan';break
        if validation and validation.get('counterexamples') and not validation.get('repeated_specification') and remaining>20:
            diagnosis_prompt=(
                'Diagnose the failed relation before rewriting it. Return JSON only with '
                'kind="repair_diagnosis", failed_binding, target_paths (JSON pointers into the failed spec), source_condition, concrete_explanation, '
                'proposed_relation_change, and applicability_change. Trace the counterexample '
                'through the measured intermediate values and dependency cone. Compare original '
                'loop termination and summary accumulation/index semantics. Identify the first '
                'semantic discrepancy; do not merely restate the assertion. Preserve all outputs. '
                'Do not blacklist witness bytes or invent caller constraints. Your diagnosis '
                'is a hypothesis and the repaired relation must still pass verification.\nSOURCE:\n'+
                candidate.get('source','')+'\nFAILED SPEC:\n'+json.dumps(previous)+
                '\nEVIDENCE:\n'+json.dumps(repair_feedback(validation)))
            (attempt/'diagnosis-prompt.txt').write_text(diagnosis_prompt,encoding='utf-8')
            diagnosis_started=time.monotonic()
            try:
                response=request_fn(model,diagnosis_prompt,min(15,remaining-15))
                row['diagnosis_transport']=getattr(response,'transport',{'requester':'custom'})
                (attempt/'diagnosis-response.txt').write_text(response,encoding='utf-8')
                diagnosis,normalization=repair_control_response(response,'repair_diagnosis',attempt/'diagnosis-protocol',
                    request_fn,model,lambda:budget-(time.monotonic()-start))
                row['diagnosis_normalization']=normalization
                validation=dict(validation,repair_diagnosis=diagnosis)
            except (ValueError,TypeError,OSError,TimeoutError,EOFError) as exc:
                (attempt/'diagnosis-error.txt').write_text(str(exc),encoding='utf-8')
                row['diagnosis_error']=str(exc)
                if isinstance(exc,RequestFailure) and repair_route(dict(failure_kind='request_error',reason=str(exc)))[0]=='stop_service':
                    validation=dict(status='unverified',failure_kind='request_error',reason=str(exc))
                    report['stop_reason']='stop_service';persist();break
            row['diagnosis_seconds']=time.monotonic()-diagnosis_started
            remaining=budget-(time.monotonic()-start)
            if remaining<2:
                row['status']='budget_exhausted_after_diagnosis'
                report.update(status='budget_exhausted');break
        prompt=prompt_for(candidate,harness,feedback,solved,previous,validation)
        if validation_mode=='ktest_paths':
            prompt += ('\nVALIDATION WORKFLOW: This proposal is compiled and used provisionally in a new '
                'offline KLEE process. After that process exits, only its generated KTests and prior '
                'failing KTests are differentially replayed on actual original and summary call states. '
                'There is no pre-execution arbitrary-input equivalence proof. Repair the supplied '
                'counterexample from its actual entry memory and observed outputs; do not blacklist '
                'witnesses. Keep runtime guard and exact original fallback; never invent harness assumptions.')
        (attempt/'prompt.txt').write_text(prompt,encoding='utf-8')
        requested=time.monotonic()
        response=None
        try:
            response=request_fn(model,prompt,min(request_budget,remaining-1))
            row['transport']=getattr(response,'transport',{'requester':'custom'})
            row['request_seconds']=time.monotonic()-requested
            (attempt/'response.txt').write_text(response,encoding='utf-8')
            spec=parse_candidate_response(response,attempt,row,candidate,request_fn,model,
                lambda:budget-(time.monotonic()-start))
            row['changed_spec_paths']=semantic_changes(previous,spec)
            targets=(validation or {}).get('repair_diagnosis',{}).get('target_paths',[])
            if isinstance(targets,list) and targets:
                row['repair_target_changes']={p:any(p==change or change.startswith(p+'/') or p.startswith(change+'/')
                    for change in row['changed_spec_paths']) for p in targets if isinstance(p,str) and p.startswith('/')}
                # Do not trust a claimed repair that changes only unrelated
                # nodes. The model may explicitly revise its diagnosis next.
                if row['repair_target_changes'] and not any(row['repair_target_changes'].values()):
                    validation=dict(validation,repair_instruction='None of the diagnosed target_paths changed. Repair those nodes or revise the diagnosis with source evidence.',
                                    repeated_specification=True)
                    row.update(status='repair_not_applied',verification=validation)
                    (attempt/'spec.json').write_text(json.dumps(spec,indent=2),encoding='utf-8')
                    (attempt/'feedback.json').write_text(json.dumps(validation,indent=2),encoding='utf-8')
                    persist()
                    continue
            previous=spec; report['last_spec']=spec
            body=Compiler(candidate,spec).compile(trace=True)
            report['lifecycle']['generated']=True
            (attempt/'spec.json').write_text(json.dumps(spec,indent=2),encoding='utf-8')
            (attempt/'body.c').write_text(body,encoding='utf-8')
            if validation_mode == 'ktest_paths':
                # A provisional exploration candidate, never a proof certificate.
                # Compile/link follows in the caller. Semantic checking uses only
                # KTests produced by the subsequent main KLEE process.
                validation=dict(status='pending_ktests', phase='after_policy_exit',
                    scope='concrete generated KTests and observed calls only',
                    all_inputs_verified=False)
                candidate['input_relation_verification']=validation
                candidate['input_relation_spec']=dict(spec,status='provisional',kind='structured_relation_v1')
                row.update(status='provisional',verification=validation)
                report.update(status='provisional',accepted_attempt=number,spec=spec,
                    body_sha256=hashlib.sha256(body.encode()).hexdigest(),
                    runtime_domain=dict(required=True),stop_reason='awaiting_generated_ktests')
                persist()
                return body,report['seconds'],None
            remaining=budget-(time.monotonic()-start)
            semantic_spec={k:spec.get(k) for k in ('version','scalars','memory','guard','lets','requires','writes','result')}
            fingerprint=hashlib.sha256(json.dumps(semantic_spec,sort_keys=True).encode()).hexdigest()
            cached=checked_specs.get(fingerprint)
            limits=dict(verification_budget=verification_budget,solver_timeout=solver_timeout)
            if cached and (cached['status']=='rejected' or cached.get('proof_limits')==limits):
                validation=dict(cached, repeated_specification=True,
                    repair_instruction='This same semantic specification already failed. Change the relation or a justified guard; changing prose does not repair it.')
            else:
                validation=staged_verify(verify_fn,candidate,spec,source,build,names,attempt/'verification',
                    clang,klee,klee_root,cflags,source_cflags,min(verification_budget,max(0,remaining)),history)
                validation['proof_limits']=limits
                checked_specs[fingerprint]=validation
            for example in validation.get('counterexamples',[]):
                if example.get('objects') and not any(h.get('objects')==example['objects'] for h in history):
                    history.append(example)
            report['counterexample_history']=history
            report['failed_specifications']={k:v for k,v in checked_specs.items() if v['status']!='verified'}
            row.update(status=validation['status'],verification=validation)
            last_semantic_feedback=validation
            candidate['input_relation_verification']=validation
            if validation['status']=='verified':
                report['runtime_domain']=validation.get('runtime_domain',{})
                candidate['input_relation_spec']=dict(spec,status='bounded_verified',kind='structured_relation_v1')
                report.update(status='verified',accepted_attempt=number,
                    body_sha256=hashlib.sha256(body.encode()).hexdigest(),spec=spec)
                report['lifecycle']['verified']=True
                report['seconds']=time.monotonic()-start
                candidate['structured_relation_report']=report
                report['stop_reason']='verified';persist()
                return body,report['seconds'],None
        except (ValueError, TypeError, KeyError, OSError, TimeoutError, EOFError) as exc:
            validation=dict(status='rejected',reason=type(exc).__name__+': '+str(exc)[-2000:])
            if isinstance(exc,(RequestFailure,TimeoutError,EOFError,OSError)):
                validation.update(status='unverified',failure_kind='request_error')
            elif isinstance(exc,json.JSONDecodeError):
                validation.update(failure_kind='json_syntax',raw_response=exc.doc,
                    parse_error=dict(line=exc.lineno,column=exc.colno,offset=exc.pos,
                        excerpt=exc.doc[max(0,exc.pos-100):exc.pos+100],
                        location_basis='JSON document after removing optional code fence'))
            elif response is not None:
                validation.update(failure_kind='schema_error',raw_response=response)
            else:
                validation.update(status='unverified',failure_kind='request_error')
            if 'Model cannot derive relation' in str(exc):
                validation['failure_kind']='unsupported_relation'
                validation['language_capabilities']=(
                    'Scalar-only formulas are valid (memory={}, writes=[]). select supports conditional '
                    'mapping and conditional loads with explicit result type; folds support bounded '
                    'first-match indices and multiple folds via lets. requires is a guard after lets '
                    'and can reference every computed local, including lengths/offsets/validity flags. '
                    'A guard may restrict a valid input class and numeric length to exclude overflow '
                    'or unsupported effects. You do not have to model the entire original algorithm. '
                    'Try one partition from the semantic plan, strengthened if necessary, and let the '
                    'original-code verifier judge it. The missing existing entry constraint is not a barrier.')
            row.update(status='request_or_schema_error',request_seconds=time.monotonic()-requested,verification=validation)
        (attempt/'feedback.json').write_text(json.dumps(validation,indent=2),encoding='utf-8')
        if row.get('format_exhausted'):
            validation=dict(validation,format_exhausted=True)
        failure_key=hashlib.sha256(json.dumps(dict(kind=validation.get('failure_kind'),
            spec=previous,raw=validation.get('raw_response')),sort_keys=True).encode()).hexdigest()
        seen_failures[failure_key]=seen_failures.get(failure_key,0)+1
        row['same_failure_count']=seen_failures[failure_key]
        persist()
        if seen_failures[failure_key]>=3:
            report['stop_reason']='stagnation_after_strategy_changes';break
    report.setdefault('stop_reason','budget_exhausted' if report['status']=='budget_exhausted' else 'attempts_and_repair_reserve_exhausted')
    report.update(status=report['status'] if report['status']=='budget_exhausted' else 'unverified',
                  seconds=time.monotonic()-start,last_feedback=validation)
    candidate['structured_relation_report']=report
    persist()
    return None,report['seconds'],(validation or {}).get('reason','No verified structured relation within budget')
