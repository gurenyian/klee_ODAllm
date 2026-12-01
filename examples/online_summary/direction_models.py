"""Direction obligations and finite replay evidence for direct C summaries.

These are modeling objectives, never assumed caller constraints or proofs.
The LLM still emits ordinary same-signature C, not an executable relation DSL.
"""
import hashlib
import json
import re


def prefix_conditions(goal, field):
    """Drop this decision and its descendants, not the constraints reaching it."""
    result = []
    for item in goal.get(field, []):
        if (item.get('line') == goal.get('line') and
                item.get('condition') == goal.get('condition')):
            break
        result.append(item)
    return result


def direction_obligations(candidate):
    result = {}
    for goal in candidate.get('target_goals', []):
        prefix = prefix_conditions(goal, 'path_conditions')
        paths = prefix_conditions(goal, 'path_predicate_cases')
        outcomes = goal.get('modeling_outcome_cases')
        if outcomes is None:
            # Old frozen inventories lack the opposite AST-derived binding.
            # Keep the objective, but do not invent an inverse or negate a
            # conjunction of output requirements from a different outcome.
            known = {row['required_outcome']: row for row in goal.get('predicate_outcome_cases', [])}
            outcomes = [known.get(value, dict(required_outcome=value, alternatives=[dict(
                output_requirements=[], other_conditions=[], unresolved=[dict(
                    condition=goal.get('condition', ''), required_outcome=value)])]))
                for value in ('true', 'false')]
        for outcome in outcomes:
            is_switch = goal.get('predicate_kind') == 'switch'
            row = dict(line=goal.get('switch_line', goal.get('line')) if is_switch else goal.get('line'),
                condition=goal.get('switch_selector') if is_switch else goal.get('condition', ''),
                outcome=outcome['required_outcome'],
                predicate_kind=goal.get('predicate_kind', 'condition'),
                selector=goal.get('switch_selector'),
                source_offset=goal.get('condition_offset'),
                alternatives=outcome.get('alternatives', []),
                prefix_conditions=prefix, prefix_predicate_cases=paths,
                combination='all prefix groups AND one current alternative; alternatives are OR',
                reachability='unknown_until_original_replay')
            identity = json.dumps([candidate['key'], row], sort_keys=True)
            row['id'] = 'dir_' + hashlib.sha256(identity.encode()).hexdigest()[:16]
            result.setdefault(row['id'], row)
    return list(result.values())


def modeling_report(obligations, cases, unmodeled=()):
    """Do not turn an LLM's infeasibility claim or case label into evidence."""
    by_id = {row['id']: row for row in obligations}
    reasons = {}
    for row in unmodeled:
        if not isinstance(row, dict) or row.get('direction_id') not in by_id:
            raise ValueError('Unknown unmodeled direction_id')
        if not isinstance(row.get('reason'), str) or not row['reason'].strip():
            raise ValueError('Unmodeled direction needs a concrete reason')
        reasons[row['direction_id']] = row
    rows = []
    for goal in obligations:
        matching = [case['id'] for case in cases if goal['id'] in case.get('direction_ids', [])]
        missing = reasons.get(goal['id'], {})
        rows.append(dict(direction_id=goal['id'], line=goal['line'], outcome=goal['outcome'],
            case_ids=matching, status='modeled_provisional' if matching else 'unmodeled',
            reason=None if matching else missing.get('reason', 'Model omitted this direction'),
            model_reachability_claim=missing.get('status'),
            original_replay_confirmed=False))
    missing = [row['direction_id'] for row in rows if not row['case_ids']]
    return dict(required=len(rows), modeled=len(rows)-len(missing), missing_direction_ids=missing,
        status='complete_proposal' if rows and not missing else 'partial_proposal' if rows else 'no_target_predicates',
        directions=rows, all_directions_verified=False,
        scope='Case-to-direction declarations only; actual original replay is required')


def case_counts(log, candidate):
    return {case['id']: len(re.findall(
        r'^' + re.escape('ODA_MODELED_CASE ' + candidate['key'] + ' ' + case['id']) + r':',
        log, re.M)) for case in candidate.get('proposed_relation', {}).get('cases', [])
        if case.get('id')}


