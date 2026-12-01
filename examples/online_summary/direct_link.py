"""Offline same-signature body replacement with feedback between KLEE runs."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env
from oda_commit import Runner, default_config, save
from examples.online_summary.run import execute_klee
from examples.online_summary.checkpoint import CheckpointKleeRun
from examples.online_summary.direct_effects import validate_effects
from examples.online_summary.target_goals import backward_predicate_context
from examples.online_summary.input_relations import prepare as prepare_input_relations
from examples.online_summary.input_relations import synthesize as synthesize_input_relation
from examples.online_summary.structured_relations import synthesize as synthesize_structured_relation
from examples.online_summary.structured_relations import request as request_model
from examples.online_summary.relation_feedback import original_feedback, has_uncovered_goal
from examples.online_summary.entry_contract import (collect as collect_entry_contracts,
    prompt_context as entry_prompt_context, capture_body, parse_capture)
from examples.online_summary.ktest_validation import validate as validate_ktests
from examples.online_summary.ktest_validation import original_input_test
from examples.online_summary.relation_spec import return_type, type_info
from examples.online_summary.direction_models import (direction_obligations, modeling_report,
    case_counts, needs_direction_repair, summary_execution_counts)


def interface_error(candidate, structured=False):
    """Keep unsupported candidates in the ledger instead of silently dropping them."""
    # Offline C replacement preserves the actual declaration and is checked by
    # the compiler. The relation IR's type vocabulary is NOT a C interface gate.
    if not structured:
        return None
    if 'parameter_declarations' not in candidate:
        return None  # Legacy internal adapters supply their own generation contract.
    try:
        if '...' in candidate.get('signature', ''):
            raise ValueError('Variadic arguments have no structured relation binding')
        return_type(candidate)
        for parameter in candidate['parameter_declarations']:
            type_info(parameter['c_type'])
    except ValueError as error:
        return str(error)
    return None


def candidate_progress(candidates, iterations):
    result=[]
    for candidate in candidates:
        events=[e for row in iterations for e in row['events'] if e['key']==candidate['key']]
        attempted=[e for e in events if e.get('attempted', not e.get('reused', False))]
        last=next((e for e in reversed(events) if not e.get('reused')), {})
        result.append(dict(key=candidate['key'], generation_attempts=len(attempted),
            status=last.get('status', 'generated' if last.get('generated') else
                            'generation_failed' if attempted else 'not_attempted_budget'),
            reason=last.get('failure') or last.get('reason'),
            effective_any_round=any(row.get('summary_lifecycle',{}).get(candidate['key'],{}).get(
                'effective_summary_used',False) for row in iterations)))
    return result


def summary_lifecycle(candidates, log='', active=None):
    """Report positive runtime evidence separately from a generation certificate."""
    active=active or {}
    loaded_names={checkpoint_function_name(name) for name,path in
                  re.findall(r'ODA checkpoint loaded ([\w.$]+) from (\S+)',log)
                  if Path(path).name!='baseline.bc'}
    result={}
    for candidate in candidates:
        direct=candidate.get('c_stub_report')
        synthesis=direct or candidate.get('structured_relation_report')
        if not synthesis:continue
        key=candidate['key']
        verified=synthesis.get('status')=='verified'
        path_check=candidate.get('ktest_validation',{})
        path_checked=key in path_check.get('checked_summary_keys' if direct else 'checked_fast_keys',[])
        fast=bool(re.search(r'ODA_RELATION_FAST '+re.escape(key)+r'(?=[:\s]|$)',log))
        domain=bool(re.search(r'ODA_RELATION_DOMAIN '+re.escape(key)+r'(?=[:\s]|$)',log))
        domain_required=bool(synthesis.get('runtime_domain',{}).get('required'))
        submitted=key in active
        if direct:
            counts = summary_execution_counts(log, candidate)
            marker=('ODA_SUMMARY_EXECUTED '+re.escape(key) if candidate.get('exploration_domain', {}).get('original_fallback') else
                    'ODA_MODELED_DOMAIN '+re.escape(key) if candidate.get('exploration_domain') else
                      'ODA_WITNESS_FAST '+re.escape(key) if candidate.get('confirmed_witness')
                      else 'ODA site='+str(candidate['id']))
            executed=(counts['modeled'] > 0 if candidate.get('exploration_domain') else
                      bool(re.search(marker+r'(?=[:\s]|$)',log)))
        else:
            executed=fast
        loaded=submitted and (candidate['name'] in loaded_names or fast or domain or executed or
                              (direct and counts['fallback'] > 0))
        state=('summary_body_executed' if direct and executed else
               'original_fallback_executed' if direct and counts['fallback'] else
               'fast_path_executed' if fast else 'loaded_guard_not_observed' if loaded
               else 'submitted_load_unconfirmed' if submitted else 'verified_not_submitted' if verified
               else 'no_verified_summary')
        result[key]=dict(generated=synthesis.get('lifecycle',{}).get('generated',verified),
            verified=verified,path_checked=path_checked,all_inputs_verified=False,
            submitted=submitted,loaded=loaded,fast_path_executed=fast,
            summary_body_executed=executed,
            summary_execution_counts=counts if direct else None,
            modeled_case_execution_counts=case_counts(log, candidate),
            direction_modeling=synthesis.get('direction_modeling'),
            direction_replay=path_check.get('direction_replay', {}).get(key),
            runtime_domain=synthesis.get('runtime_domain',{}),
            runtime_domain_check_observed=domain,
            effective_summary_used=(verified or path_checked) and submitted and loaded and executed and
                body_changed(active.get(key,''),candidate.get('original_body','')) and (not domain_required or domain),status=state,
            evidence='Current run load message or exact fast-path marker; verification alone is not execution')
    return result


def clean_body(response):
    body = response.strip()
    if body.startswith('```'):
        body = body.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    if not body.startswith('{') or not body.endswith('}'):
        raise ValueError('Expected only a compound C function body: { ... }')
    if re.search(r'\b(?:klee_silent_exit|klee_get_value\w*|klee_set_forking|__VERIFIER_assume)\s*\(', code_tokens(body)):
        raise ValueError('Stub must not silently discard paths or concretize symbolic inputs')
    return body


def body_changed(body, original):
    def tokens(source):
        source = re.sub(r'/\*.*?\*/|//[^\n]*', '', source, flags=re.S)
        return re.findall(r'[A-Za-z_]\w*|\d+|\S', source)
    return tokens(body) != tokens(original)


def code_tokens(source):
    # Remove comments/literals together so comment markers inside strings are safe.
    return re.sub(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
                  ' ', source, flags=re.S)


def caller_output_obligations(candidate):
    """Bind source-derived caller requirements to this function's C outputs."""
    def normalized(expression):
        value = re.sub(r'\s+', '', expression or '')
        while value.startswith('(') and value.endswith(')'):
            depth = 0
            for index, char in enumerate(value):
                depth += (char == '(') - (char == ')')
                if depth == 0:
                    break
            if index != len(value) - 1:
                break
            value = value[1:-1]
        return value

    def observes(actual, expression):
        actual, expression = normalized(actual), normalized(expression)
        if actual.startswith('&'):
            location = normalized(actual[1:])
            return expression == location or any(expression.startswith(location + suffix)
                                                  for suffix in ('.', '->', '['))
        return expression == '*' + actual or any(expression.startswith(actual + suffix)
                                                for suffix in ('->', '['))

    sites = [site for site in candidate.get('caller_context', {}).get('call_sites', [])
             if site.get('callee') == candidate['key']]
    obligations, unresolved = [], []
    for goal in candidate.get('target_goals', []):
        requirements = list(goal.get('output_requirements', []))
        for outcome in goal.get('predicate_outcome_cases', []):
            for alternative in outcome.get('alternatives', []):
                requirements.extend(alternative.get('output_requirements', []))
        for requirement in requirements:
            if requirement.get('candidate') != candidate['key']:
                continue
            channel = None
            if requirement['kind'] == 'return':
                channel = 'return'
            elif requirement['kind'] == 'parameter_write':
                declared = {p.get('name') for p in candidate.get('parameter_declarations', [])}
                if requirement.get('formal') in declared:
                    channel = requirement['formal']
                formals = {argument['formal'] for site in sites
                           for argument in site.get('arguments', [])
                           if argument.get('formal') and
                           observes(argument.get('actual'), requirement['expression'])}
                if channel is None and len(formals) == 1:
                    channel = next(iter(formals))
            row = dict(channel=channel, caller_expression=requirement['expression'],
                       required_operator=requirement['required_operator'],
                       value=requirement['value'], target_line=goal['line'])
            if channel is None:
                unresolved.append(row)
            elif row not in obligations:
                obligations.append(row)
    source_writes = sorted({formal for write in candidate.get('effect_inventory', {}).get(
        'direct_memory_writes', []) for formal in write.get('formal_references', [])})
    return dict(required_outputs=obligations, source_writes=source_writes,
                unresolved=unresolved,
                scope='necessary caller conditions, not a proved input inverse')


