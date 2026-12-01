"""Observe direct C bodies in place on existing KTests, without forwarding an ABI.

Clang supplies field types and return statement ranges. This only instruments
the existing finite differential replay; it does not synthesize an input domain.
"""
import json
import re


def walk(node):
    yield node
    for child in node.get('inner', []):
        yield from walk(child)


def va_list_type(spelling):
    return bool(re.search(r'\b(?:va_list|__builtin_va_list|__gnuc_va_list|__va_list_tag)\b', spelling))


def call_name(node):
    return next((n.get('referencedDecl', {}).get('name') for n in walk(node.get('inner', [{}])[0])
                 if n.get('kind') == 'DeclRefExpr' and
                 n.get('referencedDecl', {}).get('kind') == 'FunctionDecl'), None)


def format_parameter(node):
    """Locate printf's format from compiler call arguments, not parameter names."""
    indices = {'vsnprintf': 2, 'vsprintf': 1, 'vfprintf': 1, 'vprintf': 0,
               'p_vsnprintf': 2, 'p_vsprintf': 1}
    parameters = {n.get('id'): n.get('name') for n in node.get('inner', [])
                  if n.get('kind') == 'ParmVarDecl'}
    formats = set()
    for call in walk(node):
        if call.get('kind') != 'CallExpr' or call_name(call) not in indices:
            continue
        args = call.get('inner', [])[1:]
        index = indices[call_name(call)]
        if index >= len(args): continue
        refs = {n.get('referencedDecl', {}).get('id') for n in walk(args[index])
                if n.get('kind') == 'DeclRefExpr'}
        if len(refs) == 1 and next(iter(refs)) in parameters:
            formats.add(parameters[next(iter(refs))])
    return next(iter(formats)) if len(formats) == 1 else None


def only_copies_va_parameter(node, name):
    """A copy can be consumed without advancing the caller's va_list cursor."""
    def check(part, allowed=False):
        if part.get('kind') == 'CallExpr':
            allowed = call_name(part) in ('__builtin_va_copy', 'va_copy')
        if part.get('kind') == 'DeclRefExpr' and part.get('referencedDecl', {}).get('name') == name:
            return allowed
        return all(check(child, allowed) for child in part.get('inner', []))
    return check(node)


def return_source_range(raw, node):
    """Keep direct return expressions containing macros, without rewriting macros.

    Clang's end location may point into a macro definition (e.g. NULL). For a
    literal source-level return, locate its terminating semicolon lexically;
    nested GNU statement expressions, strings and comments do not terminate it.
    A return introduced entirely by a macro remains explicitly unobserved.
    """
    begin, end = node['range']['begin'], node['range']['end']
    if 'offset' not in begin:
        return None
    start = begin['offset']
    if not re.match(rb'return\b', raw[start:]):
        return None
    if 'offset' in end:
        return start, end['offset'] + end.get('tokLen', 0)
    depth = 0
    tokens = rb'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[(){}\[\];]'
    for token in re.finditer(tokens, raw[start:], re.S):
        value = token.group()
        if value in (b'(', b'{', b'['): depth += 1
        elif value in (b')', b'}', b']'):
            depth -= 1
            if depth < 0: return None
        elif value == b';' and depth == 0:
            return start, start + token.start()
    return None


