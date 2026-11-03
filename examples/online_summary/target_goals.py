"""Extract syntactic branch goals for changed target lines."""

from bisect import bisect_right
from collections import Counter

from oda_commit import call_name, condition_parts, walk


def caller_context(functions, definitions, source_bytes, target_key, candidate_key):
    by_key = {function['key']: function for function in functions}
    pending = [[target_key]]
    paths = []
    truncated = False
    while pending:
        path = pending.pop()
        if path[-1] == candidate_key:
            paths.append(path)
            if len(paths) == 16:
                truncated = bool(pending)
                break
            continue
        edges = [key for key in by_key[path[-1]]['edges']
                 if candidate_key in by_key[key]['subtree']]
        if len(path) >= 12:
            truncated |= bool(edges)
            continue
        for key in sorted(edges, reverse=True):
            if key in path:
                truncated = True
            else:
                pending.append([*path, key])
    sources = {key: by_key[key]['source'] for path in paths for key in path[1:-1]}
    sites = []
    for caller, callee in sorted({(path[index], path[index + 1])
                                 for path in paths for index in range(len(path) - 1)}):
        raw = source_bytes[by_key[caller]['file']]
        parameters = [part.get('name') for part in definitions[callee].get('inner', [])
                      if part.get('kind') == 'ParmVarDecl']
        for part in walk(definitions[caller]):
            if part.get('kind') != 'CallExpr' or call_name(part) != by_key[callee]['name']:
                continue
            def spelling(expression):
                begin = expression.get('range', {}).get('begin', {})
                end = expression.get('range', {}).get('end', {})
                if 'offset' not in begin or 'offset' not in end:
                    return None
                return raw[begin['offset']:end['offset'] + end.get('tokLen', 0)].decode(errors='replace')
            begin = part.get('range', {}).get('begin', {}).get('offset')
            sites.append(dict(caller=caller, callee=callee, expression=spelling(part),
                              line=raw[:begin].count(b'\n') + 1 if begin is not None else None,
                              arguments=[dict(formal=parameter, actual=spelling(argument))
                                         for parameter, argument in zip(parameters, part.get('inner', [])[1:])]))
    return dict(call_chains=paths, intermediate_sources=sources, call_sites=sites,
                truncated=truncated, relation='call_reachability_not_return_equivalence')


