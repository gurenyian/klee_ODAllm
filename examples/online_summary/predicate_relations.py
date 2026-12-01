"""Compiler-backed caller slices and bounded inverse queries.

The caller is executed with symbolic dependency outputs, not with a guessed
dependency implementation. SAT therefore proves an output-side requirement,
not a reachable dependency input. Input templates need a separate miter check.
Unsupported operations stop that path, and are retained in the report.
"""
import copy
import hashlib
import json
import re
import subprocess
import sys
import time

from oda_commit import call_name, walk


class Unsupported(ValueError):
    pass


def require_z3():
    try:
        import z3
    except ImportError as exc:
        raise RuntimeError('z3-solver is required by target relation extraction in '
                           + sys.executable + '; install requirements.txt into this Python environment') from exc
    return z3


def location(node):
    loc = node.get('range', {}).get('begin', {})
    return loc.get('expansionLoc', loc)


def enum_values(tree):
    """Resolve compiler-active enum constants, including implicit increments."""
    values = {}
    for declaration in walk(tree):
        if declaration.get('kind') != 'EnumDecl':
            continue
        previous = -1
        for member in declaration.get('inner', []):
            if member.get('kind') != 'EnumConstantDecl':
                continue
            initializer = member.get('inner', [])
            if initializer:
                constants = [part for part in walk(initializer[0])
                             if part.get('kind') == 'ConstantExpr' and 'value' in part]
                previous = int(constants[0]['value'], 0) if constants else None
            elif previous is not None:
                previous += 1
            if previous is not None:
                values[member['id']] = previous
    return values


def compiler_layout(clang, flags):
    result = subprocess.run([clang, *flags, '-dM', '-E', '-x', 'c', '-'],
                            input='', capture_output=True, text=True, check=True)
    macros = dict(re.findall(r'^#define (\w+) (.+)$', result.stdout, re.M))
    char_bits = int(macros['__CHAR_BIT__'])
    return dict(widths={name: int(macros[macro]) * char_bits for name, macro in (
        ('short', '__SIZEOF_SHORT__'), ('int', '__SIZEOF_INT__'),
        ('long', '__SIZEOF_LONG__'), ('long long', '__SIZEOF_LONG_LONG__'),
        ('pointer', '__SIZEOF_POINTER__'))}, char_bits=char_bits,
        char_unsigned='__CHAR_UNSIGNED__' in macros,
        compiler=clang, flags=list(flags))


def strip(node):
    while node.get('kind') in ('ParenExpr', 'ConstantExpr'):
        node = node['inner'][0]
    return node


