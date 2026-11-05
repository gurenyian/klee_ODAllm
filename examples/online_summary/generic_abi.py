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
    if base == 'bool':
        base = '_Bool'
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
    variadic = bool(node.get('variadic') or '...' in signature)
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
            if type_info.get('desugaredQualType') != 'struct __va_list_tag *':
                raise ValueError('unsupported va_list state layout')
            parameter = dict(c_type='va_list', kind='pointer',
                             pointee='struct __va_list_tag', pointee_const=False,
                             aggregate=True, va_list_state=True)
        else:
            parameter = primitive_type(type_info.get('desugaredQualType', type_info['qualType']), aliases)
        if parameter['kind'] == 'void':
            raise ValueError('void formal parameter')
        parameter.update(name=part['name'], original_type=type_info['qualType'], index=len(parameters))
        parameters.append(parameter)
    if variadic:
        if not parameters:
            raise ValueError('variadic ABI needs a named last fixed parameter')
        parameters.append(dict(c_type='va_list', kind='pointer',
                               pointee='struct __va_list_tag', pointee_const=False,
                               aggregate=True, va_list_state=True, variadic_pack=True,
                               name='oda_varargs', original_type='va_list',
                               index=len(parameters)))
    if len(parameters) > config['max_parameters']:
        raise ValueError('generic ABI parameter budget exceeded')
    return dict(version=1, result=result, parameters=parameters, limits=config,
                variadic=variadic,
                memory_scope='direct_pointees_only_not_transitive_state')


def declaration(candidate, name=None):
    parameters = ', '.join(parameter['c_type'] + ' ' + parameter['name']
                           for parameter in candidate['generic_signature']['parameters']) or 'void'
    return candidate['return_type'] + ' ' + (name or candidate.get('stub_name', candidate['name'])) + '(' + parameters + ')'


def instrument_body(candidate):
    site = candidate['id']
    signature = candidate['generic_signature']
    parameters = signature['parameters']
    types = [parameter['c_type'] for parameter in parameters]
    values = [parameter.get('argument_expr', parameter['name']) for parameter in parameters]
    context_name = f'oda_online_generic_context_{site}'
    apply_name = f'oda_online_generic_apply_{site}'
    prefix = f'oda_generic_{site}_'
    while prefix in candidate['source']:
        prefix += '_'
    if signature.get('variadic'):
        values[-1] = prefix + 'varargs'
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
    precondition = candidate.get('online_precondition')
    guard_open = f'if ({precondition}) {{\n' if precondition else ''
    guard_close = '}\n' if precondition else ''
    va_start = (f'va_list {prefix}varargs;\n'
                f'va_start({prefix}varargs, {parameters[-2]["name"]});\n'
                if signature.get('variadic') else '')
    va_end = f'va_end({prefix}varargs);\n' if signature.get('variadic') else ''
    return (f'\n#ifdef ODA_POLICY\n{{\n'
            f'extern unsigned long long {context_name}({context_types});\n'
            f'extern {candidate["return_type"]} {apply_name}({apply_types});\n'
            'extern unsigned oda_online_generic_request(unsigned, unsigned long long);\n'
            f'{guard_open}'
            f'{va_start}'
            f'unsigned long long {prefix}sequence = {context_name}({context_arguments});\n'
            f'unsigned {prefix}slot = oda_online_generic_request({site}u, {prefix}sequence);\n'
            f'if ({prefix}slot) {{\nint {prefix}valid = 0;\n{invocation}\n'
            f'if ({prefix}valid) {{\n{va_end}oda_online_stub_used({site}u);\nreturn{return_value};\n}}\n'
            f'}}\n{va_end}{guard_close}}}\n#endif\n').encode()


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
        if parameter.get('state_symbol') and not all(re.search(
                r'^' + re.escape(prefix) + r'\.' + field + r': ' + value + r'$',
                context, re.M) for field, value in
                (('binding', 'object'), ('offset', '0'), ('readonly', '0'))):
            raise ValueError('Mutable hidden state is not bound: ' + parameter['state_symbol'])
        if parameter.get('state_symbol') and not re.search(
                r'^' + re.escape(prefix) + r'\.remaining: [1-9]\d*$', context, re.M):
            raise ValueError('Hidden state has no captured storage: ' + parameter['state_symbol'])
        if parameter.get('va_list_state'):
            if not all(re.search(r'^' + re.escape(prefix) + r'\.' + field + r': ' + value + r'$',
                                 context, re.M) for field, value in
                       (('binding', 'object'), ('offset', '0'), ('readonly', '0'))):
                raise ValueError('va_list cursor is not bound to writable storage')
            remaining = re.search(r'^' + re.escape(prefix) + r'\.remaining: (\d+)$',
                                  context, re.M)
            if not remaining or int(remaining[1]) < 24:
                raise ValueError('va_list cursor storage is incomplete')
            fields = [re.search(r'^' + re.escape(prefix) + r'\.field\[' + str(index) +
                                r'\]\.binding: (object|null)$', context, re.M)
                      for index in (2, 3)]
            if not all(fields) or not any(field[1] == 'object' for field in fields):
                raise ValueError('va_list argument storage is unresolved')
    if any(parameter.get('aggregate') for parameter in parameters) and not re.search(
            r'^nested_pointer_capture_complete: (true|false)$', context, re.M):
        raise ValueError('KLEE runtime does not export aggregate nested-state status')
    if any(parameter.get('va_list_state') for parameter in parameters) and not re.search(
            r'^nested_pointer_capture_complete: true$', context, re.M):
        raise ValueError('va_list nested argument storage is incomplete')