def extract_target_goals(node, raw, changed_lines, candidates, call_dependencies=None):
    name_counts = Counter(candidate['name'] for candidate in candidates)
    candidate_by_name = {candidate['name']: candidate for candidate in candidates
                         if name_counts[candidate['name']] == 1}
    if not candidate_by_name:
        return {}
    call_dependencies = {name: set(keys) for name, keys in (call_dependencies or {}).items()}
    for name, candidate in candidate_by_name.items():
        call_dependencies.setdefault(name, set()).add(candidate['key'])
    line_starts = [0] + [index + 1 for index, byte in enumerate(raw) if byte == 10]

    def span(part):
        source_range = part.get('range', {})
        begin = source_range.get('begin', {})
        end = source_range.get('end', {})
        if 'offset' not in begin or 'offset' not in end:
            return None
        return begin['offset'], end['offset'] + end.get('tokLen', 0)

    def line_at(offset):
        return bisect_right(line_starts, offset)

    def text(part):
        bounds = span(part)
        return raw[bounds[0]:bounds[1]].decode(errors='replace').strip() if bounds else ''

    def changed_in(part):
        bounds = span(part)
        return ([line for line in changed_lines
                 if line_at(bounds[0]) <= line <= line_at(max(bounds[0], bounds[1] - 1))]
                if bounds else [])

    return_sources = {}
    write_sources = {}
    for part in walk(node):
        if part.get('kind') != 'CallExpr':
            continue
        candidate = candidate_by_name.get(call_name(part))
        if not candidate:
            continue
        output_indices = ({'parser': (0, 3), 'scalar_output': (1,),
                           'byte_buffer': (0,), 'scalar_array': (0,)}.get(candidate.get('abi'), ()))
        if candidate.get('abi') == 'generic':
            output_indices = [parameter['index'] for parameter in
                              candidate['generic_signature']['parameters']
                              if parameter['kind'] == 'pointer' and not parameter['pointee_const']]
        for index in output_indices:
            arguments = part.get('inner', [])[1:]
            if index >= len(arguments):
                continue
            argument = arguments[index]
            if (candidate.get('abi') in ('parser', 'scalar_output') and
                    not any(reference.get('kind') == 'UnaryOperator' and
                            reference.get('opcode') == '&' for reference in walk(argument))):
                continue
            references = [reference.get('referencedDecl', {}) for reference in walk(argument)
                          if reference.get('kind') == 'DeclRefExpr']
            if any(reference.get('kind') in ('VarDecl', 'ParmVarDecl') for reference in references):
                for reference in references:
                    if reference.get('id') and reference.get('kind') in ('VarDecl', 'ParmVarDecl'):
                        write_sources.setdefault(reference['id'], set()).add(candidate['key'])

    nodes = list(walk(node))
    for _ in range(len(nodes) + 1):
        updated = False
        for part in nodes:
            inner = part.get('inner', [])
            if part.get('kind') == 'VarDecl' and inner:
                identifier, expression = part['id'], inner[-1]
            elif part.get('kind') == 'BinaryOperator' and part.get('opcode') == '=' and len(inner) == 2:
                references = [reference for reference in walk(inner[0])
                              if reference.get('kind') == 'DeclRefExpr']
                if len(references) != 1:
                    continue
                identifier = references[0].get('referencedDecl', {}).get('id')
                expression = inner[1]
            else:
                continue
            if not identifier:
                continue
            sources = set()
            for reference in walk(expression):
                if reference.get('kind') == 'CallExpr':
                    sources.update(call_dependencies.get(call_name(reference), ()))
                if reference.get('kind') == 'DeclRefExpr':
                    sources.update(return_sources.get(reference.get('referencedDecl', {}).get('id'), ()))
            previous = return_sources.get(identifier, set())
            if sources - previous:
                return_sources[identifier] = previous | sources
                updated = True
        if not updated:
            break

    goals = {candidate['key']: [] for candidate in candidates}

    def observed_value(expression):
        while expression.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
            expression = expression.get('inner', [{}])[0]
        if expression.get('kind') == 'CallExpr':
            name = call_name(expression)
            sources = call_dependencies.get(name, ())
            if len(sources) == 1:
                return (next(iter(sources)), 'return' if name in candidate_by_name else
                        'caller_return', text(expression))
            return None
        if expression.get('kind') == 'DeclRefExpr':
            identifier = expression.get('referencedDecl', {}).get('id')
            sources = return_sources.get(identifier, ())
            if len(sources) == 1:
                return next(iter(sources)), 'return', text(expression)
            sources = write_sources.get(identifier, ())
            if len(sources) == 1:
                return next(iter(sources)), 'parameter_write', text(expression)
        return None

    def literal_value(expression):
        while expression.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
            expression = expression.get('inner', [{}])[0]
        if expression.get('kind') == 'IntegerLiteral':
            return text(expression)
        if (expression.get('kind') == 'UnaryOperator' and expression.get('opcode') == '-' and
                expression.get('inner', [{}])[0].get('kind') == 'IntegerLiteral'):
            return text(expression)
        return None

    def bindings(condition, outcome):
        if condition.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
            return bindings(condition.get('inner', [{}])[0], outcome)
        children = condition.get('inner', [])
        if condition.get('kind') == 'UnaryOperator' and condition.get('opcode') == '!' and children:
            return bindings(children[0], not outcome)
        if condition.get('kind') != 'BinaryOperator' or len(children) != 2:
            return []
        operator = condition.get('opcode')
        if (operator == '&&' and outcome) or (operator == '||' and not outcome):
            return bindings(children[0], outcome) + bindings(children[1], outcome)
        if operator not in ('==', '!=', '<', '<=', '>', '>='):
            return []
        for value_side, constant_side, swapped in ((children[0], children[1], False),
                                                   (children[1], children[0], True)):
            observed = observed_value(value_side)
            literal = literal_value(constant_side)
            if observed and literal is not None:
                required_operator = ({'<': '>', '<=': '>=', '>': '<', '>=': '<='}.get(operator, operator)
                                     if swapped else operator)
                if not outcome:
                    required_operator = {'==': '!=', '!=': '==', '<': '>=', '<=': '>',
                                         '>': '<=', '>=': '<'}[required_operator]
                return [dict(candidate=observed[0], kind=observed[1], expression=observed[2],
                             operator=operator, value=literal, comparison_swapped=swapped,
                             comparison_outcome=outcome, required_operator=required_operator,
                             expression_scope='target_function_not_candidate_return')]
        return []

    def make_guard(condition, outcome, reason='branch'):
        influences = set()
        for reference in walk(condition):
            if reference.get('kind') == 'CallExpr':
                influences.update(call_dependencies.get(call_name(reference), ()))
            if reference.get('kind') == 'DeclRefExpr':
                identifier = reference.get('referencedDecl', {}).get('id')
                influences.update(return_sources.get(identifier, ()))
                influences.update(write_sources.get(identifier, ()))
        return dict(condition=text(condition), line=line_at(span(condition)[0]) if span(condition) else None,
                    influences=sorted(influences), bindings=bindings(condition, outcome == 'true'),
                    required_outcome=outcome, reason=reason)

    def always_returns(part):
        if part.get('kind') == 'ReturnStmt':
            return True
        children = part.get('inner', [])
        if part.get('kind') == 'CompoundStmt':
            return any(always_returns(child) for child in children)
        if part.get('kind') == 'IfStmt' and part.get('hasElse'):
            return len(children) >= 3 and all(always_returns(child) for child in children[-2:])
        return False

    has_unstructured_jumps = any(part.get('kind') in ('GotoStmt', 'IndirectGotoStmt', 'LabelStmt',
                                                     'BreakStmt', 'ContinueStmt')
                                 for part in nodes)

    def visit(part, guards):
        if part.get('kind') == 'CompoundStmt':
            following_guards = list(guards)
            for child in part.get('inner', []):
                visit(child, following_guards)
                if has_unstructured_jumps:
                    continue
                if always_returns(child):
                    break
                if child.get('kind') == 'IfStmt':
                    conditions = condition_parts(child)
                    branches = child.get('inner', [])[len(conditions):]
                    if conditions and branches:
                        if always_returns(branches[0]):
                            following_guards.append(make_guard(conditions[-1], 'false', 'avoid_early_return'))
                        elif len(branches) == 2 and always_returns(branches[1]):
                            following_guards.append(make_guard(conditions[-1], 'true', 'avoid_early_return'))
            return
        if part.get('kind') == 'IfStmt':
            children = part.get('inner', [])
            conditions = condition_parts(part)
            condition = conditions[-1] if conditions else None
            if condition and len(children) >= 2:
                guard = make_guard(condition, 'true')
                changed_condition = changed_in(condition)
                if changed_condition:
                    for key in guard['influences']:
                        goal = dict(condition=guard['condition'], line=guard['line'],
                                    required_outcome='either', changed_lines=changed_condition,
                                    evidence='syntactic_influence_not_path_constraint')
                        if goal not in goals[key]:
                            goals[key].append(goal)
                branches = children[len(conditions):]
                for outcome, branch in zip(('true', 'false'), branches):
                    visit(branch, [*guards, make_guard(condition, outcome)])
                return
        affected = changed_in(part)
        if affected and part.get('kind') not in ('CompoundStmt', 'FunctionDecl'):
            for guard in guards:
                if not guard['influences']:
                    continue
                for key in guard['influences']:
                    goal = dict(condition=guard['condition'], line=guard['line'],
                                required_outcome=guard['required_outcome'],
                                changed_lines=affected, evidence='syntactic_influence_not_path_constraint')
                    goal['output_requirements'] = [binding for binding in guard['bindings']
                                                   if binding['candidate'] == key]
                    goal['path_conditions'] = [{field: item[field] for field in
                                                ('condition', 'line', 'required_outcome', 'reason')}
                                               for item in guards]
                    goal['path_combination'] = 'all_of'
                    if goal not in goals[key]:
                        goals[key].append(goal)
            return
        for child in part.get('inner', []):
            visit(child, guards)

    visit(node, [])
    return goals
