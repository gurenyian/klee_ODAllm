"""Observational guard tracing and state-lineage-aware offline repair evidence."""
import copy
import json
import re

from oda_commit import walk
from examples.online_summary.c_path_capture import return_source_range


def instrument_source(raw, selected, parse_tree):
    """Log evaluated guard reads and returns without extra memory dereferences."""
    tree = parse_tree(raw)
    definitions = {n.get('name'): n for n in tree.get('inner', []) if n.get('kind') == 'FunctionDecl'
                   and any(c.get('kind') == 'CompoundStmt' for c in n.get('inner', []))}
    edits = []
    for candidate in selected:
        node = definitions[candidate['name']]
        compound = next(n for n in node['inner'] if n.get('kind') == 'CompoundStmt')
        key = candidate['key']
        marker = lambda phase: 'klee_print_expr(' + json.dumps('ODA_TRACE '+phase+' '+key) + ', 1);'
        a = compound['range']['begin']['offset'] + 1
        edits.append((a, a, marker('enter').encode()))
        result_type = node['type']['qualType'].split('(', 1)[0].strip()
        for ret in walk(compound):
            if ret.get('kind') != 'ReturnStmt': continue
            span = return_source_range(raw, ret)
            if span is None:
                candidate.setdefault('guard_trace_gaps', []).append('macro return has no instrumentable source range')
                continue
            a, b = span
            expr = raw[a:b].decode()[len('return'):].strip().rstrip(';')
            if expr and result_type != 'void':
                replacement = '{ __auto_type oda_trace_result = ('+expr+'); '+marker('exit')+' return oda_trace_result; }'
            else:
                replacement = '{ '+(expr+';' if expr else '')+marker('exit')+' return; }'
            edits.append((a, b, replacement.encode()))
        if result_type == 'void':
            end = compound['range']['end']['offset']
            edits.append((end, end, marker('exit').encode()))
        # Read only the operands actually evaluated by C short circuiting.
        # The temporary replaces the original read, rather than reading twice.
        for declaration in walk(compound):
            if declaration.get('kind') != 'VarDecl' or not declaration.get('name', '').startswith('oda_guard_value_'):
                continue
            def operands(n):
                if n.get('kind') in ('MemberExpr', 'ArraySubscriptExpr', 'DeclRefExpr'):
                    if n.get('kind') == 'DeclRefExpr' and n.get('referencedDecl', {}).get('kind') not in ('ParmVarDecl', 'VarDecl'):
                        return
                    ctype = n.get('type', {}).get('qualType', '')
                    if '*' not in ctype and any(x in ctype for x in ('struct ', 'union ', '[')):
                        return
                    begin, end = n.get('range', {}).get('begin', {}), n.get('range', {}).get('end', {})
                    if 'offset' not in begin or 'offset' not in end:
                        return
                    a, b = begin['offset'], end['offset'] + end.get('tokLen', 0)
                    expr = raw[a:b].decode()
                    replacement = ('({ __auto_type oda_trace_operand = ('+expr+'); klee_print_expr('+
                        json.dumps('ODA_TRACE read '+key+' '+expr)+', oda_trace_operand); oda_trace_operand; })')
                    edits.append((a, b, replacement.encode()))
                    return
                for c in n.get('inner', []): operands(c)
            for expression in declaration.get('inner', []): operands(expression)
    for a, b, replacement in sorted(edits, reverse=True):
        raw = raw[:a] + replacement.replace(b'\n', b' ') + b'\n'*raw[a:b].count(b'\n') + raw[b:]
    return raw