def prompt_rules(candidate):
    aggregate = any(parameter.get('aggregate') for parameter in
                    candidate['generic_signature']['parameters'])
    variadic = candidate['generic_signature'].get('variadic')
    has_va_list = any(parameter.get('va_list_state') for parameter in
                      candidate['generic_signature']['parameters'])
    ownership_calls = candidate.get('allowed_ownership_calls', ())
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
            ('For external calls other than the explicitly allowed allocator wrappers, '
             'summarize only effects on the changed predicate and parameter-visible memory '
             'with C expressions and branches. Do not call those other functions. This is '
             'a speculative exploration stub; original-code replay filters generated inputs. '
             if ownership_calls and any(item.get('kind') == 'external_call' for item in
                                        candidate.get('unbound_state', [])) else
             'If the original calls an external library, summarize its effects on the '
             'changed predicate and parameter-visible memory with C expressions and branches. '
             'Do not call the external library or copy its full algorithm. This is a '
             'speculative exploration stub; original-code replay filters generated inputs. '
             if any(item.get('kind') == 'external_call' for item in
                    candidate.get('unbound_state', [])) else '') +
            ('A SysV x86_64 va_list cursor and its bounded argument storage are bound '
             'from this exact KLEE state. Use va_arg only with types justified by '
             'the original format or source. Preserve whether the original copies '
             'or consumes the cursor; do not guess missing argument types. '
             if has_va_list else '') +
            ('The final oda_varargs parameter contains this invocation\'s extra '
             'arguments. The original variadic function still receives its real '
             'arguments; this adapter only passes their va_list cursor to the stub. '
             if variadic else '') +
            'Return one self-contained C function with ordinary control flow and initialized '
            'locals. Do not use globals or extra definitions. '
            + ('Only these allocation functions may be called: ' +
               ', '.join(ownership_calls) + '. Their real KLEE implementations must create, '
               'resize or free memory; write the returned pointer only after successful '
               'allocation and preserve which pointer remains owned. Never mark a static '
               'sentinel or borrowed pointer as allocated. No other calls are allowed. '
               if ownership_calls else
               'Do not call other C functions or use dynamic allocation. ') +
            'Local stack variables and arithmetic overflow checks are '
            'allowed. Avoid min/max loop bounds that compile to unsupported LLVM intrinsics. '
            'Do not use C string literals or static local arrays; Clang emits LLVM '
            'globals for them. Compare needed text one byte at a time. Express all required '
            'parameter-visible effects directly in this '
            'function. Do not replace the changed target.\n')


def require_runtime(klee):
    result = subprocess.run([str(klee), '--help'], text=True, capture_output=True,
                            timeout=15, check=True)
    if '--oda-online-generic-abi' not in result.stdout:
        raise ValueError('KLEE lacks generic ABI v1; rebuild with the updated online-C patch')