def summary_execution_counts(log, candidate):
    """Domain evaluation is not execution; preserve legacy frozen-log support."""
    key = candidate['key']
    def count(marker, positive=False):
        suffix = r':\s*(?:1|\(w\d+ 1\))\s*$' if positive else r':'
        return len(re.findall(r'^' + re.escape(marker + ' ' + key) + suffix, log, re.M))
    guarded = candidate.get('exploration_domain', {}).get('original_fallback') or any(
        marker + ' ' + key + ':' in log for marker in ('ODA_SUMMARY_EXECUTED', 'ODA_SUMMARY_FALLBACK'))
    return dict(entry=count('ODA_C_STUB'),
        domain_evaluations=count('ODA_MODELED_DOMAIN'),
        modeled=count('ODA_SUMMARY_EXECUTED', True) if guarded else count('ODA_MODELED_DOMAIN', True),
        fast=count('ODA_WITNESS_FAST', True),
        fallback=count('ODA_SUMMARY_FALLBACK', True) + count('ODA_WITNESS_FALLBACK', True))


def needs_direction_repair(candidate, feedback):
    if candidate.get('direction_modeling', {}).get('missing_direction_ids'):
        return True
    replay = feedback.get('post_ktest_validation', {}).get('direction_replay', {}).get(candidate['key'])
    return bool(replay and replay['confirmed'] < replay['required'])


def direction_replay_report(candidates, report):
    """Join case execution with original target decisions on the SAME KTest.

    This is co-observation at the composed boundary, not per-call causation or
    equivalence of each nested replacement. Missing instrumentation stays unknown.
    """
    conditions = report.get('branch_instrumentation', {}).get('conditions', [])
    result = {}
    for candidate in candidates:
        obligations = candidate.get('direction_obligations', [])
        if not obligations:
            continue
        cases = candidate.get('proposed_relation', {}).get('cases', [])
        rows = []
        for goal in obligations:
            ids = [case['id'] for case in cases if goal['id'] in case.get('direction_ids', [])]
            evidence, executed = [], []
            for test in report.get('tests', []):
                counts = test.get('summary_case_counts', {}).get(candidate['key'], {})
                if not any(counts.get(case_id, 0) for case_id in ids):
                    continue
                executed.append(test['ktest'])
                if test.get('status') != 'path_checked':
                    continue
                # Match the exact AST offset when available. For old inventories
                # require a unique source-line condition, never guess among two.
                matches = [c for c in conditions if
                    (c['start'] == goal['source_offset'] if goal.get('source_offset') is not None
                     else c['line'] == goal['line']) and
                    c['switch'] == (goal['predicate_kind'] == 'switch')]
                if len(matches) != 1:
                    continue
                if goal['predicate_kind'] == 'switch':
                    # Let the original compiler perform signedness, enum and
                    # case constant conversions; do not guess from printed
                    # selector bit patterns (e.g. signed -1 prints as uint64).
                    selector = matches[0]
                    if goal['outcome'] == 'default':
                        case_label = 'default' if selector.get('cases_complete',True) else None
                    else:
                        labels = [str(i) for i,c in enumerate(selector.get('cases',[])) if
                            re.sub(r'\s+', '', c['expression']) == re.sub(r'\s+', '', goal['outcome'][5:])]
                        case_label = labels[0] if len(labels)==1 else None
                    if case_label is not None:
                        pattern = r'^ODA_TARGET_SWITCH_CASE ' + str(selector['start']) + ' ' + case_label + r':\s*1\s*$'
                        if any(re.match(pattern,line) for line in test.get('original_target_switch_cases', [])):
                            evidence.append(test['ktest'])
                    continue
                pattern = r'^ODA_TARGET_BRANCH ' + str(matches[0]['start']) + r':\s*(-?\d+)\s*$'
                def matches_outcome(value):
                    if goal['outcome'] in ('true', 'false'):
                        return value == (1 if goal['outcome'] == 'true' else 0)
                    return False
                if any((m := re.match(pattern, line)) and matches_outcome(int(m[1]))
                       for line in test.get('original_target_branches', [])):
                    evidence.append(test['ktest'])
            rows.append(dict(direction_id=goal['id'], case_ids=ids, executed_tests=executed,
                confirmed_tests=evidence,
                status='case_executed_and_direction_replayed' if evidence else
                       'case_executed_direction_unconfirmed' if executed else
                       'modeled_not_observed' if ids else 'unmodeled'))
        result[candidate['key']] = dict(directions=rows,
            confirmed=sum(bool(row['confirmed_tests']) for row in rows), required=len(rows),
            all_inputs_verified=False,
            scope='Same KTest composed behavior check plus original target outcome; not independent nested-call proof')
    return result
