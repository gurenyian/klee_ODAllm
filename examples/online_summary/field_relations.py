"""AST-backed possible field-write provenance, not a heap equivalence proof.

Keep formal/actual substitutions and source guards as evidence for direct C
generation. Ambiguous aliases stay explicit; these records are never assumptions.
"""
import re
from collections import defaultdict

from oda_commit import call_name, condition_parts, walk


def unwrap(node):
    while node.get('kind') in ('ImplicitCastExpr', 'CStyleCastExpr', 'ParenExpr', 'ConstantExpr'):
        node = node.get('inner', [{}])[0]
    return node


def offset(node):
    loc = node.get('range', {}).get('begin', {})
    return loc.get('expansionLoc', loc).get('offset')


def spelling(node, raw):
    first = offset(node)
    end = node.get('range', {}).get('end', {})
    end = end.get('expansionLoc', end)
    if first is None or 'offset' not in end:
        return ''
    stop = end['offset'] + end.get('tokLen', 0)
    # Macro expansion ranges often end at the macro name, omitting its args.
    following = stop
    while following < len(raw) and raw[following:following+1] in (b' ', b'\t'):
        following += 1
    if 'expansionLoc' in node.get('range', {}).get('end', {}) and raw[following:following+1] == b'(':
        depth, quote, escaped = 0, None, False
        for index in range(following, len(raw)):
            char = raw[index]
            if quote:
                if escaped: escaped = False
                elif char == 92: escaped = True
                elif char == quote: quote = None
            elif char in (34, 39): quote = char
            elif char == 40: depth += 1
            elif char == 41:
                depth -= 1
                if depth == 0:
                    stop = index + 1
                    break
    return raw[first:stop].decode(errors='replace')


def expanded_expression(node):
    node = unwrap(node)
    kind, children = node.get('kind'), node.get('inner', [])
    if kind in ('IntegerLiteral', 'CharacterLiteral'): return str(node['value']) if 'value' in node else None
    if kind == 'DeclRefExpr': return node.get('referencedDecl', {}).get('name')
    values = [expanded_expression(n) for n in children]
    if any(v is None for v in values): return None
    if kind == 'MemberExpr' and values:
        return '('+values[0]+')'+('->' if node.get('isArrow') else '.')+node['name']
    if kind == 'UnaryOperator' and values:
        return '('+node['opcode']+values[0]+')'
    if kind in ('BinaryOperator', 'CompoundAssignOperator') and len(values) == 2:
        return '('+values[0]+' '+node['opcode']+' '+values[1]+')'
    if kind == 'ArraySubscriptExpr' and len(values) == 2:
        return '('+values[0]+')['+values[1]+']'
    if kind == 'ConditionalOperator' and len(values) == 3:
        return '('+values[0]+' ? '+values[1]+' : '+values[2]+')'
    if kind == 'CallExpr' and values:
        return values[0]+'('+', '.join(values[1:])+')'
    return None


def access(node, aliases):
    node = unwrap(node)
    kind, children = node.get('kind'), node.get('inner', [])
    if kind == 'DeclRefExpr':
        ref = node.get('referencedDecl', {})
        return aliases.get(ref.get('id'), ref.get('name'))
    if kind in ('IntegerLiteral', 'CharacterLiteral'):
        return str(node['value']) if 'value' in node else None
    if kind == 'MemberExpr' and children:
        base = access(children[0], aliases)
        return base + '.' + node['name'] if base else None
    if kind == 'ArraySubscriptExpr' and len(children) == 2:
        base, index = (access(c, aliases) for c in children)
        return base + '[' + index + ']' if base and index else None
    if kind == 'UnaryOperator' and children:
        value = access(children[0], aliases)
        if node.get('opcode') == '&':
            return value
        if node.get('opcode') == '*' and value:
            return value + '[0]'
    return None


def substitute(expression, mapping):
    if not expression:
        return None
    missing = set()
    def replace(match):
        word = match[0]
        if word in mapping:
            if mapping[word] is None:
                missing.add(word)
                return word
            return mapping[word]
        return word
    value = re.sub(r'(?<![.\w])[A-Za-z_]\w*', replace, expression)
    return None if missing else value


