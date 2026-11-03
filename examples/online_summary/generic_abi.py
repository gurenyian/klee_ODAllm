"""Describe and adapt primitive C signatures without enumerating tuples."""

import re
import subprocess


DEFAULT_CONFIG = dict(max_parameters=16, max_pointer_bytes=512, max_total_bytes=2048)
INTEGER_TYPES = {'_Bool', 'char', 'signed char', 'unsigned char', 'short',
                 'unsigned short', 'int', 'unsigned int', 'long', 'unsigned long',
                 'long long', 'unsigned long long'}


def configuration(value=None):
    if value is not None and not isinstance(value, dict):
        raise ValueError('Generic ABI configuration must be an object')
    result = dict(DEFAULT_CONFIG)
    unknown = set(value or {}) - result.keys()
    if unknown:
        raise ValueError('Unknown generic ABI options: ' + ', '.join(sorted(unknown)))
    result.update(value or {})
    for name, maximum in (('max_parameters', 32), ('max_pointer_bytes', 4096),
                          ('max_total_bytes', 16384)):
        if type(result[name]) is not int or not 1 <= result[name] <= maximum:
            raise ValueError(f'{name} must be an integer between 1 and {maximum}')
    return result


def primitive_type(spelling, aliases):
    original_spelling = spelling
    for _ in range(32):
        expanded = re.sub(r'\b[A-Za-z_]\w*\b',
                          lambda match: aliases.get(match[0], match[0]), spelling)
        if expanded == spelling:
            break
        spelling = expanded
    if re.search(r'\b(volatile|_Atomic)\b|[()[\],]', spelling):
        raise ValueError('unsupported atomic, volatile, array or function type: ' + spelling)
    depth = spelling.count('*')
    if depth > 1:
        raise ValueError('nested pointer context is not supported by generic ABI v1')
    parts = spelling.split('*')
    pointee_const = 'const' in parts[0].split()
    base = ' '.join(word for word in parts[0].split() if word not in ('const', 'restrict'))
    for original, replacement in (('unsigned long long int', 'unsigned long long'),
                                  ('long long int', 'long long'), ('unsigned long int', 'unsigned long'),
                                  ('long int', 'long'), ('unsigned short int', 'unsigned short'),
                                  ('short int', 'short'), ('signed int', 'int')):
        if base == original:
            base = replacement
    aggregate = base not in INTEGER_TYPES and base != 'void'
    if aggregate and not depth:
        raise ValueError('aggregate value ABI is not supported: ' + base)
    if aggregate and not (base.startswith(('struct ', 'union ', 'enum ')) or
                          base in aliases or original_spelling.split('*', 1)[0].strip() in aliases):
        raise ValueError('unresolved pointer type: ' + base)
    if depth:
        if any(word not in ('const', 'restrict') for word in parts[1].split()):
            raise ValueError('unsupported pointer qualifier: ' + spelling)
        return dict(c_type=(original_spelling.strip() if aggregate else
                            ('const ' if pointee_const else '') + base + ' *'),
                    kind='pointer', pointee=base, pointee_const=pointee_const,
                    **({'aggregate': True} if aggregate else {}))
    return dict(c_type=base, kind='void' if base == 'void' else 'integer')


def describe(node, aliases, config=None):
    config = configuration(config)
    signature = node['type']['qualType']
    if not re.fullmatch(r'[^()]+\([^()]*\)', signature):
        raise ValueError('complex function declarator is not supported')
    if node.get('variadic') or '...' in signature:
        raise ValueError('variadic ABI is not supported')
    if '__attribute__' in signature or any(part.get('kind') in
            ('MSABIAttr', 'SysVABIAttr', 'StdCallAttr', 'FastCallAttr', 'VectorCallAttr')
            for part in node.get('inner', [])):
        raise ValueError('non-default calling convention is not supported')
    result = primitive_type(signature.split('(', 1)[0].strip(), aliases)
    if result['kind'] == 'pointer':
        raise ValueError('pointer returns are not supported by generic ABI v1')
    parameters = []
    for part in node.get('inner', []):
        if part.get('kind') != 'ParmVarDecl':
            continue
        if not part.get('name'):
            raise ValueError('unnamed formal parameter')
        type_info = part['type']
        if any(re.search(r'\b(?:va_list|__builtin_va_list|__gnuc_va_list|__va_list_tag)\b',
                         type_info.get(key, '')) for key in ('qualType', 'desugaredQualType')):
            raise ValueError('va_list state cannot be bound as an ordinary pointer')
        parameter = primitive_type(type_info.get('desugaredQualType', type_info['qualType']), aliases)
        if parameter['kind'] == 'void':
            raise ValueError('void formal parameter')
        parameter.update(name=part['name'], original_type=type_info['qualType'], index=len(parameters))
        parameters.append(parameter)
    if len(parameters) > config['max_parameters']:
        raise ValueError('generic ABI parameter budget exceeded')
    return dict(version=1, result=result, parameters=parameters, limits=config,
                memory_scope='direct_pointees_only_not_transitive_state')


def declaration(candidate, name=None):
    parameters = ', '.join(parameter['c_type'] + ' ' + parameter['name']
                           for parameter in candidate['generic_signature']['parameters']) or 'void'
    return candidate['return_type'] + ' ' + (name or candidate['name']) + '(' + parameters + ')'