class Observations:
    def __init__(self, tree):
        self.aliases = {n['name']: n['type'].get('desugaredQualType', n['type']['qualType'])
                        for n in tree.get('inner', []) if n.get('kind') == 'TypedefDecl'}
        self.records = {}
        for n in walk(tree):
            if n.get('kind') == 'RecordDecl' and n.get('completeDefinition') and n.get('name'):
                self.records[n.get('tagUsed', 'struct')+' '+n['name']] = n
        # Anonymous typedef records are identified by compiler declaration IDs.
        by_id = {n.get('id'): n for n in walk(tree) if n.get('kind') == 'RecordDecl'}
        for n in tree.get('inner', []):
            if n.get('kind') != 'TypedefDecl': continue
            for child in walk(n):
                record = by_id.get(child.get('ownedTagDecl', {}).get('id'))
                if record and record.get('completeDefinition'):
                    self.records[n['name']] = record
        self.values = []
        self.gaps = []

    def resolve(self, spelling):
        spelling=re.sub(r'\b(const|volatile|restrict)\b','',spelling).strip()
        seen = set()
        while spelling not in seen:
            seen.add(spelling)
            match=re.match(r'^(\w+)(\s*(?:\*|\[).*)?$',spelling)
            if not match:break
            base=match[1]
            updated=self.aliases.get(base,base)+(match[2] or '')
            if updated == spelling: break
            spelling = updated
        return re.sub(r'\b(const|volatile|restrict)\b', '', spelling).strip()

    def add(self, name, spelling, expression, valid='1', ancestors=()):
        if len(self.values)>=32:
            self.gaps.append(name+': 32-value observation limit reached');return
        direct_record = self.records.get(spelling)
        resolved = re.sub(r'\s+', ' ', self.resolve(spelling))
        if va_list_type(spelling) or va_list_type(resolved):
            self.gaps.append(name+': va_list argument values are not observed; raw ABI addresses excluded')
            return
        if '(' in resolved:
            self.gaps.append(name+': function pointer or complex declarator not observed')
            return
        array = re.fullmatch(r'(.+?)\s*\[(\d+)\]', resolved)
        if array:
            for i in range(min(32,int(array[2]))):
                self.add(name+'['+str(i)+']', array[1], '('+expression+')['+str(i)+']', valid, ancestors)
            if int(array[2])>32:self.gaps.append(name+': array field observation truncated')
            return
        if resolved.endswith('*'):
            base = resolved[:-1].strip()
            pointer = '('+valid+' ? ('+expression+') : 0)'
            record = self.records.get(base)
            # Record bytes contain padding/addresses; compare fields separately.
            self.values.append(dict(name=name, c_type='unsigned char *', expression='(unsigned char *)'+pointer,
                                    identity_only=bool(record) or base.endswith('*'),
                                    opaque_pointee=base == 'void'))
            if record or base.endswith('*'):
                if base in ancestors:
                    self.gaps.append(name+': recursive pointee graph is incomplete')
                else:
                    self.add(name+'.pointee', base, '*('+expression+')',
                             '('+valid+' && ('+expression+') != 0)', ancestors+(base,))
            return
        record = direct_record or self.records.get(resolved)
        if record:
            if record.get('tagUsed') == 'union':
                self.gaps.append(name+': active union member is unknown')
                return
            for field in record.get('inner', []):
                if field.get('kind') != 'FieldDecl': continue
                if not field.get('name'):
                    self.gaps.append(name+': anonymous field not observed'); continue
                self.add(name+'.'+field['name'], field['type']['qualType'],
                         '('+expression+').'+field['name'], valid, ancestors)
            return
        if '[' in resolved or resolved.startswith(('struct ', 'union ')):
            self.gaps.append(name+': incomplete aggregate layout'); return
        if resolved in ('float', 'double', 'long double'):
            # Pass concrete value bytes instead of an unsupported floating ABI.
            self.values.append(dict(name=name, c_type='unsigned char *',
                expression='(unsigned char *)&('+expression+')', valid=valid))
        else:
            self.values.append(dict(name=name, c_type=resolved,
                                    expression='('+valid+' ? ('+expression+') : 0)'))