def extract_field_relations(functions, definitions, source_bytes, target_key):
    by_key = {f['key']: f for f in functions}
    names = defaultdict(list)
    for key, node in definitions.items():
        names[node['name']].append(key)
    summaries, gaps = {}, []

    def summarize(key, visiting=()):
        if key in summaries:
            return summaries[key]
        if key in visiting:
            gaps.append(dict(function=key, reason='recursive memory effect requires a fixed point'))
            return dict(effects=[], predicates=[])
        node, raw = definitions[key], source_bytes[by_key[key]['file']]
        aliases, alias_conditions, effects, predicates = {}, {}, [], []
        params = {n.get('name') for n in node.get('inner', []) if n.get('kind') == 'ParmVarDecl'}

        def guard(n, outcome):
            return dict(condition=spelling(n, raw), required_outcome=outcome,
                        expanded_condition=expanded_expression(n), scope=key,
                        line=raw[:offset(n)].count(b'\n') + 1 if offset(n) is not None else None)

        def bind(identifier, expression):
            expression = unwrap(expression)
            value = access(expression, aliases)
            conditions = []
            # Bounds-checked getters such as (i < v->length ? v->items[i] : NULL).
            if expression.get('kind') == 'ConditionalOperator':
                children = expression.get('inner', [])
                if len(children) == 3:
                    null = unwrap(children[2])
                    if null.get('kind') == 'IntegerLiteral' and null.get('value') == '0':
                        value = access(children[1], aliases)
                        conditions = [guard(children[0], 'true')]
            aliases[identifier] = value  # kill old provenance on reassignment
            alias_conditions[identifier] = conditions

        def visit(n, guards):
            kind, children = n.get('kind'), n.get('inner', [])
            if kind == 'CompoundStmt':
                prefix = list(guards)
                for child in children:
                    visit(child, prefix)
                    if child.get('kind') == 'IfStmt':
                        parts = condition_parts(child)
                        branches = child.get('inner', [])[len(parts):]
                        if parts and branches:
                            branch = branches[0]
                            if branch.get('kind') == 'CompoundStmt' and len(branch.get('inner', [])) == 1:
                                branch = branch['inner'][0]
                            if branch.get('kind') == 'ReturnStmt':
                                prefix.append(guard(parts[-1], 'false'))
                    if child.get('kind') == 'ReturnStmt':
                        break
                return
            if kind == 'SwitchStmt' and children:
                parts = condition_parts(n)
                if parts:
                    selector = spelling(parts[-1], raw)
                    reads = sorted({p for x in walk(parts[-1]) if x.get('kind') in ('MemberExpr','ArraySubscriptExpr')
                                    for p in [access(x, aliases)] if p})
                    def owned_cases(part):
                        if part.get('kind') == 'SwitchStmt': return
                        if part.get('kind') == 'CaseStmt': yield part
                        for child in part.get('inner',[]): yield from owned_cases(child)
                    outcomes = ['case:'+spelling(x['inner'][0],raw) for x in owned_cases(children[-1])] + ['default']
                    predicates.append(dict(condition=selector, line=raw[:offset(parts[-1])].count(b'\n')+1,
                        offset=offset(parts[-1]), reads=reads, path_conditions=list(guards),
                        prior_effects=list(effects), outcomes=outcomes))
                    active = list(guards)
                    for child in children[-1].get('inner', []):
                        labels = []
                        while child.get('kind') in ('CaseStmt', 'DefaultStmt'):
                            labels.append(spelling(child['inner'][0], raw) if child['kind'] == 'CaseStmt' else 'default')
                            child = child['inner'][-1]
                        if labels:
                            active = [*guards, dict(condition=selector, required_outcome='case:' + '|'.join(labels),
                                                   scope=key, fallthrough='not_proved; inspect source')]
                        visit(child, active)
                return
            if kind in ('IfStmt', 'ConditionalOperator'):
                parts = condition_parts(n) if kind == 'IfStmt' else children[:1]
                if parts:
                    condition = parts[-1]
                    reads = sorted({p for x in walk(condition) if x.get('kind') in ('MemberExpr', 'ArraySubscriptExpr')
                                    for p in [access(x, aliases)] if p})
                    predicates.append(dict(condition=spelling(condition, raw),
                        line=raw[:offset(condition)].count(b'\n') + 1 if offset(condition) is not None else None,
                        offset=offset(condition), reads=reads, path_conditions=list(guards),
                        prior_effects=list(effects)))
                    visit(condition, guards)
                    before = dict(aliases)
                    branches = children[len(parts):]
                    states = []
                    for outcome, child in zip(('true', 'false'), branches):
                        aliases.clear(); aliases.update(before)
                        visit(child, [*guards, guard(condition, outcome)])
                        states.append(dict(aliases))
                    if len(states) == 1:
                        states.append(before)
                    aliases.clear(); aliases.update({k: v for k, v in before.items()})
                    for identifier in set().union(*(s.keys() for s in states)):
                        values = [s.get(identifier) for s in states]
                        aliases[identifier] = values[0] if all(v == values[0] for v in values) else None
                    return
            if kind == 'VarDecl' and children:
                visit(children[-1], guards)
                if '*' in n.get('type', {}).get('qualType', ''):
                    bind(n['id'], children[-1])
                return
            if kind in ('BinaryOperator', 'CompoundAssignOperator') and n.get('opcode') in ('=', '|=', '&=', '^=', '+=', '-=') and len(children) == 2:
                left = unwrap(children[0])
                visit(children[1], guards)
                if left.get('kind') == 'DeclRefExpr' and n['opcode'] == '=':
                    if '*' in left.get('type', {}).get('qualType', ''):
                        bind(left['referencedDecl']['id'], children[1])
                else:
                    path = access(left, aliases)
                    root = re.match(r'\w+', path or '')
                    if path and root and root[0] in params:
                        conditions = [c for x in walk(left) if x.get('kind') == 'DeclRefExpr'
                                      for c in alias_conditions.get(x.get('referencedDecl', {}).get('id'), [])]
                        effects.append(dict(writer=key, chain=[key], object_path=path,
                            formal=root[0], formal_path=path, scope_paths={key:dict(formal=root[0],formal_path=path)}, operation=n['opcode'],
                            value=spelling(children[1], raw), source=spelling(n, raw),
                            line=raw[:offset(n)].count(b'\n') + 1 if offset(n) is not None else None,
                            guards=[*guards, *conditions], bindings=[],
                            certainty='possible_write_under_source_conditions'))
                return
            if kind == 'CallExpr':
                choices = names.get(call_name(n), [])
                local = [k for k in choices if by_key.get(k, {}).get('file') == by_key[key]['file']]
                selected = local if local else [k for k in choices if not by_key.get(k, {}).get('static')]
                if len(selected) == 1 and selected[0] in by_key:
                    callee = selected[0]
                    formals = [p.get('name') for p in definitions[callee].get('inner', []) if p.get('kind') == 'ParmVarDecl']
                    mapping = {p: access(arg, aliases) for p, arg in zip(formals, children[1:])}
                    for effect in summarize(callee, (*visiting, key))['effects']:
                        path = substitute(effect['object_path'], mapping)
                        if path:
                            scope_paths=dict(effect.get('scope_paths',{}))
                            root=re.match(r'\w+',path)
                            if root and root[0] in params:
                                scope_paths[key]=dict(formal=root[0],formal_path=path)
                            effects.append(dict(effect, object_path=path, scope_paths=scope_paths, chain=[key, *effect['chain']],
                                guards=[*guards, *effect['guards']],
                                bindings=[dict(caller=key, callee=callee, arguments=mapping,
                                    line=raw[:offset(n)].count(b'\n') + 1 if offset(n) is not None else None), *effect['bindings']]))
                        else:
                            gaps.append(dict(function=key, callee=callee, reason='unresolved actual argument for memory effect',
                                             effect=effect['object_path']))
                return
            # Loops are scanned once for provenance, not claimed to be executed once.
            for child in children:
                visit(child, guards)
        body = next((n for n in node.get('inner', []) if n.get('kind') == 'CompoundStmt'), {})
        visit(body, [])
        summaries[key] = dict(effects=effects, predicates=predicates)
        return summaries[key]

    target = summarize(target_key)
    results = defaultdict(list)
    for predicate in target['predicates']:
        for effect in predicate['prior_effects']:
            if effect['object_path'] not in predicate['reads']:
                continue
            evidence = dict(effect, target_condition=predicate['condition'], target_line=predicate['line'],
                target_offset=predicate['offset'], target_reads=predicate['reads'],
                target_prefix=predicate['path_conditions'], outcomes=predicate.get('outcomes',['true','false']),
                alias_status='matching_AST_access_path',
                limitations=['Possible influence, not proof this write executes or is the final writer.',
                             'Source guards retain their function scope; use call bindings before forming entry guards.',
                             'Loop iteration identity and unknown aliases require actual-path checking.'])
            for owner, local_path in effect.get('scope_paths', {}).items():
                if owner == target_key: continue
                owner_evidence=dict(evidence, summary_owner=owner, **local_path)
                if owner_evidence not in results[owner]:
                    results[owner].append(owner_evidence)
    return dict(by_candidate=dict(results), unresolved=gaps,
                scope='field provenance for LLM context; never executable assumptions or equivalence claims')