def instrument_body(candidate):
    site = candidate['id']
    signature = candidate['generic_signature']
    parameters = signature['parameters']
    types = [parameter['c_type'] for parameter in parameters]
    values = [parameter['name'] for parameter in parameters]
    context_name = f'oda_online_generic_context_{site}'
    apply_name = f'oda_online_generic_apply_{site}'
    prefix = f'oda_generic_{site}_'
    while prefix in candidate['source']:
        prefix += '_'
    limit = signature['limits']
    context_types = ', '.join(['unsigned', 'unsigned', *types])
    apply_types = ', '.join(['unsigned', *types, 'int *'])
    context_arguments = ', '.join([str(limit['max_pointer_bytes']) + 'u',
                                   str(limit['max_total_bytes']) + 'u', *values])
    apply_arguments = ', '.join([prefix + 'slot - 1u', *values, '&' + prefix + 'valid'])
    invocation = f'{apply_name}({apply_arguments});'
    if candidate['return_type'] != 'void':
        invocation = f'{candidate["return_type"]} {prefix}result = ' + invocation
    return_value = '' if candidate['return_type'] == 'void' else ' ' + prefix + 'result'
    return (f'\n#ifdef ODA_POLICY\n{{\n'
            f'extern unsigned long long {context_name}({context_types});\n'
            f'extern {candidate["return_type"]} {apply_name}({apply_types});\n'
            'extern unsigned oda_online_generic_request(unsigned, unsigned long long);\n'
            f'unsigned long long {prefix}sequence = {context_name}({context_arguments});\n'
            f'unsigned {prefix}slot = oda_online_generic_request({site}u, {prefix}sequence);\n'
            f'if ({prefix}slot) {{\nint {prefix}valid = 0;\n{invocation}\n'
            f'if ({prefix}valid) {{\noda_online_stub_used({site}u);\nreturn{return_value};\n}}\n'
            '}\n}\n#endif\n').encode()


def validate_context(context, candidate):
    if 'generic_abi_version: 1\n' not in context or 'input_binding: generic_arguments\n' not in context:
        raise ValueError('KLEE did not export a generic ABI v1 context')
    if 'binding_complete: true\n' not in context:
        raise ValueError('Generic pointer context is unresolved or exceeds export limits')
    parameters = candidate['generic_signature']['parameters']
    count = re.search(r'^argument_count: (\d+)$', context, re.M)
    if not count or int(count[1]) != len(parameters):
        raise ValueError('Generic context argument count mismatch')
    for parameter in parameters:
        prefix = f'argument[{parameter["index"]}]'
        if not re.search(r'^' + re.escape(prefix) + r'\.expr: .+$', context, re.M):
            raise ValueError('Missing generic argument expression: ' + prefix)
        if parameter['kind'] == 'pointer' and not re.search(
                r'^' + re.escape(prefix) + r'\.binding: (object|null)$', context, re.M):
            raise ValueError('Missing generic pointer object binding: ' + prefix)
    if any(parameter.get('aggregate') for parameter in parameters) and not re.search(
            r'^nested_pointer_capture_complete: (true|false)$', context, re.M):
        raise ValueError('KLEE runtime does not export aggregate nested-state status')


def prompt_rules(candidate):
    aggregate = any(parameter.get('aggregate') for parameter in
                    candidate['generic_signature']['parameters'])
    return ('Return only one C definition with this ABI-compatible signature:\n' +
            declaration(candidate) + '\nUse the supplied canonical types; standard integer typedefs '
            'and the original project headers are available. Preserve the original return value and conditional writes through ALL '
            'pointer parameters. A void function returns no value. The runtime passes the original '
            'KLEE expressions and pointers, not copies. Equal object IDs denote aliases; offsets '
            'are within the same object. For aggregate parameters, field paths identify pointer '
            'fields and any bounded objects resolved from them. A false '
            'nested_pointer_capture_complete means some detected pointer fields or bytes '
            'remain unknown; never infer their contents. A true value only covers '
            'LLVM-visible fields, not external library state or semantic equivalence. '
            'The dump is not a proof of initialization, permissions or semantic '
            'equivalence. Respect the original read/write contract; do not invent pointer lengths '
            'or a terminating NUL. Keep unchanged outputs unchanged on paths that do not write. '
            + ('Structure fields can be read or written through their original pointer; their '
               'nested pointer targets are bound only where field paths show captured bytes; '
               'external library state is not bound by this dump. '
               'Use the supplied project type declarations and do not invent their contents. '
               if aggregate else '') +
            ('If the original calls an external library, summarize its effects on the '
             'changed predicate and parameter-visible memory with C expressions and branches. '
             'Do not call the external library or copy its full algorithm. This is a '
             'speculative exploration stub; original-code replay filters generated inputs. '
             if any(item.get('kind') == 'external_call' for item in
                    candidate.get('unbound_state', [])) else '') +
            'Return one self-contained C function with ordinary control flow and initialized '
            'locals. Do not call other C functions or use globals, extra definitions, or '
            'dynamic allocation. Local stack variables and arithmetic overflow checks are '
            'allowed. Do not use C string literals or static local arrays; Clang emits LLVM '
            'globals for them. Compare needed text one byte at a time. Express all required '
            'parameter-visible effects directly in this '
            'function. Do not replace the changed target.\n')


def require_runtime(klee):
    result = subprocess.run([str(klee), '--help'], text=True, capture_output=True,
                            timeout=15, check=True)
    if '--oda-online-generic-abi' not in result.stdout:
        raise ValueError('KLEE lacks generic ABI v1; rebuild with the updated online-C patch')