class CallerSlice:
    def __init__(self, node, raw, candidate, layout, timeout_ms=1500, path_limit=192,
                 enumerators=None):
        import z3
        self.z = z3
        self.node, self.raw, self.candidate, self.layout = node, raw, candidate, layout
        self.timeout_ms, self.path_limit = timeout_ms, path_limit
        self.symbols, self.observed, self.goals, self.unsupported = {}, [], [], []
        self.states_seen = 0
        self.deadline = time.monotonic() + 5
        self.declarations = {n['id']: n for n in walk(node)
                             if n.get('kind') in ('ParmVarDecl', 'VarDecl')}
        self.parameters = [n for n in node.get('inner', []) if n.get('kind') == 'ParmVarDecl']
        self.enumerators = enumerators or {}

    def line(self, node):
        offset = location(node).get('offset')
        return self.raw[:offset].count(b'\n') + 1 if offset is not None else None

    def ctype(self, node):
        info = node.get('type', {})
        return info.get('desugaredQualType', info.get('qualType', ''))

    def limits(self, node):
        kind = self.ctype(node)
        kind = re.sub(r'\b(const|volatile|restrict)\b', '', kind).strip()
        if '*' in kind:
            raise Unsupported('pointer arithmetic or integer conversion: ' + kind)
        unsigned = kind.startswith('unsigned') or (kind == 'char' and self.layout['char_unsigned'])
        if kind in ('_Bool', 'bool'):
            return 0, 1
        if 'char' in kind:
            bits = self.layout['char_bits']
        else:
            plain = kind.replace('unsigned', '').replace('signed', '').strip() or 'int'
            if plain not in self.layout['widths']:
                raise Unsupported('unresolved integer type: ' + kind)
            bits = self.layout['widths'][plain]
        return (0, (1 << bits) - 1) if unsigned else (-(1 << (bits - 1)), (1 << (bits - 1)) - 1)

    def fresh(self, name, node, state, metadata):
        if name not in self.symbols:
            self.symbols[name] = self.z.Int(name)
            low, high = self.limits(node)
            self.observed.append(dict(symbol=name, c_type=self.ctype(node),
                                      minimum=low, maximum=high, **metadata))
        symbol = self.symbols[name]
        low, high = self.limits(node)
        state['pc'] += [symbol >= low, symbol <= high]
        return symbol

    def wrap(self, value, node):
        low, high = self.limits(node)
        if self.z.is_bool(value):
            value = self.z.If(value, 1, 0)
        if self.ctype(node) in ('_Bool', 'bool'):
            return self.z.If(self.truth(value), 1, 0)
        return self.z.simplify((value - low) % (high - low + 1) + low)

    def truth(self, value):
        if isinstance(value, tuple):
            if value[0] == 'null_pointer':
                return self.z.BoolVal(False)
            if value[0] == 'input_pointer':
                return self.z.Bool(value[1] + '_nonnull')
            if value[0] in ('address', 'output_pointer'):
                return self.z.BoolVal(True)
            raise Unsupported('unknown pointer truth value')
        return value if self.z.is_bool(value) else value != 0

    def fork(self, state):
        return {**state, 'env': dict(state['env']), 'pc': list(state['pc']),
                'trace': list(state['trace']), 'calls': list(state['calls'])}

    def feasible(self, state):
        remaining = int((self.deadline-time.monotonic())*1000)
        if remaining <= 0: raise Unsupported('caller extraction time budget reached')
        solver = self.z.Solver(); solver.set(timeout=min(self.timeout_ms,remaining))
        solver.add(*state['pc'])
        result = solver.check()
        if result == self.z.unknown:
            raise Unsupported('solver unknown: ' + solver.reason_unknown())
        return result == self.z.sat

    def expr(self, node, state):
        node = strip(node)
        kind, children = node.get('kind'), node.get('inner', [])
        if kind in ('IntegerLiteral', 'CharacterLiteral'):
            return self.z.IntVal(int(node['value']))
        if kind in ('ImplicitCastExpr', 'CStyleCastExpr'):
            value = self.expr(children[0], state)
            if node.get('castKind') == 'NullToPointer':
                if isinstance(value, tuple) and value[0] == 'null_pointer':
                    return value
                if self.z.is_int_value(value) and value.as_long() == 0:
                    return ('null_pointer',)
                raise Unsupported('nonzero null pointer conversion')
            if node.get('castKind') in ('NoOp', 'BitCast') and isinstance(value, tuple):
                return value
            if isinstance(value, tuple) or node.get('castKind') == 'LValueToRValue':
                return value
            if node.get('castKind') == 'IntegralToBoolean':
                return self.z.If(self.truth(value), self.z.IntVal(1), self.z.IntVal(0))
            if node.get('castKind') == 'IntegralCast':
                return self.wrap(value, node)
            raise Unsupported('cast: ' + node.get('castKind', 'unknown'))
        if kind == 'DeclRefExpr':
            key = node['referencedDecl']['id']
            if node['referencedDecl'].get('kind') == 'EnumConstantDecl' and key in self.enumerators:
                return self.z.IntVal(self.enumerators[key])
            if key not in state['env']:
                raise Unsupported('uninitialized or nonlocal value: ' + node['referencedDecl'].get('name', key))
            return state['env'][key]
        if kind == 'VAArgExpr':
            index = state.get('va_index', 0)
            state['va_index'] = index + 1
            name = 'vararg_' + str(index) + '_' + re.sub(r'\W+', '_', self.ctype(node))
            if '*' in self.ctype(node):
                return ('input_pointer', name)
            return self.fresh(name, node, state,
                              dict(kind='caller_vararg', index=index))
        if kind == 'UnaryOperator':
            op = node['opcode']
            if op == '&':
                child = strip(children[0])
                if child.get('kind') != 'DeclRefExpr':
                    raise Unsupported('address requires a direct local binding')
                return ('address', child['referencedDecl']['id'], child)
            value = self.expr(children[0], state)
            if op == '!':
                return self.z.Not(self.truth(value))
            if op == '-':
                low, high = self.limits(node)
                state['pc'] += [-value >= low, -value <= high]
                return -value
            if op == '*':
                return self.read(value, 0, node, state)
            raise Unsupported('unary operator: ' + op)
        if kind == 'ArraySubscriptExpr':
            offset = self.z.simplify(self.expr(children[1], state))
            if not self.z.is_int_value(offset):
                raise Unsupported('symbolic memory index')
            return self.read(self.expr(children[0], state), offset.as_long(), node, state)
        if kind == 'BinaryOperator':
            op = node['opcode']
            if op in ('&&', '||'):
                raise Unsupported('short circuit must be lowered as control flow')
            if op == '=':
                value = self.expr(children[1], state)
                dest = strip(children[0])
                if dest.get('kind') != 'DeclRefExpr':
                    raise Unsupported('nonlocal assignment outside observed slice')
                state['env'][dest['referencedDecl']['id']] = value
                return value
            a, b = self.expr(children[0], state), self.expr(children[1], state)
            if isinstance(a, tuple) or isinstance(b, tuple):
                if op in ('==', '!=') and isinstance(a, tuple) and isinstance(b, tuple):
                    if a[0] == 'null_pointer' or b[0] == 'null_pointer':
                        pointer = b if a[0] == 'null_pointer' else a
                        nonnull = self.truth(pointer)
                        return nonnull if op == '!=' else self.z.Not(nonnull)
                raise Unsupported('pointer comparison/arithmetic')
            if op in ('==', '!=', '<', '<=', '>', '>='):
                return {'==': lambda: a == b, '!=': lambda: a != b,
                        '<': lambda: a < b, '<=': lambda: a <= b,
                        '>': lambda: a > b, '>=': lambda: a >= b}[op]()
            if op not in ('+', '-', '*'):
                raise Unsupported('binary operator: ' + op)
            value = {'+': lambda: a + b, '-': lambda: a - b, '*': lambda: a * b}[op]()
            low, high = self.limits(node)
            if low < 0:
                state['pc'] += [value >= low, value <= high]  # exclude signed UB
                return self.z.simplify(value)
            return self.wrap(value, node)
        if kind == 'CallExpr':
            name = call_name(node)
            args = children[1:]
            if name == self.candidate['name']:
                if state['calls']:
                    raise Unsupported('multiple candidate invocations require distinct memory versions')
                params = self.candidate.get('parameters', [])
                constants = {}
                for index, arg in enumerate(args):
                    part = strip(arg)
                    if part.get('kind') == 'IntegerLiteral' and index < len(params):
                        constants[params[index]] = int(part['value'])
                state['calls'].append(dict(line=self.line(node), function=name,
                                           constant_arguments=constants))
                for index, arg in enumerate(args):
                    arg = strip(arg)
                    if arg.get('kind') != 'UnaryOperator' or arg.get('opcode') != '&':
                        continue
                    address = self.expr(arg, state)
                    _, identifier, ref = address
                    formal = params[index] if index < len(params) else 'arg' + str(index)
                    symbol = 'out_' + formal
                    if '*' in self.ctype(ref):
                        state['env'][identifier] = ('output_pointer', symbol)
                    elif self.ctype(ref).startswith(('struct ', 'union ')):
                        state['env'][identifier] = ('opaque_output', symbol)
                        item = dict(line=self.line(node),
                                    reason='aggregate candidate output is not modeled; return-only paths remain')
                        if item not in self.unsupported:
                            self.unsupported.append(item)
                    else:
                        state['env'][identifier] = self.fresh(symbol, ref, state,
                            dict(kind='parameter_write', formal=formal, index=index,
                                 caller=ref['referencedDecl']['name'], call_line=self.line(node)))
                return self.fresh('return_value', node, state,
                                  dict(kind='return', formal='return', call_line=self.line(node)))
            if name in ('__builtin_mul_overflow', '__builtin_add_overflow', '__builtin_sub_overflow'):
                a, b = self.expr(args[0], state), self.expr(args[1], state)
                address = self.expr(args[2], state)
                if not isinstance(address, tuple) or address[0] != 'address':
                    raise Unsupported('overflow result is not a direct local binding')
                _, identifier, ref = address
                value = {'__builtin_mul_overflow': lambda: a * b,
                         '__builtin_add_overflow': lambda: a + b,
                         '__builtin_sub_overflow': lambda: a - b}[name]()
                low, high = self.limits(ref)
                state['env'][identifier] = self.wrap(value, ref)
                state['trace'].append(dict(line=self.line(node), operation=name,
                    mathematical_result=str(self.z.simplify(value)), result_type=self.ctype(ref),
                    result_range=[low, high], destination=ref['referencedDecl']['name']))
                return self.z.Or(value < low, value > high)
            raise Unsupported('call semantics unavailable: ' + str(name))
        raise Unsupported('expression: ' + str(kind))

    def read(self, pointer, offset, node, state):
        if not isinstance(pointer, tuple) or pointer[0] != 'output_pointer' or offset < 0:
            raise Unsupported('memory read outside candidate output pointer')
        return self.fresh(pointer[1] + '_at_' + str(offset), node, state,
            dict(kind='output_pointee_read', pointer=pointer[1], offset=offset))

    def branch(self, node, state, outcome):
        node = strip(node)
        if node.get('kind') == 'UnaryOperator' and node.get('opcode') == '!':
            return self.branch(node['inner'][0], state, not outcome)
        if node.get('kind') == 'BinaryOperator' and node.get('opcode') in ('&&', '||'):
            a, b = node['inner']; conjunction = node['opcode'] == '&&'
            if outcome == conjunction:
                return [last for first in self.safe_branch(a, state, outcome)
                        for last in self.safe_branch(b, first, outcome)]
            first = self.safe_branch(a, state, outcome)
            second = [last for mid in self.safe_branch(a, state, not outcome)
                      for last in self.safe_branch(b, mid, outcome)]
            return first + second
        state = self.fork(state)
        value = self.truth(self.expr(node, state))
        state['pc'].append(value if outcome else self.z.Not(value))
        state['trace'].append(dict(line=self.line(node), column=location(node).get('col'), outcome=outcome))
        return [state] if self.feasible(state) else []

    def safe_branch(self, node, state, outcome):
        try:
            return self.branch(node, state, outcome)
        except Unsupported as exc:
            item = dict(line=self.line(node), reason=str(exc),
                        impact='this symbolic analysis path stopped; later relations are unknown, not absent')
            if item not in self.unsupported:
                self.unsupported.append(item)
            return []

    def record(self, node, state):
        if state['calls']:
            self.goals.append((self.line(node), self.fork(state)))

    def run(self, node, state):
        self.states_seen += 1
        if time.monotonic() >= self.deadline:
            raise Unsupported('caller extraction time budget reached')
        if self.states_seen > self.path_limit * 20:
            raise Unsupported('caller exploration limit reached')
        kind, children = node.get('kind'), node.get('inner', [])
        if kind not in ('CompoundStmt', 'DeclStmt'):
            self.record(node, state)
        if kind == 'CompoundStmt':
            states = [state]
            for child in children:
                states = [last for current in states for last in self.safe_run(child, current)]
                if len(states) > self.path_limit:
                    raise Unsupported('caller path limit reached')
            return states
        if kind == 'DeclStmt':
            for decl in children:
                if decl.get('kind') != 'VarDecl': continue
                if decl.get('inner'):
                    initializer = decl['inner'][-1]
                    if initializer.get('kind') == 'InitListExpr' and not any(
                            part.get('kind') in ('CallExpr', 'VAArgExpr') or
                            (part.get('kind') == 'BinaryOperator' and part.get('opcode') == '=') or
                            (part.get('kind') == 'UnaryOperator' and part.get('opcode') in ('++', '--'))
                            for part in walk(initializer)):
                        state['env'][decl['id']] = ('opaque_local', decl['id'])
                    else:
                        state['env'][decl['id']] = self.expr(initializer, state)
            return [state]
        if kind == 'CallExpr' and call_name(node) in ('__builtin_va_start', '__builtin_va_end'):
            if call_name(node) == '__builtin_va_start':
                state['va_index'] = 0
            return [state]
        if kind == 'IfStmt':
            if len(children) not in (2, 3):
                raise Unsupported('if with declaration initializer')
            results = []
            for outcome, index in ((True, 1), (False, 2)):
                for current in self.branch(children[0], state, outcome):
                    results += self.safe_run(children[index], current) if index < len(children) else [current]
            return results
        if kind == 'SwitchStmt':
            value = self.expr(children[0], state)
            sequence, labels = [], []
            def flatten(part):
                if part.get('kind') == 'CaseStmt':
                    value_node, statement = part['inner']
                    constant = (self.z.IntVal(int(value_node['value']))
                                if value_node.get('kind') == 'ConstantExpr' and 'value' in value_node
                                else self.z.simplify(self.expr(value_node, self.fork(state))))
                    if not self.z.is_int_value(constant):
                        raise Unsupported('nonconstant case')
                    labels.append((constant.as_long(), len(sequence)))
                    flatten(statement)
                elif part.get('kind') == 'DefaultStmt':
                    labels.append((None, len(sequence))); flatten(part['inner'][0])
                else:
                    sequence.append(part)
            for child in children[1].get('inner', []):
                flatten(child)
            results = []
            for constant, start in labels:
                current = self.fork(state)
                predicate = (value == constant if constant is not None else
                             self.z.And(*[value != c for c, _ in labels if c is not None]))
                current['pc'].append(predicate)
                if not self.feasible(current):
                    continue
                current['trace'].append(dict(line=self.line(node), switch_case=constant))
                active = [current]
                for stmt in sequence[start:]:
                    if stmt.get('kind') == 'BreakStmt':
                        break
                    active = [last for s in active for last in self.safe_run(stmt, s)]
                results += active
            if not any(c is None for c, _ in labels):
                current = self.fork(state)
                current['pc'].append(self.z.And(*[value != c for c, _ in labels]))
                if self.feasible(current): results.append(current)
            return results
        if kind in ('ReturnStmt', 'GotoStmt'):
            if kind == 'GotoStmt':
                item = dict(line=self.line(node), reason='goto destination not explored; pre-goto goals remain valid')
                if item not in self.unsupported: self.unsupported.append(item)
            return []
        if kind in ('NullStmt',):
            return [state]
        self.expr(node, state)
        return [state]

    def safe_run(self, node, state):
        try:
            return self.run(node, state)
        except Unsupported as exc:
            item = dict(line=self.line(node), reason=str(exc))
            if item not in self.unsupported: self.unsupported.append(item)
            return []

    def extract(self):
        state = dict(env={}, pc=[], trace=[], calls=[])
        for parameter in self.parameters:
            if '*' in self.ctype(parameter):
                state['env'][parameter['id']] = ('input_pointer', parameter['name'])
            else:
                state['env'][parameter['id']] = self.fresh('input_' + parameter['name'], parameter,
                    state, dict(kind='caller_input', formal=parameter['name']))
        body = next(n for n in self.node['inner'] if n.get('kind') == 'CompoundStmt')
        self.safe_run(body, state)
        goals, seen = [], set()
        for line, current in self.goals:
            solver = self.z.Solver(); solver.add(*current['pc'])
            query = solver.to_smt2()
            fingerprint = hashlib.sha256(query.encode()).hexdigest()
            if (line, fingerprint) in seen: continue
            seen.add((line, fingerprint))
            goals.append(dict(line=line, constraints_smt2=query, path=current['trace'],
                              query_sha256=fingerprint, call_sites=current['calls']))
        return dict(version=1, status='partial' if self.unsupported else 'extracted',
                    caller=self.node['name'], candidate=self.candidate['key'],
                    source_sha256=hashlib.sha256(self.raw).hexdigest(),
                    layout=self.layout, observables=self.observed, goals=goals,
                    unsupported=self.unsupported,
                    empty_goals_reason=('analysis_incomplete' if self.unsupported else 'no_observed_output_goal') if not goals else None,
                    scope='output-side necessary conditions; dependency semantics and pointer validity require original-code validation')