def diagnose(log, candidates=()):
    states, calls, blocks, forks, stacks, misses = {}, [], [], [], [], []
    by_key = {c['key']: c for c in candidates}
    fallback_keys = {c['key'] for c in candidates if c.get('exploration_domain', {}).get('original_fallback')}
    fallback_keys.update(re.findall(r'^ODA_SUMMARY_(?:EXECUTED|FALLBACK) (\S+):', log, re.M))
    event = re.compile(r'^ODA_TRACE_STATE (\d+) (enter|exit|guard|read|fallback|scenario|target_enter|target_exit) (.*):(.*)$')
    def state(identifier):
        return states.setdefault(identifier, dict(scenario=None, counts={}, active=[]))
    for line in log.splitlines():
        fork = re.match(r'^ODA_TRACE_FORK (\d+) (\d+)$', line)
        if fork:
            parent, child = map(int, fork.groups())
            states[child] = copy.deepcopy(state(parent))
            calls.extend(states[child]['active'])
            forks.append(dict(parent=parent, child=child))
            continue
        match = event.match(line)
        if not match: continue
        identifier, phase, payload, value = match.groups(); identifier = int(identifier)
        current = state(identifier)
        if phase == 'scenario':
            current['scenario'] = dict(name=payload, expression=value)
        elif phase == 'enter':
            count = current['counts'].get(payload, 0) + 1
            current['counts'][payload] = count
            row = dict(key=payload, invocation=count, entry_state_id=identifier,
                       scenario=copy.deepcopy(current['scenario']), reads={}, guard=None, exited=False)
            current['active'].append(row);calls.append(row)
        elif phase in ('read', 'guard', 'exit', 'fallback'):
            key, _, expression = payload.partition(' ') if phase == 'read' else (payload, '', '')
            row = next((r for r in reversed(current['active']) if r['key'] == key), None)
            if row is None: continue
            if phase == 'read': row['reads'][expression] = value
            if phase == 'guard':
                row['guard'] = value
                # Only a concretely false evaluated guard establishes this blocker.
                if re.fullmatch(r'\s*(?:0|false|\(w\d+ 0\))\s*', value):
                    block = dict(row, state_id=identifier, reason='modeled_domain_excludes_actual_call',
                                 classification='guard_false_before_assume',
                                 guards=by_key.get(key, {}).get('exploration_domain', {}).get('guards', []))
                    if key in fallback_keys:
                        block.update(reason='outside_summary_domain', classification='domain_miss_original_fallback',
                                     fallback_executed=False)
                        misses.append(copy.deepcopy(block))
                    else:
                        blocks.append(copy.deepcopy(block))
            if phase == 'fallback':
                match = next((m for m in reversed(misses) if m['key'] == key and
                              m['state_id'] == identifier and m['invocation'] == row['invocation']), None)
                if match is None:
                    match = dict(row, state_id=identifier, reason='outside_summary_domain',
                                 classification='domain_miss_original_fallback')
                    misses.append(match)
                match['fallback_executed'] = True
            if phase == 'exit':
                row['exited'] = True
                current['active'].remove(row)
        elif phase in ('target_enter', 'target_exit'):
            stacks.append(dict(state_id=identifier, scenario=copy.deepcopy(current['scenario']), phase=phase,
                               target=payload, expression=value))
    for match in re.finditer(r'ODA_TRACE_BLOCK_STACK (\d+)\n(.*?)ODA_TRACE_BLOCK_STACK_END', log, re.S):
        matching = [b for b in blocks if b['state_id'] == int(match[1]) and 'call_stack' not in b]
        if matching: matching[0]['call_stack'] = match[2]
    return dict(protocol='offline-guard-trace-v2' if fallback_keys else 'offline-guard-trace-v1', supported=bool(states),
                domain_misses=misses,
                blocked_calls=blocks, repair_keys=sorted({b['key'] for b in blocks}),
                calls=calls, target_events=stacks, fork_lineage=forks,
                limitations=['A symbolic guard is not classified as wholly blocked.',
                             'A missing exit alone is not a guard rejection.',
                             'Entry state IDs may precede a fork; blocking state IDs identify the actual failed guard.',
                             'Events are observations, not behavior-equivalence proofs.'])


def repair_context(candidate, diagnosis):
    rows = [r for r in diagnosis.get('blocked_calls', []) if r['key'] == candidate['key']]
    return dict(kind='guard_domain_failure', blocked_calls=rows,
        instruction='Model the observed required input class from source, preserving existing justified cases, return, ownership and memory effects. Do not simply remove the guard, assume success or invent outputs. Observations are path-specific, not universal entry assumptions.') if rows else None
