"""Discover and instrument supported internal dependencies without naming them."""
import json
import re
import subprocess

from oda_commit import analyze_graph, call_name, extract_functions, walk
from examples.online_summary.target_goals import (caller_context, candidate_predicates,
                                                  extract_target_goals)
from examples.online_summary.predicate_relations import compiler_layout, enum_values, extract_relations
from examples.online_summary.field_relations import extract_field_relations
from examples.online_summary.typed_stub import TYPES
from examples.online_summary.generic_abi import configuration, describe, instrument_body


def dependency_context(function, by_key, character_limit=32000):
    """Supply deeper semantics without creating deeper summary sites."""
    pending = list(function['edges'])
    seen = {function['key']}
    graph, sources, omitted = {}, {}, []
    remaining = character_limit
    while pending:
        key = pending.pop(0)
        if key in seen or key not in by_key:
            continue
        seen.add(key)
        item = by_key[key]
        graph[key] = list(item['edges'])
        if len(item['source']) <= remaining:
            sources[key] = item['source']
            remaining -= len(item['source'])
        else:
            omitted.append(key)
        pending.extend(item['edges'])
    return dict(graph=graph, sources=sources, omitted_sources=omitted,
                scope='context only; original direct summary sites unchanged')


def discover(source, names, target_key, changes, clang='clang-13',
             shared_changes=(), protected_files=(), stub=False, typed=False, cflags=(),
             compiled_c=False, source_cflags=None, generic_config=None,
             outermost_only=False, direct_link=False):
    if stub and typed:
        raise ValueError('Select one stub ABI')
    functions = []
    definitions = {}
    global_declarations = {}
    source_bytes = {}
    aliases = {}
    local_records = {}
    active_enumerators = {}
    enumerator_values = {}
    if generic_config is not None:
        generic_config = configuration(generic_config)
        if not typed or not compiled_c:
            raise ValueError('Generic ABI requires compiled typed mode')
    for name in names:
        path = source / name
        raw = path.read_bytes()
        source_bytes[name] = raw
        flags = (source_cflags or {}).get(name, cflags)
        result = subprocess.run([clang, '-std=c11', *flags, '-Xclang', '-ast-dump=json',
                                 '-fsyntax-only', str(path)], text=True, capture_output=True, check=True)
        tree = json.loads(result.stdout)
        enumerator_values[name] = enum_values(tree)
        aliases[name] = {part['name']: part['type'].get('desugaredQualType', part['type']['qualType'])
                         for part in tree.get('inner', []) if part.get('kind') == 'TypedefDecl'}
        active_enumerators[name] = sorted({part['name'] for part in walk(tree)
                                           if part.get('kind') == 'EnumConstantDecl' and part.get('name')})
        local_records[name] = {}
        for part in tree.get('inner', []):
            if (part.get('kind') != 'RecordDecl' or not part.get('completeDefinition') or
                    not part.get('name') or part.get('loc', {}).get('includedFrom')):
                continue
            begin = part.get('range', {}).get('begin', {})
            end = part.get('range', {}).get('end', {})
            if ('offset' not in begin or 'offset' not in end or
                    part.get('loc', {}).get('file', str(path)) != str(path)):
                continue
            declaration = raw[begin['offset']:end['offset'] + end.get('tokLen', 0)]
            local_records[name][part.get('tagUsed', 'struct') + ' ' + part['name']] = (
                declaration.decode(errors='replace').rstrip() + ';')
        functions.extend(extract_functions(tree, path, name))
        for node in tree.get('inner', []):
            if node.get('kind') == 'VarDecl':
                begin = node.get('range', {}).get('begin', {})
                end = node.get('range', {}).get('end', {})
                location = node.get('loc', {})
                if ('offset' in begin and 'offset' in end and
                        not location.get('includedFrom') and
                        ('file' not in location or location['file'] == str(path))):
                    declaration = raw[begin['offset']:end['offset'] + end.get('tokLen', 0)]
                    global_declarations[name, node['id']] = declaration[:512].decode(errors='replace')
            if node.get('kind') == 'FunctionDecl' and any(
                    child.get('kind') == 'CompoundStmt' for child in node.get('inner', [])):
                definitions[name + '::' + node['name']] = node
    # Online stubs remain provisional and are checked on real executions; a
    # changed header alone does not exclude an unchanged repository callee.
    functions = analyze_graph(functions, target_key, changes)
    by_key = {function['key']: function for function in functions}
    direct_keys = set(by_key[target_key]['edges']) if outermost_only else None

    def nonlocal_state_refs(function):
        node = definitions[function['key']]
        local_ids = {part['id'] for part in walk(node)
                     if part.get('kind') == 'ParmVarDecl' or
                     (part.get('kind') == 'VarDecl' and part.get('storageClass') != 'static')}
        references = {}
        for part in walk(node):
            declaration = part.get('referencedDecl', {})
            if (part.get('kind') == 'DeclRefExpr' and declaration.get('kind') == 'VarDecl' and
                    declaration.get('id') not in local_ids):
                references[declaration['id']] = dict(name=declaration.get('name'),
                                                     type=declaration.get('type', {}).get('qualType'),
                                                     declaration=global_declarations.get(
                                                         (function['file'], declaration['id'])))
        return sorted(references.values(), key=lambda row: (row['name'] or '', row['type'] or ''))

    def safe_body(function, output_id=None, allow_nonlocal=False):
        node = definitions[function['key']]
        for part in walk(node):
            if part.get('kind') in ('ArraySubscriptExpr', 'MemberExpr', 'AsmStmt'):
                return False
            if part.get('kind') == 'UnaryOperator' and part.get('opcode') == '*':
                references = [ref for ref in walk(part) if ref.get('kind') == 'DeclRefExpr']
                if output_id is None or len(references) != 1 or references[0].get(
                        'referencedDecl', {}).get('id') != output_id:
                    return False
        return (allow_nonlocal or
                (not function['nonlocal_state_refs'] and
                 not any(write['global_state'] for write in function['writes'])))

    def output_only_writes(function, output_id):
        node = definitions[function['key']]
        permitted = set()
        for part in walk(node):
            if part.get('kind') != 'BinaryOperator' or part.get('opcode') != '=':
                continue
            left = part.get('inner', [None])[0]
            if left and left.get('kind') == 'UnaryOperator' and left.get('opcode') == '*':
                permitted.update(reference['id'] for reference in walk(left)
                                 if reference.get('kind') == 'DeclRefExpr' and
                                 reference.get('referencedDecl', {}).get('id') == output_id)
        return all(part['id'] in permitted for part in walk(node)
                   if part.get('kind') == 'DeclRefExpr' and
                   part.get('referencedDecl', {}).get('id') == output_id)

    allocators = {'malloc', 'calloc', 'realloc', 'reallocarray', 'free',
                  'git__malloc', 'git__calloc', 'git__realloc',
                  'git__reallocarray', 'git__free'}

    def aggregate_ownership_risk(function, unbound_state):
        allocating = {item['function'] for item in unbound_state
                      if item['kind'] == 'external_call' and
                      allocators.intersection(item['callees'])}
        if function['key'] in allocating:
            return True
        for key in function['edges']:
            callee = by_key[key]
            if not allocating.intersection(callee['subtree']):
                continue
            node = definitions[key]
            signature = node['type'].get('desugaredQualType', node['type']['qualType'])
            if '*' in signature.split('(', 1)[0]:
                return True
            for parameter in node.get('inner', []):
                if parameter.get('kind') != 'ParmVarDecl':
                    continue
                spelling = parameter['type'].get('desugaredQualType',
                                                 parameter['type']['qualType'])
                if '*' not in spelling:
                    continue
                base = spelling.split('*', 1)[0].split()
                if spelling.count('*') != 1 or 'const' not in base or 'void' in base:
                    return True
            calls = [part for part in walk(definitions[function['key']])
                     if part.get('kind') == 'CallExpr' and call_name(part) == callee['name']]
            if not calls:
                return True
            for call in calls:
                for argument in call.get('inner', [])[1:]:
                    parts = list(walk(argument))
                    if (any(part.get('kind') in ('DeclRefExpr', 'MemberExpr',
                                                'CallExpr', 'ArraySubscriptExpr') for part in parts)
                            or not any(part.get('kind') in ('StringLiteral', 'IntegerLiteral',
                                                             'CharacterLiteral') for part in parts)):
                        return True
        return False

    def effect_inventory(function, generic, unbound_state):
        """Syntactic effects for the request, not a proof of complete C effects."""
        node = definitions[function['key']]
        raw = source_bytes[function['file']]
        formal_ids = {part['id']: part['name'] for part in node.get('inner', [])
                      if part.get('kind') == 'ParmVarDecl'}
        direct_writes = []
        for part in walk(node):
            inner = part.get('inner', [])
            if not inner or not (
                    (part.get('kind') in ('BinaryOperator', 'CompoundAssignOperator') and
                     part.get('opcode') in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=')) or
                    (part.get('kind') == 'UnaryOperator' and part.get('opcode') in ('++', '--'))):
                continue
            left = inner[0]
            parts = list(walk(left))
            if not any(item.get('kind') in ('MemberExpr', 'ArraySubscriptExpr') or
                       (item.get('kind') == 'UnaryOperator' and item.get('opcode') == '*')
                       for item in parts):
                continue
            begin = left.get('range', {}).get('begin', {})
            end = left.get('range', {}).get('end', {})
            if 'offset' not in begin or 'offset' not in end:
                continue
            expression = raw[begin['offset']:end['offset'] + end.get('tokLen', 0)].decode(
                errors='replace').strip()
            references = sorted({formal_ids[item.get('referencedDecl', {}).get('id')]
                                 for item in parts if item.get('kind') == 'DeclRefExpr' and
                                 item.get('referencedDecl', {}).get('id') in formal_ids})
            entry = dict(target=expression[:160], formal_references=references,
                         source_line=raw[:begin['offset']].count(b'\n') + 1)
            if entry not in direct_writes:
                direct_writes.append(entry)
        return dict(source='clang_ast_syntactic_not_complete_effect_proof',
                    formal_arguments=[dict(name=part['name'], c_type=part['original_type'],
                                           pointer=part['kind'] == 'pointer')
                                      for part in generic['parameters']] if generic else [],
                    return_type=generic['result']['c_type'] if generic else None,
                    direct_memory_writes=direct_writes[:16],
                    direct_memory_writes_truncated=len(direct_writes) > 16,
                    nonlocal_or_external_effects=[dict(function=item['function'], kind=item['kind'],
                        names=([symbol['name'] for symbol in item.get('symbols', [])]
                               if item['kind'] == 'nonlocal_reference' else item.get('callees', [])))
                        for item in unbound_state],
                    possible_transitive_allocation_or_free=sorted({callee for item in unbound_state
                        if item['kind'] == 'external_call' for callee in item['callees']
                        if callee in allocators}),
                    direct_allocation_or_free=sorted(set(function['external_calls']) & allocators),
                    internal_callees=list(function['edges']))

    def guarded_leaf_precondition(function, parameters, generic):
        """Bypass a leaf's global fallback only when its source proves the guard."""
        if (not generic or len(parameters) != 1 or
                not generic['parameters'][0].get('aggregate') or
                function['edges'] or function['external_calls'] or
                not function['nonlocal_state_refs'] or
                any(write['global_state'] for write in function['writes']) or
                not any(write['memory'] for write in function['writes'])):
            return None
        node = definitions[function['key']]
        body = next((part for part in node.get('inner', [])
                     if part.get('kind') == 'CompoundStmt'), None)
        if body is None:
            return None
        parameter_id = parameters[0]['id']
        global_refs = [part for part in walk(node)
                       if part.get('kind') == 'DeclRefExpr' and
                       part.get('referencedDecl', {}).get('kind') == 'VarDecl' and
                       part.get('referencedDecl', {}).get('name') in
                       {ref['name'] for ref in function['nonlocal_state_refs']}]
        for branch in body.get('inner', []):
            children = branch.get('inner', [])
            if branch.get('kind') != 'IfStmt' or len(children) != 2:
                continue
            condition, fallback = children
            operators = [part for part in walk(condition)
                         if part.get('kind') == 'UnaryOperator']
            members = [part for part in walk(condition)
                       if part.get('kind') == 'MemberExpr']
            refs = [part for part in walk(condition)
                    if part.get('kind') == 'DeclRefExpr']
            if (len(operators) != 1 or operators[0].get('opcode') != '!' or
                    len(members) != 1 or not members[0].get('isArrow') or
                    len(refs) != 1 or
                    refs[0].get('referencedDecl', {}).get('id') != parameter_id):
                continue
            bounds = fallback.get('range', {})
            start = bounds.get('begin', {}).get('offset')
            end = bounds.get('end', {}).get('offset')
            if (start is None or end is None or not global_refs or
                    not all(start <= ref.get('range', {}).get('begin', {}).get('offset', -1) <= end
                            for ref in global_refs)):
                continue
            member_range = members[0].get('range', {})
            first = member_range.get('begin', {}).get('offset')
            last = member_range.get('end', {}).get('offset')
            length = member_range.get('end', {}).get('tokLen', 0)
            if first is not None and last is not None and length:
                return source_bytes[function['file']][first:last + length].decode()
        return None

    def bind_no_thread_tls_state(function, generic):
        """Expose libgit2's active no-thread TLS fallback as live ABI arguments."""
        if (not generic or function['name'] != 'git_tlsdata_set' or
                not function['file'].endswith('/thread.c') or
                function['edges'] or function['external_calls'] or
                {ref['name'] for ref in function['nonlocal_state_refs']} !=
                {'tlsdata_values', 'tlsdata_cnt'} or
                not all(ref['declaration'] for ref in function['nonlocal_state_refs'])):
            return None
        raw = source_bytes[function['file']].decode(errors='replace')
        typedef = re.search(r'typedef\s+struct\s*\{[^{}]+\}\s*tlsdata_value\s*;', raw)
        if (not typedef or
                not re.search(r'if\s*\(key\s*<\s*0\s*\|\|\s*key\s*>\s*tlsdata_cnt\s*\)',
                              function['source']) or
                not re.search(r'tlsdata_values\s*\[key\]\.value\s*=\s*value\s*;',
                              function['source']) or
                len(generic['parameters']) + 2 > generic_config['max_parameters']):
            return None
        bindings = [dict(name='oda_state_values', c_type='tlsdata_value *',
                         original_type='tlsdata_value *', kind='pointer',
                         pointee='tlsdata_value', pointee_const=False, aggregate=True,
                         argument_expr='tlsdata_values', state_symbol='tlsdata_values'),
                    dict(name='oda_state_count', c_type='int *', original_type='int *',
                         kind='pointer', pointee='int', pointee_const=False,
                         argument_expr='&tlsdata_cnt',
                         state_symbol='tlsdata_cnt')]
        for binding in bindings:
            binding['index'] = len(generic['parameters'])
            generic['parameters'].append(binding)
        return dict(bindings=bindings, type_declaration=typedef.group(0))

    def bind_str_init_sentinels(function, generic):
        """Keep the two libgit2 string sentinels as real KLEE object addresses."""
        if (not generic or function['name'] != 'git_str_init' or
                not function['file'].endswith('/str.c') or
                len(generic['parameters']) + 2 > generic_config['max_parameters'] or
                not all(re.search(pattern, function['source']) for pattern in
                        (r'buf->asize\s*=\s*0\s*;', r'buf->size\s*=\s*0\s*;',
                         r'buf->ptr\s*=\s*git_str__initstr\s*;',
                         r'ENSURE_SIZE\s*\(buf,\s*initial_size\s*\)'))):
            return None
        raw = source_bytes[function['file']].decode(errors='replace')
        if not all(re.search(r'\bchar\s+' + name + r'\s*\[\s*1\s*\]\s*;', raw)
                   for name in ('git_str__initstr', 'git_str__oom')):
            return None
        bindings = []
        for name, formal in (('git_str__initstr', 'oda_initstr'),
                             ('git_str__oom', 'oda_oom')):
            binding = dict(name=formal, c_type='char *', original_type='char *',
                           kind='pointer', pointee='char', pointee_const=False,
                           argument_expr=name, state_symbol=name,
                           index=len(generic['parameters']))
            generic['parameters'].append(binding)
            bindings.append(binding)
        return dict(bindings=bindings, type_declaration='', kind='git_str_init')

    for function in functions:
        function['nonlocal_state_refs'] = nonlocal_state_refs(function)
    candidates = []
    for function in functions:
        if typed:
            if ((direct_keys is not None and function['key'] not in direct_keys) or
                    not function['reachable'] or (not direct_link and not function['relevant_reasons']) or function['protected']
                    or (not function['edges'] and generic_config is None and not direct_link) or
                    (generic_config is None and not direct_link and function['file'] in protected_files)):
                continue
            if direct_link:
                parameters = [part for part in definitions[function['key']].get('inner', [])
                              if part.get('kind') == 'ParmVarDecl']
                candidates.append(dict(key=function['key'], file=function['file'],
                    name=function['name'], signature=function['signature'],
                    body_begin=function['body_begin'], body_end=function['body_end'],
                    source=function['source'], abi='direct_link',
                    parameters=[part.get('name') for part in parameters],
                    parameter_declarations=[dict(name=part.get('name'), c_type=part['type']['qualType'],
                                     resolved_type=part['type'].get('desugaredQualType', part['type']['qualType']))
                                for part in parameters],
                    effect_inventory=effect_inventory(function, None, []),
                    original_body=source_bytes[function['file']][
                        function['body_begin']:function['body_end']].decode(errors='replace'),
                    trace_parameters=[part['name'] for part in parameters
                                      if part.get('name') and not any(
                                          token in part['type']['qualType']
                                          for token in ('[', '(', 'struct ', 'union '))],
                    relevant_reasons=function['relevant_reasons'],
                    internal_callees=function['edges'],
                    dependency_context=dependency_context(function, by_key),
                    support_sources={by_key[key]['key']: by_key[key]['source']
                                     for key in function['edges']}))
                continue
            node = definitions[function['key']]
            parameters = [part for part in node.get('inner', []) if part.get('kind') == 'ParmVarDecl']
            parameter_types = tuple(part['type']['qualType'] for part in parameters)
            generic = None
            if generic_config is not None:
                try:
                    generic = describe(node, aliases[function['file']], generic_config)
                except ValueError as exc:
                    function['generic_abi_rejection'] = str(exc)
            parser_abi = parameter_types == TYPES
            if generic_config is not None and generic is None and (
                    not parser_abi or len(parameters) > generic_config['max_parameters']):
                continue
            scalar_abi = compiled_c and parameter_types in (
                ('unsigned int', 'unsigned int *'), ('int', 'int *'))
            buffer_abi = compiled_c and parameter_types in (
                ('char *', 'size_t'), ('unsigned char *', 'size_t'),
                ('uint8_t *', 'size_t'))
            array_abi = compiled_c and parameter_types in (
                ('int *', 'size_t'), ('unsigned int *', 'size_t'),
                ('int32_t *', 'size_t'), ('uint32_t *', 'size_t'),
                ('int64_t *', 'size_t'), ('uint64_t *', 'size_t'))
            return_type = 'void' if function['signature'] == (
                'void (' + ', '.join(parameter_types) + ')') else 'int'
            if generic is None and (function['signature'] != return_type + ' (' + ', '.join(parameter_types) + ')' or
                    not (parser_abi or scalar_abi or buffer_abi or array_abi) or
                    (return_type == 'void' and not (scalar_abi or buffer_abi or array_abi)) or
                    not all(part.get('name') for part in parameters)):
                continue
            if generic is None and scalar_abi and (not safe_body(function, parameters[1]['id'], allow_nonlocal=True) or
                               not output_only_writes(function, parameters[1]['id'])):
                continue
            subtree = [by_key[key] for key in function['subtree']]
            unbound_state = []
            for member in subtree:
                if member['nonlocal_state_refs']:
                    unbound_state.append(dict(function=member['key'], kind='nonlocal_reference',
                                              symbols=member['nonlocal_state_refs']))
                if any(write['global_state'] for write in member['writes']):
                    unbound_state.append(dict(function=member['key'], kind='global_write'))
                if member['external_calls']:
                    unbound_state.append(dict(function=member['key'], kind='external_call',
                                              callees=member['external_calls']))
            str_state = bind_str_init_sentinels(function, generic)
            if (generic and any(parameter.get('aggregate') for parameter in generic['parameters'])
                    and aggregate_ownership_risk(function, unbound_state) and not str_state):
                function['generic_abi_rejection'] = (
                    'allocator-owned aggregate pointer state exceeds generic ABI v1')
                continue
            bound_state = str_state or bind_no_thread_tls_state(function, generic)
            if str_state:
                reduced = []
                for item in unbound_state:
                    if item['kind'] == 'nonlocal_reference':
                        symbols = [symbol for symbol in item['symbols']
                                   if symbol['name'] not in ('git_str__initstr', 'git_str__oom')]
                        if symbols:
                            reduced.append(dict(item, symbols=symbols))
                    else:
                        reduced.append(item)
                unbound_state = reduced
            elif bound_state:
                unbound_state = [item for item in unbound_state
                                 if item['kind'] not in ('nonlocal_reference', 'global_write')]
            if outermost_only and unbound_state:
                function['generic_abi_rejection'] = (
                    'outer summary has unbound transitive state or external effects')
                continue
            precondition = guarded_leaf_precondition(function, parameters, generic)
            if (not function['edges'] and not function['external_calls'] and
                    precondition is None and not bound_state):
                continue
            candidates.append(dict(key=function['key'], file=function['file'], name=function['name'],
                                   parameters=[part['name'] for part in parameters],
                                   parameter_types=([part['c_type'] for part in generic['parameters']]
                                                    if generic else parameter_types),
                                   return_type=generic['result']['c_type'] if generic else return_type,
                                   **({'generic_signature': generic} if generic else {}),
                                   local_type_declarations=list(dict.fromkeys(
                                       local_records[function['file']][parameter['pointee']]
                                       for parameter in generic['parameters']
                                       if parameter.get('aggregate') and
                                       parameter['pointee'] in local_records[function['file']]))
                                   + ([bound_state['type_declaration']]
                                      if bound_state and bound_state['type_declaration'] else [])
                                   if generic else [],
                                   abi='generic' if generic else 'parser' if parser_abi else
                                       'scalar_output' if scalar_abi else
                                       'byte_buffer' if buffer_abi else 'scalar_array',
                                   body_begin=function['body_begin'], source=function['source'],
                                   relevant_reasons=function['relevant_reasons'],
                                   summary_mode=('bound_explicit_state' if bound_state and not unbound_state else
                                                 'speculative_unbound_state' if unbound_state else
                                                 'bound_formals'),
                                   unbound_state=unbound_state,
                                   **({'online_precondition': precondition} if precondition else {}),
                                   **({'bound_state': [binding['state_symbol'] for binding in
                                                      bound_state['bindings']],
                                       'state_binding_kind': bound_state.get('kind', 'tlsdata_set'),
                                       'stub_name': ('oda_str_init_bound' if str_state else
                                                     'oda_tlsdata_set_bound')}
                                      if bound_state else {}),
                                   **({'allowed_ownership_calls': ['oda_online_owned_realloc',
                                                                    'oda_online_owned_free']}
                                      if str_state else {}),
                                   effect_inventory=effect_inventory(function, generic, unbound_state),
                                   active_enum_constants=active_enumerators[function['file']]
                                   if generic else [],
                                   internal_callees=function['edges'],
                                   support_sources={by_key[key]['key']: by_key[key]['source']
                                                    for key in (function['edges'] if outermost_only
                                                                else function['subtree'])
                                                    if key != function['key']}))
            continue
        signature = 'int (unsigned int, unsigned int *)' if stub else 'int (unsigned int)'
        if (not function['reachable'] or not function['relevant_reasons'] or function['protected']
                or function['static'] or (not function['edges'] if stub else not function['leaf'])
                or (function['writes'] and not stub)
                or function['signature'] != signature or function['file'] in protected_files):
            continue
        subtree = [by_key[key] for key in function['subtree']]
        if stub and (any(member['external_calls'] for member in subtree) or
                     any(member['writes'] for member in subtree if member['key'] != function['key']) or
                     any(not safe_body(member) for member in subtree if member['key'] != function['key'])):
            continue
        node = definitions[function['key']]
        parameters = [part for part in node.get('inner', []) if part.get('kind') == 'ParmVarDecl']
        if len(parameters) != (2 if stub else 1) or not parameters[0].get('name') or (
                stub and not parameters[1].get('name')):
            continue
        if not safe_body(function, parameters[1]['id'] if stub else None) or (
                not stub and any(part.get('kind') == 'CallExpr' for part in walk(node))):
            continue
        candidates.append(dict(key=function['key'], file=function['file'],
                               name=function['name'], argument=parameters[0]['name'],
                               **({'output': parameters[1]['name']} if stub else {}),
                               body_begin=function['body_begin'], source=function['source'],
                               relevant_reasons=function['relevant_reasons'],
                               **({'internal_callees': function['edges'],
                                   'proof_sources': [str(source / name) for name in names],
                                   'support_sources': {member['key']: member['source'] for member in subtree
                                                       if member['key'] != function['key']}}
                                  if stub else {})))
    bound_keys = {candidate['key'] for candidate in candidates if candidate.get('bound_state')}
    if bound_keys:
        retained = []
        for candidate in candidates:
            if (candidate.get('summary_mode') == 'speculative_unbound_state' and
                    not candidate['effect_inventory']['direct_memory_writes_truncated'] and
                    not any(write['formal_references'] for write in
                            candidate['effect_inventory']['direct_memory_writes']) and
                    bound_keys.intersection(by_key[candidate['key']]['subtree'])):
                by_key[candidate['key']]['generic_abi_rejection'] = (
                    'speculative ancestor shadowed by bound state candidate')
            else:
                retained.append(candidate)
        candidates = retained
    for index, candidate in enumerate(candidates):
        candidate['id'] = index
    target = definitions.get(target_key)
    if target:
        target_file = by_key[target_key]['file']
        layout = compiler_layout(clang, (source_cflags or {}).get(target_file, cflags))
        call_dependencies = {}
        for candidate in candidates:
            context = caller_context(functions, definitions, source_bytes, target_key, candidate['key'])
            candidate['caller_context'] = context
            candidate['intermediate_predicates'] = {
                key: candidate_predicates(definitions[key], source_bytes[by_key[key]['file']])
                for key in context['intermediate_sources']}
            for path in context['call_chains']:
                if len(path) > 1:
                    call_dependencies.setdefault(by_key[path[1]]['name'], set()).add(candidate['key'])
        selected_lines = (range(by_key[target_key]['first_line'], by_key[target_key]['last_line'] + 1)
                          if direct_link else changes.get(target_file, ()))
        goals = extract_target_goals(target, source_bytes[target_file],
                                     selected_lines, candidates, call_dependencies)
        memory = (extract_field_relations(functions, definitions, source_bytes, target_key)
                  if direct_link else {'by_candidate': {}, 'unresolved': []})
        for candidate in candidates:
            candidate['target_goals'] = goals.get(candidate['key'], [])
            candidate['target_goal_scope'] = ('whole_target_function' if direct_link else 'changed_lines')
            candidate['memory_relations'] = memory['by_candidate'].get(candidate['key'], [])
            candidate['memory_relation_gaps'] = [item for item in memory['unresolved']
                if item.get('function') == candidate['key'] or item.get('callee') == candidate['key']]
            for relation in candidate['memory_relations']:
                directions = []
                for outcome in relation.get('outcomes', ('true','false')):
                    requirement = dict(candidate=candidate['key'], kind='parameter_write',
                        formal=relation['formal'], expression=relation['object_path'],
                        required_operator='makes_' + outcome, value=relation['target_condition'],
                        evidence='possible_field_write; not a proved input inverse')
                    directions.append(dict(required_outcome=outcome, alternatives=[dict(
                        output_requirements=[requirement], other_conditions=[], unresolved=[])]))
                candidate['target_goals'].append(dict(condition=relation['target_condition'],
                    line=relation['target_line'], condition_offset=relation['target_offset'],
                    required_outcome='either', changed_lines=[], selection_scope='whole_target_function',
                    evidence='AST_field_provenance_not_reachability_proof',
                    output_requirements=[], path_conditions=relation['target_prefix'],
                    path_predicate_cases=[], modeling_outcome_cases=directions,
                    predicate_outcome_cases=directions, memory_relation=relation))
            candidate['target_file'] = target_file
            candidate['target_source'] = by_key[target_key]['source']
            target_lines = source_bytes[target_file].decode(errors='replace').splitlines()
            candidate['target_predicate'] = '\n'.join(
                f'{line}: {target_lines[line - 1]}' for line in sorted(changes.get(target_file, ()))
                if 0 < line <= len(target_lines))
            # Keep the exact active AST semantics (including overflow macro expansion).
            candidate['target_relation_analysis'] = extract_relations(
                target, source_bytes[target_file], candidate, layout,
                enumerators=enumerator_values[target_file])
            candidate['candidate_predicates'] = candidate_predicates(
                definitions[candidate['key']], source_bytes[candidate['file']])
    return functions, candidates


def instrument(source, names, candidates, destination, state_aware=False, expression=False,
               stub=False, typed=False, compiled_c=False):
    destination.mkdir(parents=True)
    for name in names:
        original = (source / name).read_bytes()
        edits = []
        for candidate in candidates:
            if candidate['file'] != name:
                continue
            if candidate.get('abi') == 'generic':
                body = instrument_body(candidate)
                if candidate.get('measurement_gate'):
                    body = (b'\n#ifdef ODA_POLICY\nextern int oda_harness_measure_active;\n'
                            b'if (oda_harness_measure_active) {\n#endif\n' + body +
                            b'\n#ifdef ODA_POLICY\n}\n#endif\n')
                edits.append((candidate['body_begin'] + 1, body))
                continue
            if typed:
                if candidate['abi'] == 'scalar_output':
                    argument, result = candidate['parameters']
                    signed = candidate['parameter_types'] == ('int', 'int *')
                    trigger = f'oda_online_scalar_stub_state({candidate["id"]}u, (unsigned){argument})'
                    output = f'(unsigned *){result}' if signed else result
                    evaluator = (f'oda_online_compiled_scalar_stub(oda_slot - 1u, '
                                 f'(unsigned){argument}, {output}, &oda_valid)')
                elif candidate['abi'] in ('byte_buffer', 'scalar_array'):
                    buffer, length = candidate['parameters']
                    trigger = (f'({length} <= 64u / sizeof(*{buffer}) ? '
                               f'oda_online_typed_stub_state({candidate["id"]}u, '
                               f'(const char *){buffer}, {length}, '
                               f'-(int)sizeof(*{buffer})) : 0u)')
                    evaluator = (f'oda_online_compiled_stub(oda_slot - 1u, (int64_t *)0, '
                                 f'(const char *){buffer}, {length}, (const char **)0, 0, '
                                 '&oda_valid)')
                else:
                    result, argument, length, endptr, base = candidate['parameters']
                    trigger = (f'oda_online_typed_stub_state({candidate["id"]}u, '
                               f'{argument}, {length}, {base})')
                    evaluator_name = ('oda_online_compiled_stub' if compiled_c else
                                      'oda_online_typed_stub_eval')
                    evaluator = (f'{evaluator_name}(oda_slot - 1u, {result}, {argument}, '
                                 f'{length}, {endptr}, {base}, &oda_valid)')
                body = (f'\n#ifdef ODA_POLICY\n{{\nunsigned oda_slot = {trigger};\n'
                        'if (oda_slot) {\n    int oda_valid;\n'
                        f'    int oda_return = {evaluator};\n'
                        '    if (oda_valid) {\n'
                        f'        oda_online_stub_used({candidate["id"]}u);\n'
                        f'        return{"" if candidate.get("return_type") == "void" else " oda_return"};\n'
                        '    }\n}\n}\n#endif\n').encode()
            elif stub:
                argument = candidate['argument']
                body = (f'\n#ifdef ODA_POLICY\n'
                        f'if (oda_online_stub_state({candidate["id"]}u, {argument})) {{\n'
                        '    int oda_valid;\n'
                        f'    int oda_result = oda_online_stub_eval({candidate["id"]}u, {argument}, '
                        f'{candidate["output"]}, &oda_valid);\n'
                        '    if (oda_valid) return oda_result;\n'
                        '}\n#endif\n').encode()
            elif expression:
                argument = candidate['argument']
                body = (f'\n#ifdef ODA_POLICY\n'
                        f'uint64_t oda_range = oda_online_program_state({candidate["id"]}u, {argument});\n'
                        'if (oda_range != UINT64_MAX && '
                        f'{argument} >= (uint32_t)oda_range && {argument} < (uint32_t)(oda_range >> 32)) {{\n'
                        '    int oda_valid;\n'
                        f'    uint32_t oda_result = oda_online_eval({candidate["id"]}u, {argument}, &oda_valid);\n'
                        '    if (oda_valid) return (int)oda_result;\n'
                        '}\n#endif\n').encode()
            else:
                argument = candidate['argument']
                hook = (f'oda_online_mask_state({candidate["id"]}u, {argument})'
                        if state_aware else f'oda_online_mask({candidate["id"]}u)')
                body = (f'\n#ifdef ODA_POLICY\nif ({argument} < 16u) {{\n'
                        f'    uint64_t oda_mask = {hook};\n'
                        '    if (oda_mask != UINT64_MAX)\n'
                        f'        return (int)((oda_mask >> ({argument} * 4u)) & 15u);\n'
                        '}\n#endif\n').encode()
            if candidate.get('measurement_gate'):
                body = (b'\n#ifdef ODA_POLICY\nextern int oda_harness_measure_active;\n'
                        b'if (oda_harness_measure_active) {\n#endif\n' + body +
                        b'\n#ifdef ODA_POLICY\n}\n#endif\n')
            edits.append((candidate['body_begin'] + 1, body))
        for offset, body in sorted(edits, reverse=True):
            original = original[:offset] + body + original[offset:]
        if edits:
            declaration = (b'#include "typed_stub_runtime.h"\n' if typed else
                           b'#include "stub_runtime.h"\n' if stub else
                           b'#include "expression_runtime.h"\n' if expression else
                           b'extern uint64_t oda_online_mask_state(unsigned site, unsigned input);\n'
                           if state_aware else b'extern uint64_t oda_online_mask(unsigned site);\n')
            original = b'#ifdef ODA_POLICY\n#include <stdint.h>\n' + declaration + b'#endif\n' + original
            if any(candidate['file'] == name and
                   candidate.get('state_binding_kind') == 'git_str_init'
                   for candidate in candidates):
                original += (b'\n#ifdef ODA_POLICY\n'
                             b'void *oda_online_owned_realloc(void *ptr, size_t size) '
                             b'{ return git__realloc(ptr, size); }\n'
                             b'void oda_online_owned_free(void *ptr) '
                             b'{ git__free(ptr); }\n'
                             b'#endif\n')
        output = destination / name
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(original)


def reference_driver(candidates, destination):
    lines = ['#include <stdio.h>', '#include <stdlib.h>']
    lines.extend(f'int {candidate["name"]}(unsigned);' for candidate in candidates)
    lines.extend(['int main(int argc, char **argv)', '{',
                  '    if (argc != 2 && argc != 4) return 2;', '    int site = atoi(argv[1]);',
                  '    unsigned first = argc == 4 ? (unsigned)strtoul(argv[2], 0, 10) : 0;',
                  '    unsigned last = argc == 4 ? (unsigned)strtoul(argv[3], 0, 10) : 16;',
                  '    if (last < first || last - first > 4096u) return 2;',
                  '    for (unsigned input = first; input < last; ++input) {',
                  '        int value;', '        switch (site) {'])
    lines.extend(f'        case {candidate["id"]}: value = {candidate["name"]}(input); break;'
                 for candidate in candidates)
    lines.extend(['        default: return 2;', '        }', '        printf("%d\\n", value);',
                  '    }', '    return 0;', '}'])
    destination.write_text('\n'.join(lines) + '\n', encoding='utf-8')
