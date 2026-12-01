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
        def expressions(node, parents=()):
            yield node, parents
            for child in node.get('inner', []):
                yield from expressions(child, (*parents, node))
        for part, parents in expressions(definitions[caller]):
            if part.get('kind') != 'CallExpr' or call_name(part) != by_key[callee]['name']:
                continue
            def spelling(expression):
                begin = expression.get('range', {}).get('begin', {})
                end = expression.get('range', {}).get('end', {})
                if 'offset' not in begin or 'offset' not in end:
                    return None
                return raw[begin['offset']:end['offset'] + end.get('tokLen', 0)].decode(errors='replace')
            begin = part.get('range', {}).get('begin', {}).get('offset')
            end = part.get('range', {}).get('end', {})
            assigned_to=[]
            for parent in reversed(parents):
                if parent.get('kind')=='VarDecl':
                    assigned_to.append(parent.get('name'));break
                if parent.get('kind')=='BinaryOperator' and parent.get('opcode')=='=':
                    assigned_to.append(spelling(parent['inner'][0]));break
                if parent.get('kind') in ('CompoundStmt','IfStmt','ReturnStmt'):
                    break
            sites.append(dict(caller=caller, callee=callee, expression=spelling(part),
                              file=by_key[caller]['file'], start=begin,
                              stop=end.get('offset', 0)+end.get('tokLen', 0) if 'offset' in end else None,
                              result_type=part.get('type', {}).get('qualType'),
                              assigned_to=[name for name in assigned_to if name],
                              line=raw[:begin].count(b'\n') + 1 if begin is not None else None,
                              arguments=[dict(formal=parameter, actual=spelling(argument))
                                         for parameter, argument in zip(parameters, part.get('inner', [])[1:])]))
    return dict(call_chains=paths, intermediate_sources=sources, call_sites=sites,
                truncated=truncated, relation='call_reachability_not_return_equivalence')


def candidate_predicates(node, raw):
    """Expose source-backed branch predicates and the formal inputs they read."""
    def switch_cases(part):
        for child in part.get('inner', []):
            if child.get('kind') == 'SwitchStmt':
                continue
            if child.get('kind') == 'CaseStmt':
                yield child.get('inner', [{}])[0]
            yield from switch_cases(child)

    formals = {part['id']: part['name'] for part in node.get('inner', [])
               if part.get('kind') == 'ParmVarDecl' and part.get('id') and part.get('name')}
    predicates = []
    for part in walk(node):
        if part.get('kind') == 'IfStmt':
            conditions = condition_parts(part)
            condition = conditions[-1] if conditions else None
        elif part.get('kind') == 'ConditionalOperator':
            condition = part.get('inner', [None])[0]
        elif part.get('kind') == 'SwitchStmt':
            conditions = condition_parts(part)
            condition = conditions[-1] if conditions else None
        else:
            continue
        if not condition:
            continue
        begin = condition.get('range', {}).get('begin', {})
        end = condition.get('range', {}).get('end', {})
        if 'offset' not in begin or 'offset' not in end:
            continue
        start, stop = begin['offset'], end['offset'] + end.get('tokLen', 0)
        if start < 0 or stop > len(raw) or start >= stop:
            continue
        expression = raw[start:stop].decode(errors='replace').strip()
        if not expression:
            continue
        entry = dict(condition=expression, line=raw[:start].count(b'\n') + 1,
                      formal_inputs=sorted({formals[reference.get('referencedDecl', {}).get('id')]
                                           for reference in walk(condition)
                                           if reference.get('kind') == 'DeclRefExpr' and
                                           reference.get('referencedDecl', {}).get('id') in formals}))
        if part.get('kind') == 'SwitchStmt':
            entry['case_values'] = [raw[begin['offset']:end['offset'] + end.get('tokLen', 0)]
                                    .decode(errors='replace').strip()
                                    for label in switch_cases(part)
                                    for begin, end in [(label.get('range', {}).get('begin', {}),
                                                        label.get('range', {}).get('end', {}))]
                                    if 'offset' in begin and 'offset' in end]
        if entry not in predicates:
            predicates.append(entry)
    return predicates