def extract_relations(node, raw, candidate, layout, enumerators=None):
    started = time.monotonic()
    try:
        result = CallerSlice(node, raw, candidate, layout, enumerators=enumerators).extract()
    except ImportError as exc:
        result = dict(status='unavailable', goals=[], reason=str(exc),
                      python_executable=sys.executable)
    result['seconds'] = time.monotonic() - started
    return result


def solve_relations(candidate, feedback=None, timeout_ms=1000, max_goals=12):
    """Solve only selected coverage goals. Unknown never means unsat or verified."""
    started = time.monotonic()
    context = candidate.get('target_relation_analysis')
    if not context:
        return dict(status='unavailable', reason='No compiler-backed relation inventory', goals=[])
    try:
        import z3
    except ImportError as exc:
        return dict(status='unavailable', reason=str(exc),
                    python_executable=sys.executable, goals=[])
    feedback = feedback if isinstance(feedback, dict) else {}
    missing = feedback.get('branch_coverage_feedback', {}).get('uncovered_lines', [])
    branch_rows = feedback.get('branch_coverage_feedback', {}).get('original_branch_conditions', [])
    branches = {(row['start_line'], row['start_column'], outcome)
                for row in branch_rows for outcome, key in ((True, 'true_count'), (False, 'false_count'))
                if row.get(key) == 0}
    target_file = candidate.get('target_file', '')
    lines = set()
    for item in missing:
        if isinstance(item, int): lines.add(item)
        elif isinstance(item, str) and ':' in item:
            file, number = item.rsplit(':', 1)
            if number.isdigit() and (not target_file or file.replace('\\', '/').endswith(target_file)):
                lines.add(int(number))
    goals = [g for g in context.get('goals', []) if not (lines or branches) or g['line'] in lines or
             any((p.get('line'), p.get('column'), p.get('outcome')) in branches for p in g['path'])]
    # Prefer paths that actually read a dependency output in a conditional.
    goals.sort(key=lambda g: (-sum('operation' in p for p in g['path']), g['line']))
    rows = []
    for goal in goals[:max_goals]:
        solver = z3.Solver(); solver.set(timeout=timeout_ms)
        solver.from_string(goal['constraints_smt2'])
        result = solver.check()
        row = dict(line=goal['line'], query_sha256=goal['query_sha256'],
                   status=str(result), path=goal['path'], projections=[])
        if result == z3.sat:
            model = solver.model()
            for observable in context.get('observables', []):
                name = observable['symbol']; symbol = z3.Int(name)
                if name not in goal['constraints_smt2']: continue
                entry = dict(observable, witness=model.eval(symbol, model_completion=True).as_long())
                bounds = []
                for minimize in (True, False):
                    opt = z3.Optimize(); opt.set(timeout=timeout_ms)
                    opt.add(*solver.assertions())
                    handle = opt.minimize(symbol) if minimize else opt.maximize(symbol)
                    status = opt.check()
                    bound = opt.lower(handle) if minimize and status == z3.sat else (
                        opt.upper(handle) if status == z3.sat else None)
                    bounds.append(bound.as_long() if bound is not None and z3.is_int_value(bound) else None)
                entry['interval_hull'] = bounds
                entry['hull_is_joint_input_domain'] = False
                row['projections'].append(entry)
        elif result == z3.unknown:
            row['reason'] = solver.reason_unknown()
        rows.append(row)
    return dict(status='solved' if rows else 'no_selected_goal', goals=rows,
                selection='own uncovered lines/branch outcomes' if lines or branches else 'source goals; no coverage feedback supplied',
                omitted_goals=max(0, len(goals)-max_goals), seconds=time.monotonic()-started,
                inventory_status=context.get('status'), unsupported=context.get('unsupported', []),
                scope='exact SMT formula for supported caller paths; interval projections may contain holes and lose correlations; input inverse requires verified dependency relation')