def parse_generated_body(response, candidate, direct_c=False):
    raw = response.strip()
    if raw.startswith('```'):
        raw = raw.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError('Expected JSON object with body')
    proposed = result.get('body')
    if isinstance(proposed, str) and not proposed.lstrip().startswith('{'):
        original = candidate.get('source', '')
        original_body = candidate.get('original_body', '')
        start = proposed.find('{')
        if original_body and original_body in original and start >= 0:
            expected = original[:original.find(original_body)]
            actual = proposed[:start]
            tokens = lambda value: re.findall(r'[A-Za-z_]\w*|\S', value)
            if tokens(actual) == tokens(expected):
                proposed = proposed[start:]
    relation = result.get('relation')
    # For the multi-direction format the model emits a C body per guarded
    # case. A second independent monolithic body would allow metadata and
    # executable dispatch to disagree, so it is deliberately not used.
    case_bodies = direct_c and isinstance(relation, dict) and bool(relation.get('cases')) and any(
        isinstance(case, dict) and 'body' in case for case in relation['cases'])
    body = '{}' if case_bodies else clean_body(proposed) if proposed is not None else None
    if body is None:
        raise ValueError('No simplification generated: ' + str(result.get('reason') or
            (relation.get('reason') if isinstance(relation, dict) else None) or 'unspecified'))
    if direct_c:
        if not isinstance(relation, dict) or not isinstance(relation.get('cases'), list) or not relation['cases']:
            raise ValueError('Direct C summary requires relation.cases with input/output bindings')
        for case in relation['cases']:
            if (not isinstance(case, dict) or not isinstance(case.get('when'), str) or
                    not case['when'].strip() or 'return' not in case or
                    (case['return'] is not None and not isinstance(case['return'], str)) or
                    not isinstance(case.get('writes'), dict) or
                    not isinstance(case.get('source_evidence'), list) or
                    not case['source_evidence']):
                raise ValueError('Each relation case needs when, return, writes and source_evidence')
        contract = caller_output_obligations(candidate)
        required = contract['required_outputs']
        for output in required:
            channel = output['channel']
            expressed = any((isinstance(case['return'], str) and case['return'].strip())
                            if channel == 'return' else channel in case['writes']
                            for case in relation['cases'])
            if not expressed:
                raise ValueError('Relation does not bind caller-required output: ' + channel)
        for formal in contract['source_writes']:
            if not any(formal in case['writes'] for case in relation['cases']):
                raise ValueError('Relation omits source-written output: ' + formal)
        obligations = direction_obligations(candidate)
        candidate['direction_obligations'] = obligations
        if obligations and not case_bodies:
            raise ValueError('Target directions require a C body and direction_ids for each relation case')
        ids = set()
        known = {row['id'] for row in obligations}
        for index, case in enumerate(relation['cases']):
            case.setdefault('id', 'case_' + str(index + 1))
            if not isinstance(case['id'], str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', case['id']) or case['id'] in ids:
                raise ValueError('Case id must be a unique C identifier')
            ids.add(case['id'])
            if case_bodies:
                case['body'] = clean_body(case.get('body', ''))
                if not re.search(r'\breturn\b', code_tokens(case['body'])):
                    raise ValueError('Every modeled case body must return (including return; for void)')
                targets = case.get('direction_ids', [])
                if not isinstance(targets, list) or any(not isinstance(d, str) or d not in known for d in targets):
                    raise ValueError('Case direction_ids must refer to supplied direction obligations')
                if obligations and not targets:
                    raise ValueError('A targeted case must name at least one direction_id')
        candidate['direction_modeling'] = modeling_report(obligations, relation['cases'],
                                                         relation.get('unmodeled_directions', []))
        candidate['proposed_relation'] = relation
        if candidate.get('confirmed_witness'):
            if not case_bodies and any(case['when'].strip() in ('1', 'true', '(1)', '(true)')
                                       for case in relation['cases']):
                raise ValueError('Single witness cannot justify an unconditional fast path')
            if not case_bodies and not re.search(r'\breturn\b', code_tokens(body)):
                raise ValueError('Witness modeled body must return')
        # Guards are proposed applicability conditions, not proved input constraints.
        # Evaluate each at most once, in order, preserving C short circuiting.
        # Keep the residual original body in this declaration: variadic arguments
        # cannot in general be forwarded to an arbitrary renamed variadic function.
        guards = [case['when'].strip() for case in relation['cases']]
        original = candidate.get('original_body')
        if not isinstance(original, str) or not original.strip().startswith('{'):
            raise ValueError('Original function body is required for residual fallback')
        guard_name = 'oda_guard_value_' + hashlib.sha256(candidate['key'].encode()).hexdigest()[:12]
        choice = guard_name + '_case'
        selection = ' : '.join('(' + guard + ') ? ' + str(i) for i, guard in enumerate(guards)) + ' : -1'
        marker = 'klee_print_expr("ODA_SUMMARY_EXECUTED ' + candidate['key'] + '", 1);\n'
        if candidate.get('confirmed_witness'):
            marker += 'klee_print_expr("ODA_WITNESS_FAST ' + candidate['key'] + '", 1);\n'
        if case_bodies:
            # Ordered choice avoids independently executing overlapping cases.
            # The final else is valid because a case index was selected above.
            branches = []
            for index, case in enumerate(relation['cases']):
                case_marker = 'klee_print_expr(' + json.dumps(
                    'ODA_MODELED_CASE ' + candidate['key'] + ' ' + case['id']) + ', 1);\n'
                code = '{\n' + case_marker + case['body'][1:-1] + '\n}'
                branches.append((('if (' + choice + ' == 0) ') if index == 0 else
                    'else ' if index == len(relation['cases']) - 1 else
                    'else if (' + choice + ' == ' + str(index) + ') ') + code)
            body = '{\n' + '\n'.join(branches) + '\n}' if len(branches) > 1 else (
                '{\n' + case_marker + relation['cases'][0]['body'][1:-1] + '\n}')
        body = ('{\nint ' + choice + ' = ' + selection + ';\n' +
                'int ' + guard_name + ' = (' + choice + ' >= 0);\n' +
                'klee_print_expr(' + json.dumps('ODA_TRACE guard ' + candidate['key']) + ', ' + guard_name + ');\n' +
                'klee_print_expr(' + json.dumps('ODA_MODELED_DOMAIN ' + candidate['key']) + ', ' + guard_name + ');\n' +
                'if (' + guard_name + ') {\n' + marker + body[1:-1] + '\n} else {\n' +
                'klee_print_expr(' + json.dumps('ODA_TRACE fallback ' + candidate['key']) + ', 1);\n' +
                'klee_print_expr(' + json.dumps('ODA_SUMMARY_FALLBACK ' + candidate['key']) + ', 1);\n' +
                original.strip() + '\n}\n}')
        candidate['guard_trace_protocol'] = 'offline-guard-trace-v2'
        candidate['exploration_domain'] = dict(mode='guarded_original_fallback', guards=guards,
            original_fallback=True, outside_domain='original_body',
            domain_proven=False, guard_evaluation='ordered_once',
            fallback_scope='Original body in the same declaration; selected transitive callees retain their own wrappers',
            case_selection='first_matching_guard' if case_bodies else 'model_body',
            guarantee='Actual-input postchecks only; not a full-domain equivalent replacement')
    own_name = candidate.get('name', candidate['key'].rsplit('::', 1)[-1])
    source_tokens = code_tokens(body)
    identifiers = set(re.findall(r'\b[A-Za-z_]\w*\b', source_tokens))
    # Calling the replaced symbol is recursion, not an original-body fallback.
    # Direct C may still need real helpers for the modeled memory effects.
    if own_name in identifiers and not direct_c:
        raise ValueError('Replacement references its own symbol: ' + own_name)
    return body


def optimization_calls(candidate):
    """Read old manifests too, without treating measured cost as a semantic ban."""
    return sorted(set(candidate.get('optimization_calls', [])) |
                  set(candidate.get('must_simplify_calls', [])))


def state_obligations(candidate):
    sources = dict(candidate.get('dependency_context', {}).get('sources', {}))
    sources.update(candidate.get('support_sources', {}))
    sources[candidate['key']] = candidate.get('source', '')
    text = '\n'.join(sources.values())
    effects = ['Preserve the return value and every observed parameter-memory write, '
               'including unchanged output storage on failure and input/output aliasing.']
    evidence = []
    if 'git_error_set' in text or 'git_error_set' in candidate.get('must_simplify_calls', []):
        evidence = [key for key in sources if key.rsplit('::', 1)[-1] in
                    ('git_error_vset', 'set_error_from_buffer', 'threadstate_get',
                     'git_tlsdata_get', 'git_tlsdata_set')]
        if all(marker in text for marker in ('threadstate->last', 'error->message',
                                             'error->klass', 'git_tlsdata_get', 'git_tlsdata_set')):
            effects += ['Preserve the original error class and formatted message on error paths.',
                        'Preserve writes to the real TLS message buffer, error.message, '
                        'error.klass and threadstate.last, and prior error state on success.',
                        'Preserve TLS reuse, first-use allocation/registration and allocation '
                        'or formatting failures. Do not invent parallel state.']
        else:
            effects.append('TLS effect source evidence is incomplete; preserve necessary real error '
                           'helpers on modeled inputs instead of inventing TLS behavior.')
    return dict(required_state_effects=effects, state_effect_source_keys=evidence,
                effect_inventory=candidate.get('effect_inventory', {}),
                verification_scope='source obligations, not a complete effect proof')


def validation_rejection_feedback(candidate, failure, directory, rejected_body=None,
                                  runtime_feedback=None, effect_validation=None):
    """Return the rejected proposal and source-backed obligations for its next round."""
    response = directory / 'response.txt'
    proposal = {}
    raw_response=None
    if response.is_file():
        raw_response=response.read_text(encoding='utf-8')
        try:
            proposal = json.loads(raw_response)
        except (ValueError, TypeError):
            pass
    if not isinstance(proposal, dict):
        proposal = {}
    blocked = optimization_calls(candidate)
    detail = failure.rsplit(':', 1)[-1].strip()
    violating = ([name.strip() for name in detail.split(',')]
                 if 'Retained measured costly call reference:' in failure else [])
    return dict(kind='validation_rejection', failure=failure,
                raw_response=raw_response[:12000] if raw_response else None,
                raw_response_file=str(response) if raw_response is not None else None,
                raw_response_truncated=bool(raw_response and len(raw_response)>12000),
                violating_calls=violating, optimization_call_targets=blocked,
                rejected_body=proposal.get('body') if proposal.get('body') is not None else rejected_body,
                measured_cost=candidate.get('measured_cost'),
                prior_runtime_feedback=runtime_feedback,
                direction_obligations=candidate.get('direction_obligations', []),
                direction_modeling=candidate.get('direction_modeling'),
                effect_validation=effect_validation, **state_obligations(candidate))


def generate(candidate, harness, feedback, directory, model, previous_body=None, verification=None):
    # Only explicitly requested historical bounded-proof callers use the IR.
    # Production offline runs generate C directly and check supplied KTests later.
    direct = verification is not None and verification.get('validation_mode') == 'ktest_paths'
    if verification is not None and not direct:
        return synthesize_structured_relation(candidate, harness, feedback,
            directory=directory/'structured', model=model, **verification)
    relation_started = time.monotonic()
    directory.mkdir(parents=True,exist_ok=True)
    if direct:
        candidate.pop('confirmed_witness', None)
        prior_direction_modeling = candidate.pop('direction_modeling', None)
        candidate.pop('exploration_domain', None)
        candidate['direction_obligations'] = direction_obligations(candidate)
        candidate['direction_modeling'] = modeling_report(candidate['direction_obligations'], [])
        save(directory/'direction-obligations.json', candidate['direction_obligations'])
        save(directory/'direction-modeling.json', candidate['direction_modeling'])
        no_target_predicate = not candidate.get('target_goals')
        from examples.online_summary.c_stub_context import prepare_context
        context=prepare_context(candidate,directory,verification)
        candidate.pop('proposed_relation', None)
        candidate['caller_output_obligations'] = caller_output_obligations(candidate)
        candidate['c_stub_report']=dict(status='not_generated',generation='direct_c',
            validation_mode='ktest_paths',all_inputs_verified=False,
            summary_domain='guarded_original_fallback', original_fallback=True,
            direction_obligations=candidate['direction_obligations'],
            direction_modeling=candidate['direction_modeling'],
            generation_route=('source_simplification' if no_target_predicate else 'predicate_guided_c'),
            pre_generation_witness='disabled', baseline_ktest_required=False,
            lifecycle=dict(generated=False,verified=False),compiler_context=context,
            caller_output_obligations=candidate['caller_output_obligations'])
    else:
        prepare_input_relations(candidate, feedback, directory)
    relation_seconds = time.monotonic() - relation_started
    prompt = ('Build a relational C summary, not a lightly edited copy of the implementation. '
              'Return a JSON object containing body (a compound C body string { ... }), '
              'model (the relation design described below), and reason if body is null, to replace '
              + candidate['key'] + '. Model this function only; the changed target and '
              'other direct dependencies are context, not additional functions to replace '
              'in this response. The original C declaration stays unchanged, including '
              'calling convention, pointer return, and varargs. Model every caller-visible '
              'return, parameter-memory write, global/TLS effect, allocation, ownership, and '
              'failure path that the harness can reach. You may completely rewrite the '
              'algorithm: source similarity and line count are not objectives. Derive the '
              'relation R(input, entry_memory, return_value, exit_memory), then implement '
              'a cheaper computation of that relation. For each '
              'caller comparison involving this function, derive the input and state '
              'conditions for BOTH the true and false outcomes. Implement both outcomes '
              'in the same body, including their distinct return values, parameter writes, '
              'and global/TLS effects. Coverage goals identify paths to explore; they are '
              'not assumed function-entry constraints. If a safe input partition cannot '
              'be derived for the whole domain, use a guarded exact fast path and preserve '
              'the original computation on the residual domain. A semantics-preserving fallback '
              'MAY retain measured costly helper calls. Paste the residual original statements '
              'inside the body; calling this function by its own name would recurse. '
              'Do not merely move every expensive operation into an always-taken fallback. '
              'Measured call targets identify work to reduce, not forbidden symbols. '
              'Use supplied timings if available; otherwise label the expected saving a '
              'hypothesis. Fewer source lines or removed call names do not prove lower solver cost. '
              'Do not change the '
              'target, harness, or original symbolic input. klee_assume and klee_make_symbolic '
              'ARE ALLOWED to express a relational summary. Fresh symbols must be local '
              'summary witnesses or outputs, named oda_summary_*, never re-symbolize input '
              'or existing caller memory. Bind every fresh symbol to the original inputs '
              'and pre-state by source-derived predicates; no unconstrained return or writes. '
              'For every feasible original input in a guarded partition there must exist '
              'a satisfying summary assignment, and every satisfying assignment must have '
              'the same observable effects as the original. Encode BOTH success and failure '
              'conditions; never assume success, a desired branch, or a valid input only. '
              'Assumptions are relations, not permission to prune inconvenient input cases. '
              'A condition known only for one captured state needs a safe guard and exact '
              'residual fallback at other entries. Never invent or omit effects to remove '
              'a call. Bind the repository\'s '
              'actual state; do not invent parallel TLS keys, error structs, allocator APIs '
              'or private-state declarations to simulate an error subsystem. '
              'For model provide: partitions (entry guard, return expression, exact writes '
              'and unchanged locations, source evidence for each); alias_and_order '
              '(pre-state reads, overlapping buffers, write order); residual_fallback '
              '(unmodeled domain and original operations retained); cost_reduction '
              '(which branches, iterations, expressions or calls disappear on which inputs); '
              'relation_contract (fresh_symbols, predicates, input_totality argument, '
              'output_determinacy argument, exact memory effects and source evidence). '
              'Prefer a compact predicate binding instead of executing the original '
              'decision tree. Do not compute the full original result and then merely '
              'assume that a fresh output equals it. Avoid auxiliary symbols when direct '
              'arithmetic is already cheaper. A fixed loop emitting simple byte relations '
              'may be appropriate; a loop that repeats the original branching algorithm '
              'is not a simplification. klee_assume arguments must avoid short-circuit '
              'branches when all operand reads are proved safe; do not read beyond the '
              'original valid memory range. Explain the removed work, not only new syntax. '
              'Useful transformations include algebraic loop summaries, range-derived '
              'overflow checks, shared digit classification and guarded specialization. '
              'For example, in bounded digit accumulation, an entry length/base guard can '
              'prove all intermediate values fit the integer width, replacing per-digit '
              'overflow helper calls with plain arithmetic on that domain while retaining '
              'the checked algorithm elsewhere. Prove the bound for BOTH signs and all '
              'supported bases, including auto-detected bases; never guess from test values. '
              'Prefer eliminating a repeated check, loop or call over rearranging syntax. '
              'Changing a ternary to if, renaming variables, or deleting comments is not '
              'a cost reduction. Do not claim a check disappeared if it remains in the body. '
              'Preserve bit widths, signedness and actual overflow behavior, end pointers, '
              'error returns and failure writes. Guard reads must be valid before the original '
              'computation; do not probe beyond readable input. Retain real error/allocation '
              'helpers when they are not the work being simplified. Do not replace output '
              'bytes, lengths or state with unconstrained values or arbitrary success. '
              'Do not return the original body or cosmetic edits as a summary. If no '
              'source-backed reduction is available even on a guarded subset, return body:null '
              'and identify the missing relation or source evidence. '
              'The result is an exploration '
              'candidate and will be replayed on original code.\n'
              'Original function:\n' + candidate['source'] + '\nDirect internal callees:\n'
              + json.dumps(candidate['support_sources']) + '\nChanged target:\n'
              + candidate.get('target_source', '') + '\nChanged lines:\n'
              + candidate.get('target_predicate', '') + '\nCaller context:\n'
              + json.dumps(candidate.get('caller_context', {})) + '\nCoverage goals:\n'
              + json.dumps(candidate.get('target_goals', [])) + '\nHarness:\n' + harness)
    prompt += ('\nAST field-write provenance (possible influence, not an assumed path):\n' +
               json.dumps(candidate.get('memory_relations', [])) +
               '\nUnresolved memory relations:\n' + json.dumps(candidate.get('memory_relation_gaps', [])) +
               '\nCaller extraction status (empty after failure means unknown):\n' +
               json.dumps({k: candidate.get('target_relation_analysis', {}).get(k)
                           for k in ('status', 'unsupported', 'empty_goals_reason')}))
    if direct:
        prompt=('Generate a cheaper same-signature C stub for '+candidate['key']+'. '
            'Return JSON with body (the actual compound C body string { ... }) and relation. '
            'relation.cases is a nonempty array; each case has when (a source-derived C input '
            'and entry-state guard), return (the C result expression, or null for void), '
            'writes (a map from formal output parameter names to their C output expressions '
            'or the string unchanged), and source_evidence (nonempty source predicates). '
            'Describe only the input classes being modeled, with exact caller-visible writes. '
            'The tool evaluates guards once in order and runs your summary only on a match. '
            'It appends the untouched original body as residual fallback for all other inputs. '
            'A guard must describe where your implementation preserves original behavior, '
            'not merely where one of your branches can execute. A tautology is justified '
            'only if the summary really handles the entire legal entry domain. '
            'The when guards must be side-effect-free C expressions over original parameters '
            'and readable entry state, not locals declared later in body or fresh outputs. '
            'Generate directly from source, caller predicates and available entry observations. '
            'No baseline KTest or original-program witness is required before generation. '
            'Behavior checking occurs only after the policy process exits, on its generated KTests. '
            'Use multiple source-backed input classes for distinct needed outcomes. The body '
            'must implement these cases and bind its outputs to the original inputs and state; '
            'a relation description alone does not make an unconstrained C body valid. '
            'Do not output '
            'a relation DSL, matching tree, separate plan or proof certificate. Use the supplied '
            'function, callers, source predicates and actual entry observations. Preserve the '
            'return and caller-observed writes on the paths being modeled. Do not invent '
            'input constraints or treat a desired target output as an already true condition. '
            'A path-specific specialization needs an executable input condition; inputs outside '
            'the modeled domain execute the tool-provided original fallback. Do NOT duplicate '
            'that fallback in your proposal or call this function recursively to reach it. '
            'klee_assume and local klee_make_symbolic outputs '
            'are allowed: name fresh objects oda_summary_*, bind them to original inputs and '
            'state, and never re-symbolize caller memory. Use normal C for structs, pointers, '
            'allocations and variadic operations; preserve necessary existing repository '
            'operations and implement new computations inline as required below. '
            'Do not change the signature, harness or target. Self-calls invoke this replacement, '
            'not an untouched original implementation. Compile and KLEE errors and actual '
            'KTest behavior differences will be returned for offline repair. No pre-run '
            'whole-domain behavior proof is required. Bind caller output conditions through '
            'the actual call arguments for this function, regardless of its C return or '
            'parameter types. For EACH caller target predicate, separately inspect the true '
            'and false outcome alternatives in predicate_outcome_cases, together with '
            'path_predicate_cases. Match the actual call arguments to this function\'s formal '
            'inputs and output effects; derive a source-backed input guard and the exact '
            'return/writes under it. Alternative short-circuit paths are OR, not simultaneous '
            'requirements. An output requirement is a coverage objective, never a function '
            'entry assumption. If an output mapping is unresolved or ambiguous, derive it '
            'from the supplied caller and callee source; do not assume a parameter position '
            'or fabricate a binding. Preserve original behavior WITHIN the modeled domain. '
            'Evaluate simplification for SYMBOLIC execution, including the cost '
            'of the input assumptions and remaining modeled computation, not only native execution '
            'or C source length. Inspect the supplied Harness and caller constraints: '
            'a guard that separates inputs with the same original result can add a '
            'symbolic fork on every loop iteration without removing useful work. '
            'Prefer source-justified input classes that eliminate repeated symbolic '
            'decisions, traversal or recursion; do not merely add an exact-value shortcut '
            'for an input that the original already handles immediately. A concrete '
            'entry observation describes one observed call, not the whole input domain: any '
            'generalized guard must follow from source semantics and readable state, '
            'not from assuming unseen inputs resemble that observation. Do not reproduce '
            'the expensive traversal inside the guard. Account for retained scans, '
            'copies and helper calls when describing the removed work in source_evidence. '
            'A frequent initialization-only case is not evidence that the target '
            'computation is cheaper. Never use klee_assume to prune original inputs merely '
            'because they are outside a modeled case or have an undesired output. '
            'Assumptions binding fresh summary outputs must remain satisfiable for every '
            'input admitted by the guard; a captured state does not prove a caller precondition. '
            'For a format specialization, constrain the exact supported format and argument '
            'types; fmt != NULL alone does not justify replacing general formatting with copying. '
            'Keep real va_list, allocation, TLS and function-pointer behavior on unsupported '
            'cases via fallback; do not infer interchangeable library or macro semantics. '
            'Preserve pointer-read ordering '
            'and bounds in guards; never replace safe short-circuit checks with unsafe eager reads.\n'
            +prompt[prompt.index('Original function:'):])
        if no_target_predicate:
            prompt += ('\nNO TARGET PREDICATE: No target-specific predicate was extracted '
                'for this dependency. Generate a direct source-based simplification using '
                'the original function, caller context and compiler-active types. A target '
                'witness is not a prerequisite; do not invent a target goal or require an '
                'uncovered target outcome. Simplify redundant computation, repeated checks '
                'or state updates when justified by source semantics. Preserve return '
                'values, caller-visible memory, ownership and failure behavior within '
                'the modeled domain. The tool preserves other inputs through original fallback. Describe '
                'the input/output and state relation from the function itself, including '
                'void-returning functions. Identify the removed work; if there is no '
                'source-backed simplification, return body:null with a concrete reason. '
                'This request has no pre-run semantic proof gate; behavior checking '
                'remains post-KTest on actual execution paths.\n')
        if candidate['direction_obligations']:
            prompt += ('\nMULTI-DIRECTION DIRECT C FORMAT (supersedes the single body field): '
                'Return {"relation":{"cases":[{"id":"case_name","when":"safe input guard",'
                '"body":"{ exact writes; return result; }","return":"result expression",'
                '"writes":{},"source_evidence":["source justification"],'
                '"direction_ids":["supplied dir_id"]}],"unmodeled_directions":'
                '[{"direction_id":"supplied dir_id","status":"unresolved",'
                '"reason":"specific missing input relation or state"}]}}. '
                'These are ordinary C bodies in the original declaration, not relation IR. '
                'Provide at least one justified input class for EACH supplied direction. '
                'Use the prefix reaching that decision AND one of its current alternatives; '
                'never require both true and false simultaneously. The prefix excludes the '
                'decision itself and its descendants. Do not discard another direction just '
                'because an observed call or baseline did not take it. Distinguish r<0, r==0, '
                'and r>0 when downstream predicates observe those distinctions. Preserve '
                'caller input bytes, output memory and subsequent-call state needed to reach '
                'later predicates, not only the immediate return sign. Map caller arguments '
                'and prefix constraints into candidate-entry terms; never paste caller-local '
                'variables into C guards. All calls in one path must be jointly feasible. '
                'Cases execute in order: first matching guard wins. Prefer disjoint guards; '
                'overlaps must produce identical observable behavior. Every case body must '
                'return, including return; for void. Do not add a second monolithic body, '
                'fallback, or assumptions that silently shrink a declared case guard. '
                'One case can serve multiple direction_ids only when its allowed inputs '
                'can actually reach those directions; labels alone do not establish this. '
                'Do not invent results to satisfy a direction. If you cannot model it, list '
                'it in unmodeled_directions with a concrete reason; an infeasibility claim '
                'remains unverified. Partial cases remain usable and missing directions '
                'are reported and supplied to configured later repair rounds. '
                'These instructions also apply on repair: retain justified existing cases '
                'and add/correct missing cases instead of replacing all cases with one.\n'
                'DIRECTION OBLIGATIONS:\n' + json.dumps(candidate['direction_obligations']) +
                '\nPRIOR DIRECTION MODELING (proposal, not proof):\n' + json.dumps(prior_direction_modeling))
        prompt += ('\nCALLER-OBSERVED OUTPUT OBLIGATIONS (necessary conditions, not assumed inputs):\n' +
                   json.dumps(candidate['caller_output_obligations']))
    prompt += ('\nSource predicates and actual/formal bindings:\n' +
               json.dumps(backward_predicate_context(candidate)) +
               '\nState obligations on every generation and repair:\n' +
               json.dumps(state_obligations(candidate)))
    if direct and candidate.get('entry_contract'):
        prompt += ('\nOBSERVED ORIGINAL ENTRY STATES (same-state arguments, objects and constraints):\n'+
            json.dumps(entry_prompt_context(candidate['entry_contract']),indent=2)+
            '\nThese are observations, not universal preconditions. Missing or truncated memory '
            'is unknown; do not assume it is zero or infer object size from a desired read length.\n')
    elif candidate.get('entry_contract'):
        prompt += ('\nOBSERVED ORIGINAL FUNCTION-ENTRY STATES:\n' +
                   json.dumps(entry_prompt_context(candidate['entry_contract']), indent=2) +
                   '\nThese are actual parameter and pointee expressions with the SAME state\'s '
                   'path constraints, not example concrete inputs. A solver_unique scalar is '
                   'an unsigned bit pattern proved unique under that state PC; interpret its '
                   'signedness using the C type and width. Derive entry conditions from these '
                   'bindings. A byte_domains entry with complete=true is a solver-proved '
                   'per-byte possible-value set; incomplete sets are only examples. Per-byte '
                   'projections do not remove correlations: the original joint PC still applies. '
                   'Use these readable domains to interpret the '
                   'bindings and constraints, and cite their state IDs in model.entry_condition_derivation. '
                   'Distinguish caller-visible output storage from input bytes. Missing, truncated, '
                   'nested, global or TLS state is unknown, never zero. These observations do NOT '
                   'prove a condition for all calls or later invocations. Any specialization based '
                   'on them MUST have a safe executable entry guard and retain the exact original '
                   'body for the residual domain. Relational klee_assume is permitted, but '
                   'never silently narrow the harness, specialize to process addresses, or '
                   'assume the desired target outcome. '
                   'Derive a cheaper input/output and memory-effect relation under the guard; '
                   'combine mutually exclusive source predicates with arithmetic/bitwise expressions '
                   'where justified so that repeated symbolic classification forks disappear. '
                   'A guard that repeats short-circuit classification for every symbolic byte can '
                   'recreate the original explosion before reaching the fast path. Where safe, '
                   'compute classification validity with non-short-circuit Boolean/bitwise '
                   'expressions and aggregate it before one decision. Source line count is not '
                   'the objective; distinguish data-dependent forks from fixed loop control. '
                   'A useful general construction is to replace safe mutually exclusive '
                   'assignments (if P1 then E1, else if P2 then E2, else E3) with disjoint '
                   'predicate masks and a bitwise selection of E1/E2/E3. Ensure that '
                   'a Boolean 0/1 is expanded to an all-bits mask of the result width '
                   '(for unsigned values, mask = 0u - (unsigned)(P)); Boolean & value '
                   'alone loses every bit except bit zero. Side-effect-free, defined '
                   'comparisons can use bitwise &/| to avoid short-circuit forks. '
                   'First prove that evaluating every selected expression is defined, use unsigned arithmetic '
                   'where needed, and retain original control flow when that proof is absent. '
                   'Keep guards free of caller-visible writes, guard pointer reads by their valid '
                   'bounds, and explain which repeated branches/checks are eliminated.\n')
    prompt += ('\nTransitive semantics context (not extra summary sites):\n' +
               json.dumps(candidate.get('dependency_context', {})) +
               '\nMeasured optimization call targets (audit remaining work on modeled inputs):\n' +
               json.dumps(optimization_calls(candidate)))
    if direct:
        prompt += ('\nDIRECT C OUTPUT CONTRACT: Generate the actual C compound function body in '
                   'the JSON body string, not a relation IR or a planning document. '
                   'There is no parameter/return type whitelist. The original declaration, '
                   'translation unit, includes and build flags are retained. Structs, unions, '
                   'void pointers, typedefs, callbacks and variadic operations may use normal C. '
                   'Use visible real types and the existing operations allowed below; '
                   'never invent declarations or new helper dependencies. '
                   'The model field is explanatory only, not an executable specification. '
                   'This candidate is compiled and explored first; behavior is checked only '
                   'after KLEE exits, on its concrete generated KTests, not on a synthetic '
                   'input domain. Repair uses those actual failures and restarts KLEE.\n'
                   'COMPILER-ACTIVE SOURCE AND TYPE CONTEXT:\n'+context.get('text','')+
                   '\nCONTEXT LIMITATIONS:\n'+json.dumps(context.get('limitations',[])))
        prompt += ('\nENVIRONMENT-SAFE INLINE C (initial generation AND every repair): '
                   'These rules apply to body, every relation.cases.when guard, per-case body, '
                   'return and writes expressions. Guards execute before the body, so a '
                   'call hidden in a guard is still a runtime dependency. '
                   'Implement newly introduced computations directly inside this function '
                   'using ordinary C expressions, local variables, conditionals and bounded '
                   'loops over source-proven readable memory. Do not introduce new ordinary '
                   'function calls or helper macros, even familiar library names, to implement '
                   'a shortcut, predicate, container query, string operation or arithmetic check. '
                   'Do not invent helper definitions, extern declarations, includes, compiler '
                   'builtins or dynamic symbol lookups to make such a call appear available. '
                   'The previously allowed klee_assume and klee_make_symbolic intrinsics '
                   'remain permitted; bind their relations to original inputs and state. '
                   'Existing calls from the original candidate may be retained where their '
                   'availability is established in this translation unit and their effects '
                   'are required, such as allocation, error handling or existing callbacks. '
                   'Do not replace those effects with invented state merely to remove calls. '
                   'A helper appearing only in a transitive callee, another file, or model '
                   'memory is not evidence that it is usable here. Use the supplied active '
                   'preprocessor expansion when translating an existing macro into ordinary C; '
                   'do not assume an unshown macro is defined. An incomplete or truncated '
                   'context is missing evidence, not permission to guess. '
                   'Only access members of complete types visible in this translation unit. '
                   'An opaque pointer does not authorize map->size, layout casts, byte offsets '
                   'or a duplicate private struct declaration. For example, implement a '
                   'visible length check as n == 0; do not invent an is_empty(p) call. If '
                   'only an opaque container pointer is visible, do not guess its length. '
                   'Inline C must preserve signedness, widths, overflow behavior, bounds, '
                   'aliasing and write order. Keep short-circuit checks needed for safe reads. '
                   'Do not reproduce a costly scan in the guard just to eliminate a helper '
                   'name. If evidence is insufficient for a case, report that missing '
                   'information rather than fabricate a layout or force a result; retain '
                   'other justified cases, or use the existing body:null response when none '
                   'can be generated. Before returning JSON, inspect ALL guards and bodies '
                   'for newly introduced calls/macros and replace their computations with '
                   'source-backed inline C. This is a generation instruction, not a claim '
                   'that compilation, linking or behavior validation has already passed.\n')
    if previous_body is not None:
        prompt += '\nPREVIOUS REPLACEMENT BODY:\n' + previous_body
    if direct and feedback:
        prompt += ('\nOFFLINE RESTRICTED-DOMAIN REPAIR: use the concrete rejected input, '
                   'original entry/exit, compiler diagnostics and failed output relation below. '
                   'Correct the first invalid input guard, return or caller-visible write. '
                   'Do not repair by restoring original fallback or treating a desired output '
                   'as a true input condition. Keep the same modeled behavior where justified; '
                   'if evidence requires a changed input domain, state the changed domain '
                   'and reason explicitly in relation. Missing state is unknown, not zero. '
                   'Prefer a cheaper source-backed relation over recreating the original loop. '
                   'For an undeclared identifier, implicit function declaration or failed '
                   'external call, inspect the guard as well as the body. Replace the '
                   'unavailable operation with source-backed inline C; adding an extern '
                   'declaration, a guessed field/layout or another unprovided helper is not a repair. '
                   'The tool applies the updated guard with klee_assume before the body. '
                   'Only actual generated KTests will be checked after the next process exits.\n'
                   + (json.dumps(feedback, indent=2) if isinstance(feedback, dict) else str(feedback)))
    elif isinstance(feedback, dict) and feedback.get('kind') == 'validation_rejection':
        prompt += ('\nPREVIOUS VALIDATION REJECTION: repair the named violation while '
                   'preserving every listed state effect. The rejected body is diagnostic '
                   'code, not an accepted summary. Use the cited source context above for '
                   'the real state and failure paths. Try a guarded exact relation with '
                   'real fallback before declaring the whole function unmodelable. '
                   'For each concrete native counterexample, trace its guard, return and '
                   'writes; correct the first invalid relation or guard. Recompute integer '
                   'range bounds exactly; never retain a bound contradicted by that input. '
                   'If a bound table is uncertain, replace it with a conservative proved '
                   'guard and original fallback for the remaining domain. Do not special-case '
                   'individual failing test values. Explain the correction in model.\n'
                   + json.dumps(feedback, indent=2))
    elif feedback:
        prompt += ('\nON-DEMAND REPAIR: use the blocking query and its path constraints '
                   'to identify the costly input-to-output relation. Simplify that '
                   'relation, including timed-out real helper calls when their semantics '
                   'are available. Merely reformatting the previous body or retaining '
                   'the same computation does not resolve a solver timeout. '
                   'Constraints from a provisional replacement are diagnostic evidence, '
                   'not proof of the original function semantics. '
                   'Preserve integer widths, signedness, overflow behavior, memory writes '
                   'and error/TLS effects. Path constraints at a failure are NOT universal '
                   'function-entry preconditions. A path-specific simplification must '
                   'have a valid entry guard and a semantics-preserving fallback; measured '
                   'costly calls may remain outside the guard. Never '
                   'assume the desired output or prune other feasible inputs. Missing '
                   'or omitted query text is not evidence. Run-level solver queries '
                   'without a state ID must not be assumed to belong to a particular '
                   'error state. Logged solver timings are measured run-level values; '
                   'they do not assign a duration to each function in an error stack.\n'
                   'PREVIOUS KLEE FEEDBACK (not a restorable state):\n'
                   + (json.dumps(feedback, indent=2) if isinstance(feedback, dict) else feedback))
    (directory / 'prompt.txt').write_text(prompt, encoding='utf-8')
    started = time.monotonic()
    try:
        if direct:
            remaining=verification['budget']-(time.monotonic()-relation_started)
            if remaining<=0: raise TimeoutError('C stub context exhausted generation budget')
            candidate['c_stub_report']['request_budget_seconds']=remaining
            response=request_model(model,prompt,remaining)
            candidate['c_stub_report']['transport']=getattr(response,'transport',{})
        else:
            response = model.generate(prompt, system='Return only the requested JSON object, no markdown.')
        (directory / 'response.txt').write_text(response, encoding='utf-8')
        body = parse_generated_body(response, candidate,direct_c=direct)
        if direct:
            relation_path = directory / 'relation.json'
            relation_path.write_text(
                json.dumps(candidate['proposed_relation'], indent=2), encoding='utf-8')
            candidate['c_stub_report'].update(proposed_relation_file=str(relation_path),
                relation_case_count=len(candidate['proposed_relation']['cases']),
                exploration_domain=candidate['exploration_domain'],
                direction_modeling=candidate['direction_modeling'],
                relation_verified=False)
            save(directory/'direction-modeling.json', candidate['direction_modeling'])
        if not direct and candidate.get('original_body') and not body_changed(body, candidate['original_body']):
            raise ValueError('Unchanged body is not a relational simplification; derive a cheaper '
                             'relation or a guarded fast path with original fallback')
        if direct:
            candidate['c_stub_report'].update(status='provisional',lifecycle=dict(generated=True,verified=False),
                changed_body=body_changed(body,candidate.get('original_body','')))
        return body, time.monotonic() - started + relation_seconds, None
    except Exception as exc:
        if direct:
            candidate['c_stub_report'].update(status='generation_failed',failure=str(exc))
        return None, time.monotonic() - started + relation_seconds, type(exc).__name__ + ': ' + str(exc)[-500:]
    finally:
        if direct:
            candidate['c_stub_report']['seconds']=time.monotonic()-relation_started
            candidate['c_stub_report']['direction_modeling'] = candidate['direction_modeling']
            save(directory/'direction-modeling.json', candidate['direction_modeling'])
            save(directory/'c-stub-report.json',candidate['c_stub_report'])


def check_compiled_calls(bitcode, candidates, bodies, directory):
    """Audit residual costly calls, including wrappers; runtime measures their cost."""
    ir = subprocess.run(['llvm-dis-13', '-o', '-', str(bitcode)], check=True,
                        capture_output=True, text=True).stdout
    symbol = r'@(?:"([^"\n]+)"|([\w.$-]+))'
    def references(text):
        return {a or b for a, b in re.findall(symbol, text)}
    graph = {}
    for match in re.finditer(r'^define [^\n]*?' + symbol + r'\([^\n]*\).*?^}', ir, re.M | re.S):
        name = match[1] or match[2]
        graph[name] = references(match[0].split('\n', 1)[1])
    for line in ir.splitlines():
        match = re.match(symbol + r'\s*=', line)
        if match:
            graph[match[1] or match[2]] = references(line.split('=', 1)[1])
    audits = []
    for candidate in candidates:
        if candidate['key'] not in bodies:
            continue
        name = candidate.get('name', candidate['key'].rsplit('::', 1)[-1])
        blocked = set(optimization_calls(candidate))
        roots = [key for key in graph if key == name or key.startswith(name + '.')]
        if blocked and not roots:
            raise ValueError('Cannot locate summary symbol for measured timeout validation: ' + name)
        reached, pending = set(), list(roots)
        while pending:
            key = pending.pop()
            if key in reached:
                continue
            reached.add(key)
            pending.extend(graph.get(key, []))
        retained = sorted({callee for callee in blocked if any(
            key == callee or key.startswith(callee + '.') for key in reached)})
        audits.append(dict(key=candidate['key'], optimization_targets=sorted(blocked),
                           retained=retained,
                           retention_allowed=True,
                           cost_verdict='requires runtime comparison; symbol retention is not failure',
                           scope='linked symbol-reference closure; opaque indirect targets unproven'))
    save(directory / 'measured-call-audit.json', audits)


def build_policy(source, build, names, candidates, bodies, round_number, clang, klee_root,
                 cflags, source_cflags, isolate_failures=False):
    directory = build / ('direct-round-' + str(round_number))
    directory.mkdir()
    objects = []
    includes = ['-I' + str(Path(__file__).resolve().parents[2] / 'include'),
                '-I' + str(klee_root / 'include'), '-I' + str(Path(__file__).parent)]
    compile_audit=[]
    def replacement_source(raw, selected):
        for candidate in sorted(selected, key=lambda item: item['body_begin'], reverse=True):
            prefix = 'klee_print_expr("ODA site=' + str(candidate['id']) + '", 1);\n'
            prefix += ''.join('klee_print_expr("ODA site=' + str(candidate['id']) +
                             ' arg=' + parameter + '", ' + parameter + ');\n'
                             for parameter in ([] if candidate.get('c_stub_report') else candidate['trace_parameters']))
            body = '{\n' + prefix + bodies[candidate['key']][1:-1] + '\n}'
            raw = raw[:candidate['body_begin']] + body.encode() + raw[candidate['body_end']:]
        if selected:
            if (klee_root / 'include/klee/klee.h').is_file():
                raw = b'#include <klee/klee.h>\n' + raw
            else:
                if any(re.search(r'\bklee_(?:assume|make_symbolic)\s*\(',
                                 bodies[candidate['key']]) for candidate in selected):
                    raise ValueError('KLEE header required for relational summary')
                raw = b'extern void klee_print_expr(const char *, ...);\n' + raw
        traced = [c for c in selected if c.get('guard_trace_protocol')]
        if traced:
            from examples.online_summary.guard_diagnostics import instrument_source
            def parse_tree(text):
                result = subprocess.run([clang, '-std=c11', *includes, '-iquote', str(original.parent),
                    *flags, '-DODA_POLICY', '-x', 'c', '-Xclang', '-ast-dump=json', '-fsyntax-only', '-'],
                    input=text.decode(), text=True, capture_output=True, check=True)
                return json.loads(result.stdout)
            try:
                raw = instrument_source(raw, traced, parse_tree)
            except subprocess.CalledProcessError:
                # Let the existing per-candidate compiler isolation report the C error.
                pass
        return raw
    for index, name in enumerate(names):
        original = source / name
        raw = original.read_bytes()
        flags = (source_cflags or {}).get(name, cflags)
        selected = [candidate for candidate in candidates
                    if candidate['file'] == name and candidate['key'] in bodies]
        if selected:
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(replacement_source(raw,selected))
        else:
            path = original
        bitcode = directory / (str(index) + '.bc')
        flags = (source_cflags or {}).get(name, cflags)
        command = [clang, '-std=c11', '-O0', '-g', '-emit-llvm', '-Xclang',
                   '-disable-O0-optnone', *includes, '-iquote', str(original.parent),
                   *flags, '-DODA_POLICY', '-c', str(path), '-o', str(bitcode)]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode and selected and isolate_failures:
            # Isolate within this original translation unit. One bad body must
            # not prevent other independently compilable replacements running.
            (directory/('combined-'+str(index)+'.log')).write_text(result.stderr)
            accepted=[]
            for candidate in selected:
                path.write_bytes(replacement_source(raw,accepted+[candidate]))
                trial=subprocess.run(command,capture_output=True,text=True)
                compile_audit.append(dict(key=candidate['key'],status='compiled' if not trial.returncode else 'compile_failed',
                                          diagnostic=trial.stderr[-2500:] if trial.returncode else None))
                if trial.returncode:
                    bodies.pop(candidate['key'],None)
                else:
                    accepted.append(candidate)
            path.write_bytes(replacement_source(raw,accepted))
            result=subprocess.run(command,capture_output=True,text=True)
        else:
            compile_audit.extend(dict(key=c['key'],status='compiled' if not result.returncode else 'compile_failed')
                                 for c in selected)
        save(directory/'candidate-compilation.json',compile_audit)
        if result.returncode:
            raise ValueError(name + ': ' + result.stderr[-1500:])
        objects.append(bitcode)
    linked = directory / 'linked.bc'
    subprocess.run(['llvm-link-13', *map(str, objects), '-o', str(linked)],
                   check=True, capture_output=True, text=True)
    check_compiled_calls(linked, candidates, bodies, directory)
    subprocess.run(['opt-13', '-internalize', '-internalize-public-api-list=main',
                    '-globaldce', str(linked), '-o', str(build / 'policy.bc')],
                   check=True, capture_output=True, text=True)
    return build / 'policy.bc'


def query_payload(path, text, limit=24000):
    """Keep a whole formula or explicitly omit it; never cut expression bindings."""
    return dict(path=str(path), sha256=hashlib.sha256(text.encode()).hexdigest(),
                characters=len(text), complete=len(text) <= limit,
                text=text if len(text) <= limit else None,
                omission=None if len(text) <= limit else 'exceeds feedback character budget')


def measured_call_edges(path):
    """Read KLEE callgrind Qtime at observed call edges, in microseconds."""
    if not path.is_file():
        return []
    events = []
    caller = caller_file = callee = None
    call_count = 0
    edges = {}
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        if line.startswith('events: '):
            events = line[8:].split()
        elif line.startswith('fl='):
            caller_file = line[3:]
        elif line.startswith('fn='):
            caller = line[3:]
            callee = None
        elif line.startswith('cfn='):
            callee = line[4:]
        elif line.startswith('calls=') and callee:
            call_count = int(line[6:].split()[0])
        elif callee and re.match(r'^\d+\s+\d+\s+', line) and 'Qtime' in events:
            columns = line.split()
            if len(columns) >= 2 + len(events):
                normalized_caller = checkpoint_function_name(caller)
                normalized_callee = checkpoint_function_name(callee)
                key = (caller_file, normalized_caller, normalized_callee)
                entry = edges.setdefault(key, dict(caller_file=caller_file,
                    caller=normalized_caller, callee=normalized_callee,
                    calls=0, queries=0, query_seconds=0.0))
                entry['calls'] += call_count
                entry['queries'] += int(columns[2 + events.index('Q')]) if 'Q' in events else 0
                entry['query_seconds'] += int(columns[2 + events.index('Qtime')]) / 1_000_000
            callee = None
            call_count = 0
    return sorted(edges.values(), key=lambda row: (-row['query_seconds'], row['callee']))


def checkpoint_function_name(name):
    match = re.fullmatch(r'oda_checkpoint_(.+)_round_\d+', name or '')
    return match[1] if match else name


def read_klee_stats(path):
    if not path.is_file():
        return None
    try:
        with sqlite3.connect(path) as connection:
            row = connection.execute(
                'SELECT Queries, SolverQueries, QueryTime, SolverTime, '
                'QueryCacheHits, QueryCacheMisses, Instructions, ExternalCalls '
                'FROM stats ORDER BY rowid DESC LIMIT 1').fetchone()
            columns = {r[1] for r in connection.execute('PRAGMA table_info(stats)')}
            optional = [name for name in ('NumStates', 'States', 'NumBranches', 'InhibitedForks',
                'BranchesConditional', 'BranchesIndirect', 'BranchesSwitch', 'BranchesCall',
                'BranchesMemOp', 'BranchesResolvePointer', 'BranchesAlloc', 'BranchesGetVal',
                'ForkTime', 'ResolveTime', 'TerminationExit', 'TerminationEarly',
                'TerminationSolverError', 'TerminationProgramError') if name in columns]
            details = dict(zip(optional, connection.execute('SELECT '+','.join(optional)+
                ' FROM stats ORDER BY rowid DESC LIMIT 1').fetchone())) if optional and row else {}
        if row:
            return dict(queries=row[0], solver_queries=row[1],
                        query_seconds=row[2] / 1_000_000,
                        solver_seconds=row[3] / 1_000_000,
                        query_cache_hits=row[4], query_cache_misses=row[5],
                        instructions=row[6], external_calls=row[7],
                        state_branch_termination_counters=details,
                        source='KLEE run.stats final cumulative row; time columns in microseconds')
    except (OSError, sqlite3.DatabaseError):
        pass
    return None


def collect_feedback(output, group, execution):
    directory = output / 'klee' / group
    stderr = (output / 'klee' / (group + '.stderr')).read_text(encoding='utf-8', errors='replace')
    errors = []
    for name in execution['errors']:
        text = (directory / name).read_text(encoding='utf-8', errors='replace')
        test = name.split('.', 1)[0]
        query = directory / (test + '.kquery')
        state = re.search(r'^State: (\d+)', text, re.M)
        errors.append(dict(file=name, detail=text, state_id=int(state[1]) if state else None,
                           stack_functions=[checkpoint_function_name(name) for name in
                                            re.findall(r'\bin ([\w.$]+)\(', text)],
                           path_constraints=(query_payload(query, query.read_text(encoding='utf-8'))
                                             if query.is_file() else None)))
    # Unlike testNNNNNN.kquery, this log includes the expression being queried.
    # The standard logger has query/instruction IDs, but no execution-state ID.
    failed_queries = []
    log = directory / 'all-queries.kquery'
    logged_queries = 0
    timed_queries = 0
    logged_seconds = 0.0
    max_query_seconds = 0.0
    failed_logged_queries = 0
    if log.is_file():
        block = []
        with log.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if line.startswith('# Query '):
                    logged_queries += 1
                elapsed = re.search(r'^#\s+(?:OK|FAIL) -- Elapsed: ([\d.eE+-]+)s\b', line)
                if elapsed:
                    seconds = float(elapsed[1])
                    timed_queries += 1
                    logged_seconds += seconds
                    max_query_seconds = max(max_query_seconds, seconds)
                if re.search(r'^#\s+FAIL\b', line):
                    failed_logged_queries += 1
                if line.startswith('# Query ') and block:
                    text = ''.join(block)
                    if re.search(r'^#\s+FAIL\b', text, re.M):
                        failed_queries.append(query_payload(log, text))
                    block = []
                block.append(line)
            text = ''.join(block)
            if re.search(r'^#\s+FAIL\b', text, re.M):
                failed_queries.append(query_payload(log, text))
    stats = read_klee_stats(directory / 'run.stats')
    call_edges = measured_call_edges(directory / 'run.istats')
    previous_group = execution.get('checkpoint_previous_group')
    if previous_group:
        previous = output / 'klee' / previous_group
        previous_stats = read_klee_stats(previous / 'run.stats')
        if stats and previous_stats:
            state_counters = stats.get('state_branch_termination_counters', {})
            stats = {key: max(0, stats[key] - previous_stats[key])
                     for key in stats if isinstance(stats[key], (int, float))} | {
                         'state_branch_termination_counters': state_counters,
                         'state_counters_scope': 'final cumulative counters and current state gauge',
                         'source': 'checkpoint round delta from cumulative KLEE run.stats'}
        previous_edges = {(row['caller_file'], row['caller'], row['callee']): row
                          for row in measured_call_edges(previous / 'run.istats')}
        delta_edges = []
        for row in call_edges:
            prior = previous_edges.get((row['caller_file'], row['caller'], row['callee']), {})
            delta = dict(row)
            for key in ('calls', 'queries', 'query_seconds'):
                delta[key] = max(0, row[key] - prior.get(key, 0))
            if delta['calls'] or delta['queries'] or delta['query_seconds']:
                delta_edges.append(delta)
        call_edges = delta_edges
    from examples.online_summary.guard_diagnostics import diagnose
    guard_diagnostics = diagnose(stderr)
    return dict(errors=errors, guard_diagnostics=guard_diagnostics,
                 replacement_load_failed='ODA checkpoint replacement could not be loaded' in stderr,
                 failed_solver_queries=failed_queries[-2:],
                 failed_solver_query_count=len(failed_queries),
                 solver_measurement=dict(logged_query_count=logged_queries,
                     timed_query_count=timed_queries,
                     logged_solver_seconds=logged_seconds,
                     max_logged_query_seconds=max_query_seconds,
                     failed_logged_query_count=failed_logged_queries,
                     log_threshold_ms=100,
                     klee_wall_seconds=execution.get('seconds'),
                     klee_stats=stats,
                     scope=('checkpoint-round deltas' if previous_group else
                             'run-level cumulative KLEE stats') +
                            ' plus queries logged above 100 ms; call-edge time is separate, '
                            'and individual logged queries have no state-ID association'),
                 measured_call_edges=call_edges,
                 klee_budget_exhausted=execution.get('budget_exhausted', False),
                 solver_query_association='run-level only; standard logger has no state ID',
                path_constraint_scope='matching error test; not the failed branch expression',
                entry_expressions=list(dict.fromkeys(line for line in stderr.splitlines()
                                                    if 'ODA site=' in line)),
                entry_scope='unbound call trace, not a pointee-memory snapshot or error-state binding',
                runtime=stderr[-2000:])


def implicated(candidate, feedback):
    """Repair measured own-body cost too, even without a timeout in a helper."""
    if candidate['key'] in feedback.get('post_ktest_repair_keys',[]):
        return True
    if candidate['key'] in feedback.get('guard_diagnostics', {}).get('repair_keys', []):
        return True
    if needs_direction_repair(candidate, feedback):
        return True
    scoped = candidate_feedback(candidate, feedback)
    return (has_uncovered_goal(candidate, feedback) or feedback.get('replacement_load_failed', False) or
            any('ODA checkpoint replacement could not be loaded' in error.get('detail', '')
                for error in feedback['errors']) or
            any(candidate['name'] in error['stack_functions'] for error in feedback['errors']) or
            bool(budget_costly_callee(candidate, scoped)) or
            bool(budget_costly_entry(scoped)))


def candidate_feedback(candidate, feedback):
    selected = dict(feedback)
    from examples.online_summary.guard_diagnostics import repair_context
    selected['guard_domain_failure'] = repair_context(candidate, feedback.get('guard_diagnostics', {}))
    selected['direction_obligations'] = candidate.get('direction_obligations', [])
    selected['direction_modeling'] = candidate.get('direction_modeling')
    selected['direction_replay'] = feedback.get('post_ktest_validation', {}).get(
        'direction_replay', {}).get(candidate.get('key'))
    selected['errors'] = [error for error in feedback['errors']
                          if candidate['name'] in error['stack_functions'] or
                          'ODA checkpoint replacement could not be loaded' in error.get('detail', '')][:2]
    selected['entry_expressions'] = [line for line in feedback['entry_expressions']
                                     if 'id' in candidate and
                                     'ODA site=' + str(candidate['id']) + ' ' in line][:20]
    reachable = {candidate['name']: candidate.get('file')}
    for key in candidate.get('dependency_context', {}).get('graph', {}):
        file, _, name = key.rpartition('::')
        reachable[name or key] = file or None
    selected['measured_call_edges'] = [row for row in feedback.get('measured_call_edges', [])
        if row['caller'] in reachable and (not reachable[row['caller']] or
            (row['caller_file'] or '').endswith(reachable[row['caller']]))]
    selected['measured_entry_edges'] = [row for row in feedback.get('measured_call_edges', [])
                                        if row['callee'] == candidate['name']]
    selected['cost_scope'] = ('reachable descendant edges and incoming edges to the summary; '
                              'entry time includes own body and descendants, not exclusive cost; '
                              'cumulative times must not be summed')
    return selected


def budget_costly_entry(feedback):
    if not feedback.get('klee_budget_exhausted'):
        return []
    total = (feedback['solver_measurement'].get('klee_stats') or {}).get('query_seconds', 0)
    return [row for row in feedback.get('measured_entry_edges', [])
            if row['query_seconds'] >= max(1.0, total * 0.1)]


def budget_costly_callee(candidate, feedback):
    """Identify costly descendants; symbol removal alone is not optimization."""
    if not feedback.get('klee_budget_exhausted'):
        return []
    total = (feedback['solver_measurement'].get('klee_stats') or {}).get('query_seconds', 0)
    eligible = [row for row in feedback.get('measured_call_edges', [])
                if re.fullmatch(r'[A-Za-z_]\w*', row['callee']) and
                row['callee'] != candidate['name'] and
                row['query_seconds'] >= 1.0 and
                row['query_seconds'] >= total * 0.1]
    return sorted({row['callee'] for row in eligible})


def timed_out_callees(candidate, feedback):
    """Only callees on an observed KLEE solver-timeout stack become blockers."""
    found = set()
    for error in feedback['errors']:
        if 'Query timed out' not in error['detail']:
            continue
        stack = error['stack_functions']
        if candidate['name'] in stack:
            found.update(stack[:stack.index(candidate['name'])])
    return sorted(found)


def feedback_from_run(output, group, execution):
    return json.dumps(collect_feedback(output, group, execution), indent=2)


def run_direct(source, output, build, candidates, names, harness, target, changed_target,
               changes, commit, budget, rounds, klee, clang, klee_root, cflags,
               source_cflags, environment, selection_audit, ldflags=(),
               checkpoint_entry=False, live_entry_summary=False, coverage_feedback=True,
               extra_klee_args=(), baseline_result=None, dependency_scope='direct_target_callees',
               main_klee_budget=None, postcheck_budget=30, prepare_only=False, prepare_diagnostic_seconds=0):
    if prepare_diagnostic_seconds < 0 or (prepare_diagnostic_seconds and not prepare_only):
        raise ValueError('Preparation diagnostic budget requires preparation-only mode')
    if prepare_only and (checkpoint_entry or live_entry_summary):
        raise ValueError('Preparation-only mode requires offline direct C summaries')
    if main_klee_budget is not None and (main_klee_budget < 1 or checkpoint_entry or live_entry_summary):
        raise ValueError('Separate main KLEE budget requires offline mode and a positive budget')
    if postcheck_budget < 1:
        raise ValueError('Post-KTest checking budget must be positive')
    sessions = []
    try:
        report = _run_direct(source, output, build, candidates, names, harness, target,
            changed_target, changes, commit, budget, rounds, klee, clang, klee_root,
            cflags, source_cflags, environment, selection_audit, ldflags,
            checkpoint_entry, sessions, live_entry_summary, coverage_feedback,
            extra_klee_args,baseline_result,dependency_scope,main_klee_budget,postcheck_budget,prepare_only,prepare_diagnostic_seconds)
        report['budget_configuration'] = dict(total_seconds=budget,
            main_klee_seconds=main_klee_budget, postcheck_seconds_per_round=postcheck_budget,
            preparation_diagnostic_seconds_per_round=prepare_diagnostic_seconds,
            scope='separate_main_klee_cap' if main_klee_budget is not None else 'shared_total')
        if not checkpoint_entry and not live_entry_summary:
            report['offline_direct_link']['checkpoint_entry'] = False
            report['offline_direct_link']['live_entry_summary'] = False
            report['offline_direct_link']['pre_generation_witness'] = 'disabled'
            report['offline_direct_link']['baseline_ktest_required'] = False
        save(output / 'report.json',report)
        return report
    finally:
        for session in sessions:
            session.abort()


def _run_direct(source, output, build, candidates, names, harness, target, changed_target,
                changes, commit, budget, rounds, klee, clang, klee_root, cflags,
                source_cflags, environment, selection_audit, ldflags,
                checkpoint_entry, sessions, live_entry_summary, coverage_feedback=True,
                extra_klee_args=(),baseline_result=None,dependency_scope='direct_target_callees',
                main_klee_budget=None,postcheck_budget=30,prepare_only=False,prepare_diagnostic_seconds=0):
    path_validation = not checkpoint_entry and not live_entry_summary
    libc=next((arg.split('=',1)[1] for arg in extra_klee_args if arg.startswith('--libc=')),'klee')
    if live_entry_summary and not checkpoint_entry:
        raise ValueError('Live entry generation requires entry checkpoints')
    if checkpoint_entry:
        if len(candidates) != 1:
            raise ValueError('Entry checkpoints require exactly one selected candidate')
        if '...' in candidates[0].get('signature', ''):
            raise ValueError('Entry checkpoint loader does not support variadic candidates')
        CheckpointKleeRun.require_runtime(klee, live_entry=live_entry_summary)
    # General relation discovery is the primary route. The old verified
    # decimal template is only a separately reported fallback.
    model = None
    harness_text = (source / harness).read_text(encoding='utf-8')
    active = {}
    iterations = []
    feedback = ''
    runtime_feedback = None
    last_runtime_feedback = {}
    validation_feedback = {}
    effect_checks = {}
    regression_tests = set()
    model_seconds = 0.0
    relation_discovery_seconds = sum(c.get('target_relation_analysis', {}).get('seconds', 0)
                                    for c in candidates)
    build_seconds = relation_discovery_seconds
    policy_seconds = 0.0
    main_klee_allocated = 0
    policy = None
    policy_active = {}
    group = None
    checkpoint_run = None
    entry_report = None
    interface_errors={c['key']:interface_error(c,structured=not path_validation) for c in candidates}
    prefix = None
    generate_at_entry = True
    # The baseline is an independent comparison run, not a generation gate.
    # Direct-C generation requires neither its KTests nor original witness replay.
    if path_validation and candidates and baseline_result is None:
        baseline_result = execute_klee(output,build,'baseline',
            min(budget,main_klee_budget or budget),klee,environment,
            extra_args=extra_klee_args)
    if prepare_only and baseline_result:
        runtime_feedback = collect_feedback(output, 'baseline', baseline_result)
    if live_entry_summary:
        candidate = candidates[0]
        candidate.pop('entry_contract', None)
        captures = output / 'entry-contracts' / 'captures'
        captures.mkdir(parents=True)
        started = time.monotonic()
        build_policy(source, build, names, candidates,
            {candidate['key']: capture_body(candidate, stop=False)}, 0,
            clang, klee_root, cflags, source_cflags)
        build_seconds += time.monotonic() - started
        live_environment = dict(environment, ODA_ENTRY_CONTEXT_DIR=str(captures))
        live_environment.pop('ODA_ONLINE_CONTEXT', None)
        checkpoint_run = CheckpointKleeRun(output, build, klee, live_environment,
            candidate['name'], max(1, min(budget // 3, int(budget - build_seconds))))
        sessions.append(checkpoint_run)
        prefix = checkpoint_run.start('direct-policy-0', live_entry=True)
        policy_seconds += prefix['seconds']
        records = [parse_capture(path, candidate) for path in sorted(captures.glob('entry-*.txt'))]
        generate_at_entry = bool(prefix['entry_paused'] and records and
                                 all(r['checkpoint_origin'] for r in records))
        entry_report = dict(status='captured' if generate_at_entry else 'no_live_entry',
            scope='selected first entry in the live policy process',
            all_calls_covered=False, globals_captured=False, records=records,
            seconds=build_seconds + prefix['seconds'], prefix=prefix,
            process_id=checkpoint_run.process.pid,
            scope_rule='Observed state only. Use a safe executable guard and exact original '
                       'fallback for later calls or other states. Incomplete memory is unknown.')
        if generate_at_entry:
            candidate['entry_contract'] = entry_report
        else:
            policy, group = prefix, 'direct-policy-0'
        save(output / 'entry-contracts' / 'report.json', entry_report)
        save(output / 'entry-contract-inventory.json', candidates)
    elif candidates:
        entry_report = collect_entry_contracts(source, build,
            [c for c in candidates if not interface_errors[c['key']]], names,
            output / 'entry-contracts', klee, clang, klee_root, cflags,
            source_cflags, environment, budget=min(10, max(1, budget // 10)),libc=libc,
            stop_at_entry=len(candidates)==1)
        # Includes probe compilation and execution; no hidden free method discovery.
        build_seconds += entry_report['seconds']
        save(output / 'entry-contract-inventory.json', candidates)
    if not candidates and not prepare_only:
        group = 'direct-policy-1'
        policy = execute_klee(output, build, group, min(budget,main_klee_budget or budget), klee, environment,
                              bitcode_group='baseline',extra_args=extra_klee_args)
        policy['original_fallback']=True
        policy_seconds = policy['seconds']
    for number in range(1, rounds + 1) if candidates and generate_at_entry else ():
        if budget - model_seconds - build_seconds - policy_seconds < 1:
            break
        round_dir = output / 'offline' / ('direct-round-' + str(number))
        round_dir.mkdir(parents=True)
        events = []
        previous_active = dict(active)
        generation_pool=max(0,budget-model_seconds-build_seconds-policy_seconds)/2
        pending=[c for c in candidates if not interface_errors[c['key']] and
                 (c['key'] not in active or runtime_feedback is None or implicated(c,runtime_feedback))]
        for candidate in candidates:
            previous_body = active.get(candidate['key'])
            if interface_errors[candidate['key']]:
                events.append(dict(site=candidate['id'],key=candidate['key'],round=number,
                    attempted=False,generated=False,reused=False,changed_body=False,seconds=0,
                    status='unsupported_interface',failure=interface_errors[candidate['key']]))
                continue
            if previous_body is not None and runtime_feedback is not None and not implicated(candidate, runtime_feedback):
                events.append(dict(site=candidate['id'], key=candidate['key'], round=number,
                                   generated=False, reused=previous_body is not None,
                                   failure=None, seconds=0.0, reason='no_implicated_error_stack',
                                   changed_body=(body_changed(previous_body, candidate['original_body'])
                                                 if previous_body is not None else False)))
                continue
            site_dir = round_dir / str(candidate['id'])
            site_dir.mkdir()
            site_feedback = validation_feedback.get(candidate['key']) or (candidate_feedback(candidate, runtime_feedback)
                             if runtime_feedback is not None else
                             validation_feedback.get(candidate['key'], feedback))
            if runtime_feedback is not None:
                cost_feedback=candidate_feedback(candidate,runtime_feedback)
                last_runtime_feedback[candidate['key']] = cost_feedback
                blockers = set(optimization_calls(candidate))
                blockers.update(timed_out_callees(candidate, cost_feedback))
                blockers.update(budget_costly_callee(candidate, cost_feedback))
                candidate['optimization_calls'] = sorted(blockers)
                candidate['measured_cost'] = dict(
                    solver=cost_feedback['solver_measurement'],
                    call_edges=cost_feedback['measured_call_edges'],
                    entry_edges=cost_feedback['measured_entry_edges'],
                    timeout_stacks=[dict(file=error['file'],
                                         functions=error['stack_functions'])
                                    for error in cost_feedback['errors']
                                    if 'Query timed out' in error['detail']],
                    optimization_targets=sorted(blockers),
                    attribution='KLEE callgrind query time is cumulative for observed call edges; '
                                'a single run does not establish general per-function cost')
            generation_started = time.time()
            relation_budget = min(3600 if path_validation else 110,generation_pool/max(1,len(pending)),
                                  max(0,budget-model_seconds-build_seconds-policy_seconds)/2)
            pending=[c for c in pending if c['key']!=candidate['key']]
            if relation_budget<2:
                events.append(dict(site=candidate['id'],key=candidate['key'],round=number,
                    attempted=False,generated=False,reused=False,changed_body=False,seconds=0,
                    status='not_attempted_budget',failure='No generation budget remains for this candidate'))
                continue
            llm_started = time.monotonic()
            body, failure = None, None
            candidate.pop('input_relation_verification',None)
            candidate.pop('relation_generation_route',None)
            candidate.pop('ktest_validation',None)
            candidate.pop('c_stub_report',None)
            try:
                if model is None:
                    config = load_llm_config_from_env()
                    model = OpenAICompatLLM(config)
                body, seconds, failure = generate(candidate,harness_text,site_feedback,
                    site_dir,model,previous_body,verification=dict(source=source,build=build,names=names,
                        clang=clang,klee=klee,klee_root=klee_root,cflags=cflags,
                        source_cflags=source_cflags,budget=relation_budget,
                        planning_budget=min(60,relation_budget-min(45,relation_budget/2)),
                        validation_mode='ktest_paths' if path_validation else 'bounded_equivalence',
                        **(dict(environment=environment, target=changed_target,libc=libc)
                           if path_validation else {})))
            except (ValueError,OSError) as exc:
                seconds=time.monotonic()-llm_started
                failure=('C stub generation unavailable: ' if path_validation else 'Structured relation unavailable: ')+str(exc)[-500:]
            relation_seconds=seconds
            if body is None and not path_validation:
                remaining=max(0,budget-model_seconds-build_seconds-policy_seconds-seconds)
                fallback, fallback_seconds, fallback_failure=synthesize_input_relation(candidate,site_feedback,
                    source,build,names,site_dir/'relations',clang,klee,klee_root,cflags,source_cflags,
                    budget=min(30,remaining/3))
                seconds+=fallback_seconds; relation_seconds+=fallback_seconds
                if fallback is not None:
                    body=fallback; failure=None
                    candidate['relation_generation_route']='verified_decimal_fallback'
                else:
                    candidate['template_fallback_failure']=fallback_failure
            elif body is not None:
                candidate['relation_generation_route']=('provisional_direct_c' if path_validation
                                                        else 'verified_structured_relation')
            model_seconds += seconds
            generation_pool=max(0,generation_pool-seconds)
            effect_validation = None
            if body is not None and body_changed(body, candidate['original_body']) and not path_validation:
                started = time.monotonic()
                effect_validation = validate_effects(candidate, body, source, names,
                    site_dir / 'native-effects', clang, cflags, source_cflags, ldflags)
                effect_checks[candidate['key']] = effect_validation
                build_seconds += time.monotonic() - started
                save(site_dir / 'effect-validation.json', effect_validation)
                if effect_validation['status'] == 'rejected':
                    failure = 'Native effect validation failed: ' + json.dumps(effect_validation)
                    body = None
            if body is not None:
                active[candidate['key']] = body
                validation_feedback.pop(candidate['key'], None)
                (site_dir / 'body.c').write_text(body, encoding='utf-8')
            else:
                # A rejected candidate must not silently reuse the old body.
                active.pop(candidate['key'], None)
                effect_checks.pop(candidate['key'], None)
                validation_feedback[candidate['key']] = validation_rejection_feedback(
                    candidate, failure, site_dir, previous_body,
                    last_runtime_feedback.get(candidate['key']), effect_validation)
            event = dict(site=candidate['id'], key=candidate['key'], round=number,
                          generation_started=generation_started,
                          live_entry_process_id=(entry_report['process_id'] if live_entry_summary else None),
                          generated=body is not None, failure=failure, seconds=seconds,
                          attempted=True, generation_budget_seconds=relation_budget,
                          input_relation_seconds=relation_seconds,
                          input_relation_verification=candidate.get('input_relation_verification'),
                          relation_generation_route=candidate.get('relation_generation_route'),
                          structured_relation_report=candidate.get('structured_relation_report'),
                          c_stub_report=candidate.get('c_stub_report'),
                          reused=False,
                          effect_validation=effect_validation,
                          measured_cost=candidate.get('measured_cost'),
                         changed_from_previous=(body is not None and (previous_body is None or
                                                body_changed(body, previous_body))),
                         changed_body=(body_changed(active[candidate['key']], candidate['original_body'])
                                       if candidate['key'] in active else False))
            events.append(event)
            save(round_dir/'generation-progress.json', dict(events=events, total_candidates=len(candidates)))
        record = dict(number=number, events=events, candidate_keys=sorted(active))
        iterations.append(record)
        if runtime_feedback is not None and set(active) == set(previous_active) and all(
                not body_changed(body, previous_active[key]) for key, body in active.items()):
            record['repair_stop_reason'] = 'No body changed after feedback; retain prior KLEE result'
            break
        if not active:
            runtime_feedback = None
            feedback = 'Candidate generation/validation failed; repair these candidates: ' + json.dumps(
                {event['key']: event['failure'] for event in events if event.get('failure')})
            record['feedback'] = feedback
            continue
        started = time.monotonic()
        proposed=dict(active)
        try:
            build_policy(source, build, names, candidates, active, number, clang,
                         klee_root, cflags, source_cflags, isolate_failures=path_validation)
            for event in events:
                if event.get('generated') and event['key'] not in active:
                    event.update(status='compile_failed',changed_body=False,
                        failure='Candidate rejected during isolated translation-unit compilation; see build audit')
                    candidate=next(c for c in candidates if c['key']==event['key'])
                    audit_file=build/('direct-round-'+str(number))/'candidate-compilation.json'
                    details=json.loads(audit_file.read_text()) if audit_file.exists() else []
                    failure=next((r.get('diagnostic') for r in details if r['key']==event['key']),None) or event['failure']
                    validation_feedback[event['key']]=validation_rejection_feedback(candidate,
                        'Compilation failed: '+failure,round_dir/str(candidate['id']),proposed[event['key']],
                        last_runtime_feedback.get(event['key']))
            record['candidate_keys']=sorted(active)
            record['linked_candidate_keys']=sorted(active)
        except (ValueError, subprocess.CalledProcessError) as exc:
            runtime_feedback = None
            build_seconds += time.monotonic() - started
            feedback = 'Compilation/link failed: ' + str(exc)[-2500:]
            record['feedback'] = feedback
            for candidate in candidates:
                validation_feedback[candidate['key']] = validation_rejection_feedback(
                    candidate, feedback, round_dir / str(candidate['id']),
                    active.get(candidate['key']), last_runtime_feedback.get(candidate['key']))
            continue
        build_seconds += time.monotonic() - started
        if prepare_only and not prepare_diagnostic_seconds:
            save(output/'prepared-candidates.json', candidates)
            save(output/'prepared-summaries.json', active)
            return dict(status='prepared', commit=commit, target=target,
                execution_mode='offline_prepare_only', candidates=[c['key'] for c in candidates],
                offline_direct_link=dict(iterations=iterations, model_seconds=model_seconds,
                    build_seconds=build_seconds, klee_seconds=0, prepared_keys=sorted(active),
                    summary_domain='guarded_original_fallback', original_fallback=True),
                prepared_module=str(build/'policy.bc'), prepared_module_sha256=hashlib.sha256(
                    (build/'policy.bc').read_bytes()).hexdigest())
        remaining = budget - model_seconds - build_seconds - policy_seconds
        if remaining < 1:
            record['feedback'] = 'Policy budget exhausted before KLEE'
            break
        group = 'direct-policy-' + str(number)
        # Keep a visible, charged reserve for post-test checking. The main
        # process exits before any checker or subsequent model request starts.
        check_reserve = min(postcheck_budget, remaining/3) if path_validation else 0
        round_budget = max(1, min(budget // rounds, int(remaining-check_reserve)))
        if prepare_only and prepare_diagnostic_seconds:
            round_budget = min(round_budget, prepare_diagnostic_seconds)
        if main_klee_budget is not None:
            main_remaining = int(main_klee_budget-main_klee_allocated)
            if main_remaining < 1:
                record['feedback'] = 'Separate main KLEE budget exhausted'
                break
            round_budget = min(round_budget,main_remaining,max(1,int(main_klee_budget//rounds)))
            main_klee_allocated += round_budget
        if checkpoint_entry:
            if checkpoint_run is None:
                checkpoint_run = CheckpointKleeRun(output, build, klee, environment,
                    candidates[0]['name'], round_budget)
                sessions.append(checkpoint_run)
                policy = checkpoint_run.start(group)
            else:
                policy = checkpoint_run.resume(build / 'policy.bc', group, round_budget)
        else:
            query_defaults = ('--write-kqueries', '--use-query-log=all:kquery',
                              '--min-query-time-to-log=100ms',
                              '--log-timed-out-queries=true')
            # Shared A/B options may already provide these singleton flags.
            # Preserve explicit values and other repeatable KLEE arguments.
            supplied_options = {arg.split('=', 1)[0] for arg in extra_klee_args}
            query_args = (*extra_klee_args, *(arg for arg in query_defaults
                          if arg.split('=', 1)[0] not in supplied_options))
            policy = execute_klee(output, build, group, round_budget, klee,
                                  environment, bitcode_group='policy',
                                  record_test_times=True,
                                  extra_args=query_args)
        policy_active = dict(active)
        if not active:
            policy['original_fallback']=True
        policy_seconds += policy['seconds']
        record['klee'] = policy
        if policy.get('exit_code') and not (output/'klee'/group/'info').exists():
            save(round_dir/'klee-startup-failure.json', dict(
                status='klee_startup_failed', execution=policy,
                reason='KLEE exited before creating execution info; no semantic repair feedback'))
            raise RuntimeError('KLEE did not initialize; see ' + str(
                round_dir/'klee-startup-failure.json'))
        runtime_feedback = collect_feedback(output, group, policy)
        from examples.online_summary.guard_diagnostics import diagnose
        runtime_feedback['guard_diagnostics'] = diagnose(
            (output/'klee'/(group+'.stderr')).read_text(encoding='utf-8', errors='replace'), candidates)
        save(round_dir/'guard-diagnostics.json', runtime_feedback['guard_diagnostics'])
        if path_validation and active:
            checked = validate_ktests(source,build,[c for c in candidates if c['key'] in active],names,active,
                sorted(set((output/'klee'/group).glob('*.ktest')) | regression_tests),round_dir/'ktest-validation',
                clang,klee,klee_root,cflags,source_cflags,environment,
                budget=min(check_reserve,max(0,budget-model_seconds-build_seconds-policy_seconds)),
                target=changed_target,libc=libc)
            build_seconds += checked['seconds']
            record['ktest_validation']=checked
            regression_tests.update(Path(path) for path in checked.get('rejected_tests',[]))
            record['regression_ktests']=sorted(map(str,regression_tests))
            runtime_feedback['post_ktest_validation']=checked
            runtime_feedback['post_ktest_repair_keys']=(
                [c['key'] for c in candidates if c['key'] in active] if checked['status']=='rejected' else [])
            for candidate in candidates:
                candidate['ktest_validation']=checked
                if checked['status']=='rejected' and candidate['key'] in active:
                    failures=[row for row in checked['tests'] if row.get('status')=='rejected']
                    semantic_feedback=dict(status='rejected',failure_kind='concrete_call_mismatch',
                        phase='post_ktest',reason='Generated KTest has different actual call behavior',
                        counterexamples=[dict(decoded=row.get('mismatch') or {k:row.get(k) for k in (
                            'original_target_lines','summary_target_lines','original_target_branches','summary_target_branches')},
                            detail=row['ktest']) for row in failures])
                    candidate.setdefault('structured_relation_report',{})['last_feedback']=semantic_feedback
                    validation_feedback[candidate['key']]=validation_rejection_feedback(
                        candidate,'Post-KTest behavior mismatch',round_dir/str(candidate['id']),
                        active[candidate['key']],runtime_feedback,semantic_feedback)
        record['summary_lifecycle']=summary_lifecycle(candidates,
            (output/'klee'/(group+'.stderr')).read_text(encoding='utf-8',errors='replace'),policy_active)
        feedback_budget = min(15, max(0, budget-model_seconds-build_seconds-policy_seconds))
        if coverage_feedback and number < rounds and feedback_budget >= 3:
            feedback_tests=sorted((output/'klee'/group).glob('*.ktest'))
            if path_validation:
                feedback_tests=[original_input_test(test,round_dir/'original-inputs')[0] for test in feedback_tests]
            original_coverage = original_feedback(source, build/'native',
                feedback_tests, changed_target,
                round_dir/'original-coverage', budget=feedback_budget)
            runtime_feedback['branch_coverage_feedback'] = original_coverage
            build_seconds += original_coverage['seconds']
        measurement = dict(solver=runtime_feedback['solver_measurement'],
                           call_edges=runtime_feedback['measured_call_edges'],
                           timeout_stacks=[dict(file=error['file'],
                                                functions=error['stack_functions'])
                                           for error in runtime_feedback['errors']
                                           if 'Query timed out' in error['detail']],
                           attribution='KLEE callgrind Qtime is observed call-edge query time; '
                                       'logged query durations have no state ID')
        save(round_dir / 'measured-cost.json', measurement)
        record['measurement_file'] = str(round_dir / 'measured-cost.json')
        feedback = json.dumps(runtime_feedback, indent=2)
        (round_dir / 'feedback.txt').write_text(feedback, encoding='utf-8')
        record['feedback_file'] = str(round_dir / 'feedback.txt')
        missing=[c['key'] for c in candidates if c['key'] not in active and not interface_errors[c['key']]]
        record['repair_keys'] = [candidate['key'] for candidate in candidates
                                 if candidate['key'] in missing or
                                 (candidate['key'] in active and implicated(candidate, runtime_feedback))]
        if (not runtime_feedback.get('post_ktest_repair_keys') and
                not runtime_feedback.get('guard_diagnostics', {}).get('repair_keys') and
                not any(needs_direction_repair(c, runtime_feedback) for c in candidates) and
                not missing and
                not policy['errors'] and policy['exit_code'] == 0 and not policy['budget_exhausted']
                and not any(has_uncovered_goal(c, runtime_feedback) for c in candidates)):
            break
        if not record['repair_keys']:
            record['repair_stop_reason'] = 'No candidate tied to an error stack or measured costly entry/descendant'
            break
    if prepare_only:
        # Preparation must never silently turn into a measured baseline run.
        if prepare_diagnostic_seconds and active:
            started=time.monotonic()
            build_policy(source,build,names,candidates,active,rounds+1,clang,klee_root,
                         cflags,source_cflags,isolate_failures=True)
            build_seconds+=time.monotonic()-started
        else:
            active={}
            shutil.copyfile(build/'baseline.bc', build/'policy.bc')
        save(output/'prepared-candidates.json', candidates)
        save(output/'prepared-summaries.json', active)
        return dict(status='prepared' if active else 'no_acceptable_summary', commit=commit, target=target,
            execution_mode='offline_prepare_only', candidates=[c['key'] for c in candidates],
            offline_direct_link=dict(iterations=iterations, model_seconds=model_seconds,
                build_seconds=build_seconds, klee_seconds=policy_seconds, prepared_keys=sorted(active),
                preparation_diagnostic_seconds_per_round=prepare_diagnostic_seconds,
                summary_domain='guarded_original_fallback', original_fallback=True),
            prepared_module=str(build/'policy.bc'), prepared_module_sha256=hashlib.sha256(
                (build/'policy.bc').read_bytes()).hexdigest())
    if checkpoint_run is not None:
        # Rejection or an unreached timed entry must continue with the real body,
        # using the saved state/prefix instead of restarting the harness.
        remaining = budget - model_seconds - build_seconds - policy_seconds
        if (policy is None or (not generate_at_entry and policy['budget_exhausted'])) and remaining >= 1:
            group = 'direct-policy-' + str(rounds + 1)
            policy = checkpoint_run.resume(build / 'baseline.bc', group, max(1, int(remaining)))
            policy['original_fallback'] = True
            policy_seconds += policy['seconds']
            policy_active = {}
        exit_code = checkpoint_run.stop()
        if policy is not None:
            policy['exit_code'] = exit_code
            if prefix is not None and group != 'direct-policy-0':
                directory = output / 'klee' / group
                # Prefix paths that completed before the selected entry remain valid.
                for path in (output / 'klee' / 'direct-policy-0').glob('test*.*'):
                    shutil.copy2(path, directory / path.name)
                policy['tests'] = len(list(directory.glob('*.ktest')))
                policy['errors'] = sorted(p.name for p in directory.glob('*.err'))
    if policy is None and path_validation:
        remaining=budget-model_seconds-build_seconds-policy_seconds
        if main_klee_budget is not None:
            remaining=min(remaining,main_klee_budget-main_klee_allocated)
        if remaining>=1:
            group='direct-policy-'+str(rounds+1)
            policy=execute_klee(output,build,group,int(remaining),klee,environment,
                                bitcode_group='baseline',extra_args=extra_klee_args)
            policy['original_fallback']=True
            policy_seconds+=policy['seconds']
            policy_active={}
    if policy is None:
        report = dict(status='no_acceptable_summary', commit=commit, target=changed_target['key'],
                      dependency_scope=dependency_scope, budget_seconds=budget,
                      candidates=[candidate['key'] for candidate in candidates],
                      selection_audit=selection_audit, groups={}, coverage_comparison={},
                       offline_direct_link=dict(iterations=iterations, model_seconds=model_seconds,
                           build_seconds=build_seconds, klee_seconds=policy_seconds, executed_keys=[],
                           effective_summary_keys=[], summary_lifecycle=summary_lifecycle(candidates), checkpoint_entry=checkpoint_entry,
                           live_entry_summary=live_entry_summary,
                           entry_contract_collection=entry_report),
                      limitations=['No post-generation policy execution completed; inspect the '
                                   'entry record for prefix execution and budget exhaustion.'])
        report['candidate_progress']=candidate_progress(candidates,iterations)
        save(output / 'report.json', report)
        return report
    baseline = baseline_result or execute_klee(output, build, 'baseline', min(budget,main_klee_budget or budget), klee, environment,
                                               extra_args=extra_klee_args)
    runner = Runner(output)
    runner.state = dict(config=default_config(dict(target=target, replay_timeout=3)),
                        target_key=changed_target['key'], functions=[changed_target],
                        changes=changes)
    groups = {}
    for label, execution, directory in (('baseline', baseline, 'baseline'),
                                        ('policy', policy, group)):
        tests = runner.tests(dict(directory=str(output / 'klee' / directory)))
        excluded_by_path_check = 0
        if label == 'policy' and path_validation and not policy.get('original_fallback'):
            # Preserve every generated artifact, but credit only checked inputs.
            # Union checked tests across restarts instead of dropping early gains.
            checked_tests = [Path(path) for iteration in iterations
                             for path in iteration.get('ktest_validation',{}).get('accepted_tests',[])]
            excluded_by_path_check = sum(len(iteration.get('ktest_validation',{}).get('tests',[])) -
                len(iteration.get('ktest_validation',{}).get('accepted_tests',[])) for iteration in iterations)
            tests = list(dict.fromkeys(checked_tests))
        replay_tests=tests
        if label=='policy' and path_validation:
            replay_tests=[original_input_test(test,output/'original-inputs')[0] for test in tests]
        replay = runner.replay(build / 'native', replay_tests, label, require_marker=False) if tests else []
        for row,test,replayed in zip(replay,tests,replay_tests):
            row['source_ktest']=str(test)
            row['original_input_ktest']=str(replayed)
        if replay:
            for index, row in enumerate(replay):
                if not row['valid']:
                    (output / 'replay' / label / f'{index}.profraw').unlink(missing_ok=True)
        valid = sum(row['valid'] for row in replay)
        replay_seconds = sum(row['seconds'] for row in replay)
        groups[label] = dict(klee=execution, real_replays=valid,
                             excluded_by_path_check=excluded_by_path_check,
                             invalid_replays=len(replay) - valid,
                             replay_seconds=replay_seconds,
                             total_charged_seconds=(policy_seconds + model_seconds +
                                                    build_seconds + replay_seconds
                                                    if label == 'policy' else
                                                    execution['seconds'] + replay_seconds),
                             coverage=runner.coverage(build / 'native', label) if valid else None,
                             censored=bool(execution['budget_exhausted'] or execution['exit_code']
                                           or execution['errors'] or not valid),
                             termination=('budget_exhausted' if execution['budget_exhausted'] else
                                          'klee_error' if execution['exit_code'] or execution['errors'] else
                                          'no_valid_replays' if not valid else 'completed'))
    from examples.online_summary.run_dynamic import compare_coverage
    executed = sorted({candidate['key'] for candidate in candidates
                   if 'ODA site=' + str(candidate['id']) in
                   (output / 'klee' / (group + '.stderr')).read_text(encoding='utf-8', errors='replace')})
    final_round = int(group.rsplit('-', 1)[-1])
    last_events = next((row['events'] for row in iterations
                        if row['number'] == final_round), [])
    final_log = (output / 'klee' / (group + '.stderr')).read_text(encoding='utf-8', errors='replace')
    structured_keys={c['key'] for c in candidates if c.get('structured_relation_report') or c.get('c_stub_report')}
    lifecycle=summary_lifecycle(candidates,final_log,policy_active)
    effective = sorted(event['key'] for event in last_events
                       if event['changed_body'] and event['key'] in executed and
                       event['key'] in policy_active and
                       (event['key'] not in structured_keys or lifecycle[event['key']]['effective_summary_used']))
    for row in selection_audit:
        if row['key'] in effective:
            row['effect_verification'] = effect_checks.get(row['key'], {}).get('status', 'not_checked')
    report = dict(status=('partial' if any(row['censored'] for row in groups.values()) else
                          'no_candidate' if not candidates else
                          'provisional' if effective else 'no_effective_summary'),
                  commit=commit, target=changed_target['key'], dependency_scope=dependency_scope,
                  budget_seconds=budget, candidates=[candidate['key'] for candidate in candidates],
                   selection_audit=selection_audit, offline_direct_link=dict(iterations=iterations,
                       model_seconds=model_seconds, build_seconds=build_seconds,
                       klee_seconds=policy_seconds, executed_keys=executed,
                       effective_summary_keys=effective,
                       checkpoint_entry=checkpoint_entry,
                       live_entry_summary=live_entry_summary,
                       entry_contract_collection=entry_report,
                       checkpoint_live_output=(str(checkpoint_run.live)
                                               if checkpoint_run is not None else None),
                      native_effect_checks={key: effect_checks.get(key, dict(status='not_checked'))
                                            for key in effective},
                       feedback_kind='error-matched path constraints, failed solver queries, per-site repair'),
                  groups=groups, coverage_comparison=compare_coverage(groups),
                  limitations=['Direct source replacement preserves the original C signature, but the '
                               'generated body is a provisional exploration candidate, not an equivalence proof.',
                               'An unchanged replacement body is reported as no effective summary.',
                                ('Entry checkpoints retain complete KLEE execution states in the live process; '
                                 'they do not survive process exit.' if checkpoint_entry else
                                 'Call-entry expression and solver query logs do not restore a complete KLEE state.'),
                               'Only original-source native replay counts changed-region coverage.'])
    report['offline_direct_link']['unresolved_simplifications'] = sorted(
        candidate['key'] for candidate in candidates if candidate['key'] not in active)
    final_log = (output / 'klee' / (group + '.stderr')).read_text(encoding='utf-8', errors='replace')
    report['offline_direct_link']['relational_fast_path_hits'] = {
        candidate['key']: final_log.count('ODA_RELATION_FAST ' + candidate['key'])
        for candidate in candidates if candidate.get('input_relation_verification')}
    report['offline_direct_link']['input_relation_verification'] = {
        candidate['key']: candidate['input_relation_verification'] for candidate in candidates
        if candidate.get('input_relation_verification')}
    report['offline_direct_link']['relation_discovery_seconds'] = relation_discovery_seconds
    report['offline_direct_link']['relation_generation_routes'] = {
        c['key']:c.get('relation_generation_route') for c in candidates}
    report['offline_direct_link']['structured_relations'] = {
        c['key']:c['structured_relation_report'] for c in candidates if c.get('structured_relation_report')}
    report['offline_direct_link']['c_stubs'] = {
        c['key']:c['c_stub_report'] for c in candidates if c.get('c_stub_report')}
    report['offline_direct_link']['summary_representation']=('llm_generated_same_signature_c' if path_validation
                                                            else 'historical_structured_relation')
    report['offline_direct_link']['summary_lifecycle'] = lifecycle
    report['offline_direct_link']['validation_mode']='ktest_paths' if path_validation else 'bounded_equivalence'
    if path_validation:
        report['offline_direct_link']['summary_domain']='guarded_original_fallback'
        report['offline_direct_link']['unmodeled_inputs']='original_body'
        report['limitations'].append('Guard misses execute the original body. Guards and modeled bodies '
                                    'remain proposals checked on actual KTests, not whole-domain proofs; '
                                    'fallback alone does not prove soundness within the modeled domain.')
    report['offline_direct_link']['branch_coverage_feedback']=coverage_feedback
    report['offline_direct_link']['effective_structured_summary_keys_any_round']=sorted({
        key for iteration in iterations for key,state in iteration.get('summary_lifecycle',{}).items()
        if state['effective_summary_used']})
    report['limitations'].append('Measured call-edge query time and compiled call removal do not prove '
                                'general function cost or solver speedup; opaque indirect targets remain unproven.')
    report['limitations'].append('Native effect checks cover bounded inputs for supported '
                                 'integer-output/string-input signatures; dynamic ownership, '
                                 'unseen inputs and other hidden state are not proven equivalent.')
    report['candidate_progress']=candidate_progress(candidates,iterations)
    save(output / 'report.json', report)
    return report