def instrument(raw, candidates, bodies, parse_tree, source_path='unit.c'):
    # First place actual candidate bodies. AST ranges must describe these bodies,
    # including their own return statements and va_start operations.
    original_tree = parse_tree(raw) if bodies else None
    original_definitions = {n['name']: n for n in (original_tree or {}).get('inner', [])
                            if n.get('kind') == 'FunctionDecl' and
                            any(c.get('kind') == 'CompoundStmt' for c in n.get('inner', []))}
    for c in sorted(candidates, key=lambda c: c['body_begin'], reverse=True):
        start, end = c['body_begin'], c['body_end']
        assert raw[start:end].decode() == c['original_body']
        body=bodies.get(c['key'],c['original_body'])
        residual = c['original_body'][1:-1]
        if c['key'] in bodies and residual and body.endswith(residual+'\n}'):
            # Counts belong to concrete postchecks only, not timed exploration.
            pos = len(body)-len(residual+'\n}')
            body = body[:pos]+'klee_print_expr("ODA_WITNESS_FALLBACK '+c['key']+'", 1);\n'+body[pos:]
        reset='\n#line '+str(raw[:end].count(b'\n')+1)+' '+json.dumps(str(source_path))+'\n'
        # Generated multi-case bodies can extend into the target's original
        # line range. Give only replacement code a separate debug file so its
        # lines cannot masquerade as target coverage during replay.
        mapping = ('\n#line 1 ' + json.dumps('oda-modeled-body-' + str(c['id']) + '.c') + '\n'
                   if c['key'] in bodies else '')
        raw = raw[:start] + mapping.encode() + body.encode() + reset.encode() + raw[end:]
    tree = parse_tree(raw)
    definitions = {n['name']: n for n in tree.get('inner', []) if n.get('kind') == 'FunctionDecl'
                   and any(c.get('kind') == 'CompoundStmt' for c in n.get('inner', []))}
    hooks, edits = {}, []
    needs_format_probe = False
    for candidate in candidates:
        node = definitions[candidate['name']]
        compound = next(n for n in node['inner'] if n.get('kind') == 'CompoundStmt')
        start, end = compound['range']['begin']['offset'], compound['range']['end']['offset']
        params = [n for n in node.get('inner', []) if n.get('kind') == 'ParmVarDecl']
        copies = []
        inputs = []
        for i, param in enumerate(params):
            if not param.get('name'): continue
            name = 'oda_path_arg_'+str(candidate['id'])+'_'+str(i)
            copies.append('__auto_type '+name+' = '+param['name']+';')
            inputs.append((param['name'], param['type']['qualType'], name))
        result_type = node['type']['qualType'].split('(', 1)[0].strip()
        result_name = 'oda_path_result_'+str(candidate['id'])
        calls = {}
        for phase in ('entry', 'exit'):
            observed = Observations(tree)
            for name, spelling, expr in inputs:
                if va_list_type(spelling) or va_list_type(observed.resolve(spelling)):
                    original_node = original_definitions.get(candidate['name'], node)
                    fmt = format_parameter(original_node)
                    if fmt and only_copies_va_parameter(original_node, name) and only_copies_va_parameter(node, name):
                        needs_format_probe = True
                        observed.values.append(dict(name=name+'.no_format_arguments', c_type='int',
                            expression='oda_path_no_format_arguments('+fmt+')', required_value=1,
                            incomplete_reason=name+': format consumes variadic arguments; typed argument observation unavailable'))
                        continue
                observed.add(name, spelling, expr)
            if phase == 'exit' and result_type != 'void':
                observed.add('oda_path_result', result_type, result_name)
            if node.get('variadic'):
                observed.gaps.append('Unnamed variadic argument effects are not fully observed')
            hook_id = 1000000+int(candidate['id'])*2+(phase == 'exit')
            # The runtime exporter supports at most 32 observed values. A cap is
            # a checking limitation, never a generation or linking restriction.
            if len(observed.values)>32:
                observed.gaps.append('More than 32 observed field values; capture truncated')
            values = observed.values[:32]
            hook = dict(candidate, id=hook_id, original_id=candidate['id'], phase=phase,
                        parameter_declarations=values, observation_gaps=observed.gaps)
            hooks[hook_id] = hook
            types = ', '.join(['unsigned', 'unsigned', *[v['c_type'] for v in values]])
            args = ', '.join(['4096u', '16384u', *[v['expression'] for v in values]])
            calls[phase] = ('klee_print_expr("ODA_WITNESS_BOUNDARY", '+str(hook_id)+');\n'
                           'extern unsigned long long oda_online_generic_context_entry_'+str(hook_id)+
                           '('+types+');\n(void)oda_online_generic_context_entry_'+str(hook_id)+'('+args+');\n')
        entry = '\n'+'\n'.join(copies)+'\n'+calls['entry']
        if candidate['key'] in bodies:
            entry += 'klee_print_expr("ODA_C_STUB '+candidate['key']+'", 1);\n'
        edits.append((start+1, start+1, entry.encode()))
        if result_type == 'void': edits.append((end, end, ('\n'+calls['exit']).encode()))
        for ret in walk(compound):
            if ret.get('kind') != 'ReturnStmt': continue
            span = return_source_range(raw, ret)
            if span is None:
                # Clang exposes a macro expansion return without a replaceable
                # source range. If that return executes, its entry has no exit
                # observation and the KTest remains unverified. Other paths can
                # still be checked independently.
                continue
            a, b = span
            statement = raw[a:b].decode()
            if not statement.startswith('return'):
                raise ValueError('Return source range does not match: '+candidate['key'])
            expression = statement[len('return'):].strip().rstrip(';')
            if expression and result_type != 'void':
                # Observe the value after C's declared return conversion. NULL
                # may be void* (or integer zero), not the returned struct* type.
                text = '{ '+result_type+' '+result_name+' = ('+expression+');\n'+calls['exit']+'return '+result_name+'; }'
            else:
                text = '{ '+(expression+';\n' if expression else '')+calls['exit']+'return; }'
            edits.append((a, b, text.encode()))
    for a, b, replacement in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        # Added observation statements must not move original target line IDs.
        replacement=replacement.replace(b'\n',b' ')+b'\n'*raw[a:b].count(b'\n')
        raw = raw[:a]+replacement+raw[b:]
    if needs_format_probe:
        helper = ('static int oda_path_no_format_arguments(const char *s) { '
                  'unsigned i=0; if (!s) return 0; while(i<4096) { '
                  'if (!s[i]) return 1; if(s[i++]==37) { if(s[i]!=37) return 0; ++i; } '
                  '} return 0; }\n#line 1 '+json.dumps(str(source_path))+'\n')
        raw = helper.encode() + raw
    return raw, hooks