def backward_predicate_context(candidate):
    """Relate target output goals to source call bindings and candidate inputs."""
    caller = candidate.get('caller_context', {})
    signature = candidate.get('generic_signature', {})
    parameters = signature.get('parameters') or [dict(name=name, index=index)
                                                  for index, name in enumerate(candidate.get('parameters', []))]
    formals = [dict(name=part['name'], index=part['index']) for part in parameters
               if not part.get('state_symbol') and not part.get('variadic_pack')]
    routes = []
    for chain in caller.get('call_chains', []):
        steps = []
        for origin, destination in zip(chain, chain[1:]):
            steps.append(dict(caller=origin, callee=destination,
                              call_sites=[dict(expression=site['expression'], line=site['line'],
                                               arguments=site['arguments'])
                                          for site in caller.get('call_sites', [])
                                          if site['caller'] == origin and site['callee'] == destination]))
        routes.append(dict(chain=chain, steps=steps))
    goals = []
    for goal in candidate.get('target_goals', []):
        outcome_cases = goal.get('predicate_outcome_cases', [])
        has_binding = (bool(goal.get('output_requirements')) or any(
            alternative['output_requirements'] for outcome in outcome_cases
            for alternative in outcome['alternatives']))
        goals.append(dict(target_condition=goal['condition'],
                           target_line=goal.get('line'),
                           required_outcome=goal['required_outcome'],
                           path_conditions=goal.get('path_conditions', []),
                           predicate_outcome_cases=goal.get('predicate_outcome_cases', []),
                           path_predicate_cases=goal.get('path_predicate_cases', []),
                          path_combination=goal.get('path_combination'),
                          output_requirements=goal.get('output_requirements', []),
                          changed_lines=goal.get('changed_lines', []),
                          input_formals=formals, call_routes=routes,
                           inverse_status=('source_guided_not_proven' if has_binding
                                           else 'no_simple_output_inverse')))
    return dict(goals=goals, solved_output_relations=candidate.get('solved_output_relations'),
                input_relation_spec=candidate.get('input_relation_spec'),
                input_relation_verification=candidate.get('input_relation_verification'),
                candidate_branch_predicates=candidate.get('candidate_predicates', []),
                intermediate_branch_predicates=candidate.get('intermediate_predicates', {}),
                route_enumeration_truncated=caller.get('truncated', False),
                extraction_status=('changed_region_goals_extracted' if goals else
                                   'no_supported_changed_region_output_goal'),
                evidence='clang_ast_source_predicates_and_call_bindings_not_solver_proof')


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
        begin = begin.get('expansionLoc', begin)
        end = end.get('expansionLoc', end)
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
    addressed_expressions = {}
    pointee_expressions = {}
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
        elif candidate.get('abi') == 'direct_link':
            output_indices = [index for index, parameter in enumerate(candidate.get('parameter_declarations', []))
                              if '*' in parameter['c_type'] and
                              (not parameter['c_type'].lstrip().startswith('const ') or
                               parameter['c_type'].count('*') > 1)]
        for index in output_indices:
            arguments = part.get('inner', [])[1:]
            if index >= len(arguments):
                continue
            argument = arguments[index]
            if (candidate.get('abi') in ('parser', 'scalar_output') and
                    not any(reference.get('kind') == 'UnaryOperator' and
                            reference.get('opcode') == '&' for reference in walk(argument))):
                continue
            while argument.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                argument = argument.get('inner', [{}])[0]
            addressed = argument.get('kind') == 'UnaryOperator' and argument.get('opcode') == '&'
            location = argument.get('inner', [{}])[0] if addressed else argument
            while location.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
                location = location.get('inner', [{}])[0]
            location_text = text(location)
            if location_text:
                table = addressed_expressions if addressed else pointee_expressions
                table.setdefault(location_text, set()).add(candidate['key'])
            if addressed and location.get('kind') == 'DeclRefExpr':
                reference = location.get('referencedDecl', {})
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
        if (expression.get('kind') == 'BinaryOperator' and
                expression.get('opcode') == '='):
            return observed_value(expression.get('inner', [{}, {}])[1])
        if expression.get('kind') == 'CallExpr':
            name = call_name(expression)
            if name in candidate_by_name:
                return candidate_by_name[name]['key'], 'return', text(expression)
            sources = call_dependencies.get(name, ())
            if len(sources) == 1:
                return next(iter(sources)), 'caller_return', text(expression)
            return None
        if expression.get('kind') in ('DeclRefExpr', 'MemberExpr', 'ArraySubscriptExpr',
                                       'UnaryOperator'):
            spelling = text(expression)
            sources = set(addressed_expressions.get(spelling, ()))
            # An address of a structure or array can expose one of its fields/elements.
            for location, writers in addressed_expressions.items():
                if (spelling.startswith(location + '.') or spelling.startswith(location + '->') or
                        spelling.startswith(location + '[')):
                    sources.update(writers)
            for location, writers in pointee_expressions.items():
                if (spelling.startswith(location + '->') or spelling.startswith(location + '[') or
                        spelling == '*' + location or spelling.startswith('(*' + location + ').')):
                    sources.update(writers)
            if len(sources) == 1:
                return next(iter(sources)), 'parameter_write', spelling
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
        while expression.get('kind') in ('ImplicitCastExpr', 'ParenExpr',
                                        'CStyleCastExpr'):
            expression = expression.get('inner', [{}])[0]
        if expression.get('kind') in ('IntegerLiteral', 'CharacterLiteral',
                                      'FloatingLiteral', 'CXXBoolLiteralExpr'):
            return str(expression.get('value', text(expression)))
        if expression.get('kind') == 'GNUNullExpr':
            return '0'
        if (expression.get('kind') == 'UnaryOperator' and expression.get('opcode') == '-' and
                expression.get('inner', [{}])[0].get('kind') == 'IntegerLiteral'):
            return text(expression)
        return None

    def candidate_dependent(expression):
        for part in walk(expression):
            if part.get('kind') == 'CallExpr' and call_dependencies.get(call_name(part)):
                return True
            if part.get('kind') == 'DeclRefExpr':
                identifier = part.get('referencedDecl', {}).get('id')
                if identifier in return_sources or identifier in write_sources:
                    return True
            if part.get('kind') in ('MemberExpr', 'ArraySubscriptExpr', 'UnaryOperator') and observed_value(part):
                return True
        return False

    def bindings(condition, outcome):
        if condition.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
            return bindings(condition.get('inner', [{}])[0], outcome)
        children = condition.get('inner', [])
        if condition.get('kind') == 'UnaryOperator' and condition.get('opcode') == '!' and children:
            return bindings(children[0], not outcome)
        if condition.get('kind') != 'BinaryOperator' or len(children) != 2:
            observed = observed_value(condition)
            if observed:
                return [dict(candidate=observed[0], kind=observed[1], expression=observed[2],
                             operator='!=', value='0', comparison_swapped=False,
                             comparison_outcome=outcome,
                             required_operator='!=' if outcome else '==',
                             expression_scope='target_function_not_candidate_return')]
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
            if literal is None and not candidate_dependent(constant_side):
                literal = text(constant_side) or None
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

    def outcome_cases(condition, outcome, key):
        """Keep disjunctive paths separate; a missing inverse is not an assumption."""
        expression = condition
        while expression.get('kind') in ('ImplicitCastExpr', 'ParenExpr'):
            expression = expression.get('inner', [{}])[0]
        children = expression.get('inner', [])
        if expression.get('kind') == 'UnaryOperator' and expression.get('opcode') == '!' and children:
            return outcome_cases(children[0], not outcome, key)
        operator = expression.get('opcode') if expression.get('kind') == 'BinaryOperator' else None
        if operator in ('&&', '||') and len(children) == 2:
            if operator == '&&':
                alternatives = ((True, True),) if outcome else ((False, None), (True, False))
            else:
                alternatives = ((True, None), (False, True)) if outcome else ((False, False),)
            cases = []
            for left_outcome, right_outcome in alternatives:
                left = outcome_cases(children[0], left_outcome, key)
                right = (outcome_cases(children[1], right_outcome, key)
                         if right_outcome is not None else [dict(output_requirements=[],
                                                                 other_conditions=[], unresolved=[])])
                for a in left:
                    for b in right:
                        cases.append({field: a[field] + b[field] for field in
                                      ('output_requirements', 'other_conditions', 'unresolved')})
            return cases
        found = [item for item in bindings(expression, outcome) if item['candidate'] == key]
        if found:
            return [dict(output_requirements=found, other_conditions=[], unresolved=[])]
        leaf = dict(condition=text(expression), required_outcome='true' if outcome else 'false')
        if key in make_guard(expression, 'true')['influences']:
            return [dict(output_requirements=[], other_conditions=[], unresolved=[leaf])]
        return [dict(output_requirements=[], other_conditions=[leaf], unresolved=[])]

    def make_guard(condition, outcome, reason='branch'):
        influences = set()
        for reference in walk(condition):
            if reference.get('kind') == 'CallExpr':
                influences.update(call_dependencies.get(call_name(reference), ()))
            if reference.get('kind') == 'DeclRefExpr':
                identifier = reference.get('referencedDecl', {}).get('id')
                influences.update(return_sources.get(identifier, ()))
                influences.update(write_sources.get(identifier, ()))
            if reference.get('kind') in ('MemberExpr', 'ArraySubscriptExpr', 'UnaryOperator'):
                observed = observed_value(reference)
                if observed:
                    influences.add(observed[0])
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
    labels = {part.get('declId'): line_at(span(part)[0])
              for part in nodes if part.get('kind') == 'LabelStmt' and
              part.get('declId') and span(part)}

    def simple_forward_goto(part):
        if part.get('kind') == 'CompoundStmt' and len(part.get('inner', [])) == 1:
            part = part['inner'][0]
        if part.get('kind') != 'GotoStmt':
            return None
        destination = labels.get(part.get('targetLabelDeclId'))
        origin = line_at(span(part)[0]) if span(part) else None
        if (destination is None or origin is None or destination <= origin or
                any(origin < line < destination for line in labels.values())):
            return None
        return destination

    def applicable_guards(guards, line):
        return [guard for guard in guards if guard.get('_until_line', float('inf')) > line]

    def goal_requirements(guards, key):
        return [binding for guard in guards for binding in guard['bindings']
                if binding['candidate'] == key]

    def path_conditions(guards):
        return [{field: guard[field] for field in
                  ('condition', 'line', 'required_outcome', 'reason', 'bindings', 'influences')}
                for guard in guards]

    def switch_guard(selector, labels, all_cases):
        names = [text(label['inner'][0]) for label in labels
                 if label.get('kind') == 'CaseStmt']
        has_default = any(label.get('kind') == 'DefaultStmt' for label in labels)
        if has_default and names:
            return None  # A shared default/case body is not just the unmatched case.
        if has_default:
            names = [text(case['inner'][0]) for case in all_cases]
            condition = ' && '.join(f'{text(selector)} != {name}' for name in names)
        else:
            condition = ' || '.join(f'{text(selector)} == {name}' for name in names)
        if not condition or any(not name for name in names):
            return None
        observed = observed_value(selector)
        requirements = []
        if observed and (has_default or len(names) == 1):
            requirements = [dict(candidate=observed[0], kind=observed[1],
                                 expression=observed[2], operator='!=' if has_default else '==',
                                 value=name, comparison_swapped=False, comparison_outcome=True,
                                 required_operator='!=' if has_default else '==',
                                 expression_scope='target_function_not_candidate_return')
                            for name in names]
        bounds = span(labels[0])
        if not bounds:
            return None
        return dict(condition=condition, line=line_at(bounds[0]),
                    influences=make_guard(selector, 'true')['influences'],
                    switch_selector=text(selector), switch_line=line_at(span(selector)[0]),
                    bindings=requirements, required_outcome='true', reason='switch_case')

    def visit(part, guards):
        if part.get('kind') == 'CompoundStmt':
            following_guards = list(guards)
            for child in part.get('inner', []):
                visit(child, following_guards)
                if has_unstructured_jumps:
                    if child.get('kind') == 'IfStmt':
                        conditions = condition_parts(child)
                        branches = child.get('inner', [])[len(conditions):]
                        if conditions and branches:
                            for index, branch in enumerate(branches[:2]):
                                destination = simple_forward_goto(branch)
                                if destination is not None:
                                    guard = make_guard(conditions[-1],
                                                       'false' if index == 0 else 'true',
                                                       'avoid_forward_goto')
                                    guard['_until_line'] = destination
                                    following_guards.append(guard)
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
        if part.get('kind') == 'SwitchStmt':
            children = part.get('inner', [])
            conditions = condition_parts(part)
            if not conditions or not children:
                return
            selector, body = conditions[-1], children[-1]
            changed_selector = changed_in(selector)
            if changed_selector:
                for key in make_guard(selector, 'true')['influences']:
                    goal = dict(condition=text(selector), line=line_at(span(selector)[0]),
                                required_outcome='either', changed_lines=changed_selector,
                                evidence='syntactic_influence_not_path_constraint',
                                output_requirements=goal_requirements(guards, key),
                                path_conditions=path_conditions(guards), path_combination='all_of')
                    if goal not in goals[key]:
                        goals[key].append(goal)
            if body.get('kind') != 'CompoundStmt':
                visit(body, guards)
                return
            all_cases = []
            for item in body.get('inner', []):
                while item.get('kind') in ('CaseStmt', 'DefaultStmt'):
                    if item['kind'] == 'CaseStmt':
                        all_cases.append(item)
                    item = item.get('inner', [])[-1]
            active, isolated = list(guards), True
            for child in body.get('inner', []):
                if child.get('kind') in ('CaseStmt', 'DefaultStmt'):
                    labels, statement = [], child
                    while statement.get('kind') in ('CaseStmt', 'DefaultStmt'):
                        labels.append(statement)
                        statement = statement.get('inner', [])[-1]
                    branch = switch_guard(selector, labels, all_cases) if isolated else None
                    active = [*guards, branch] if branch else list(guards)
                    for label in labels:
                        if label.get('kind') != 'CaseStmt' or not changed_in(label['inner'][0]):
                            continue
                        for key in branch['influences'] if branch else []:
                            goal = dict(condition=branch['condition'], line=branch['line'],
                                        required_outcome='either', changed_lines=changed_in(label['inner'][0]),
                                        switch_selector=text(selector), switch_line=line_at(span(selector)[0]),
                                        evidence='syntactic_influence_not_path_constraint',
                                        output_requirements=goal_requirements(active, key),
                                        path_conditions=path_conditions(active), path_combination='all_of')
                            if goal not in goals[key]:
                                goals[key].append(goal)
                    visit(statement, active)
                    isolated = statement.get('kind') in ('BreakStmt', 'ReturnStmt', 'GotoStmt')
                else:
                    visit(child, active)
                    if child.get('kind') in ('BreakStmt', 'ReturnStmt', 'GotoStmt'):
                        isolated = True
            return
        if part.get('kind') in ('CaseStmt', 'DefaultStmt'):
            visit(part.get('inner', [])[-1], guards)
            return
        if part.get('kind') == 'IfStmt':
            children = part.get('inner', [])
            conditions = condition_parts(part)
            condition = conditions[-1] if conditions else None
            if condition and len(children) >= 2:
                guard = make_guard(condition, 'true')
                changed_condition = changed_in(condition)
                if changed_condition:
                    prior = applicable_guards(guards, guard['line'])
                    relevant = set(guard['influences'])
                    relevant.update(key for item in prior for key in item['influences'])
                    for key in sorted(relevant):
                        goal = dict(condition=guard['condition'], line=guard['line'],
                                    required_outcome='either', changed_lines=changed_condition,
                                    evidence='syntactic_influence_not_path_constraint')
                        goal['output_requirements'] = goal_requirements(prior, key)
                        goal['path_conditions'] = path_conditions(prior)
                        goal['path_combination'] = 'all_of'
                        if goal not in goals[key]:
                            goals[key].append(goal)
                branches = children[len(conditions):]
                for outcome, branch in zip(('true', 'false'), branches):
                    visit(branch, [*guards, make_guard(condition, outcome)])
                return
        affected = changed_in(part)
        if affected and part.get('kind') not in ('CompoundStmt', 'FunctionDecl',
                                                'ForStmt', 'WhileStmt', 'DoStmt',
                                                'LabelStmt', 'AttributedStmt'):
            current_line = line_at(span(part)[0]) if span(part) else None
            current_guards = applicable_guards(guards, current_line) if current_line else guards
            for guard in current_guards:
                if not guard['influences']:
                    continue
                for key in guard['influences']:
                    goal = dict(condition=guard['condition'], line=guard['line'],
                                required_outcome=guard['required_outcome'],
                                changed_lines=affected, evidence='syntactic_influence_not_path_constraint')
                    if guard.get('reason') == 'switch_case':
                        goal.update(switch_selector=guard['switch_selector'], switch_line=guard['switch_line'])
                    goal['output_requirements'] = [binding for binding in guard['bindings']
                                                   if binding['candidate'] == key]
                    goal['path_conditions'] = path_conditions(current_guards)
                    goal['path_combination'] = 'all_of'
                    if goal not in goals[key]:
                        goals[key].append(goal)
            return
        for child in part.get('inner', []):
            visit(child, guards)

    visit(node, [])
    condition_nodes = {}
    switch_nodes = {}
    for part in nodes:
        if part.get('kind') == 'SwitchStmt':
            parts = condition_parts(part)
            if parts and span(parts[-1]):
                selector = parts[-1]
                labels = []
                def collect_labels(parent):
                    for child in parent.get('inner', []):
                        if child.get('kind') == 'SwitchStmt':
                            continue
                        if child.get('kind') == 'CaseStmt':
                            labels.append(child)
                        collect_labels(child)
                collect_labels(part)
                switch_nodes[(line_at(span(selector)[0]), text(selector))] = (selector, labels)
        if part.get('kind') != 'IfStmt':
            continue
        conditions = condition_parts(part)
        if conditions:
            condition = conditions[-1]
            bounds = span(condition)
            if bounds:
                condition_nodes[(line_at(bounds[0]), text(condition))] = condition
    for key, entries in goals.items():
        for goal in entries:
            condition = condition_nodes.get((goal['line'], goal['condition']))
            if condition is not None:
                goal['condition_offset'] = span(condition)[0]
                # Coverage selection stays unchanged. Modeling must preserve the
                # opposite direction too, with the prefix to this decision only.
                goal['modeling_outcome_cases'] = [dict(required_outcome=outcome,
                    alternatives=outcome_cases(condition, outcome == 'true', key))
                    for outcome in ('true', 'false')]
            switch = switch_nodes.get((goal.get('switch_line', goal['line']),
                                       goal.get('switch_selector', goal['condition'])))
            if switch:
                selector, labels = switch
                goal.update(predicate_kind='switch', switch_selector=text(selector),
                            switch_line=line_at(span(selector)[0]),
                            condition_offset=span(selector)[0])
                directions = []
                observed = observed_value(selector)
                for label in labels:
                    expression = label['inner'][0]
                    value = text(expression)
                    guard = switch_guard(selector, [label], labels)
                    requirements = [r for r in (guard or {}).get('bindings', []) if r['candidate'] == key]
                    directions.append(dict(required_outcome='case:' + value,
                        alternatives=[dict(output_requirements=requirements,
                            other_conditions=[], unresolved=[] if requirements else [dict(
                                condition=f'{text(selector)} == {value}', required_outcome='true')])]))
                requirements = [dict(candidate=key, kind=observed[1], expression=observed[2],
                    required_operator='!=', value=text(label['inner'][0])) for label in labels
                    if observed and observed[0] == key]
                directions.append(dict(required_outcome='default',
                    alternatives=[dict(output_requirements=requirements, other_conditions=[],
                        unresolved=[] if requirements else [dict(condition='switch unmatched value',
                                                                 required_outcome='true')])]))
                goal['modeling_outcome_cases'] = directions
            outcomes = ('true', 'false') if goal['required_outcome'] == 'either' else (goal['required_outcome'],)
            goal['predicate_outcome_cases'] = [
                dict(required_outcome=outcome, alternatives=outcome_cases(condition, outcome == 'true', key))
                for outcome in outcomes] if condition is not None else []
            goal['path_predicate_cases'] = []
            for guard in goal.get('path_conditions', []):
                guard_node = condition_nodes.get((guard['line'], guard['condition']))
                if guard_node is not None and guard['required_outcome'] in ('true', 'false'):
                    goal['path_predicate_cases'].append(dict(
                        condition=guard['condition'], line=guard['line'],
                        required_outcome=guard['required_outcome'],
                        alternatives=outcome_cases(guard_node, guard['required_outcome'] == 'true', key)))
                elif key in guard.get('influences', []):
                    requirements = [item for item in guard.get('bindings', [])
                                    if item['candidate'] == key]
                    goal['path_predicate_cases'].append(dict(
                        condition=guard['condition'], line=guard['line'],
                        required_outcome=guard['required_outcome'],
                        alternatives=[dict(output_requirements=requirements,
                                           other_conditions=[],
                                           unresolved=[] if requirements else [dict(
                                               condition=guard['condition'],
                                               required_outcome=guard['required_outcome'])])]))
    return goals
