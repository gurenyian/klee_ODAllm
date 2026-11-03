"""Discover and instrument supported internal dependencies without naming them."""
import json
import subprocess

from oda_commit import analyze_graph, extract_functions, walk
from examples.online_summary.target_goals import caller_context, extract_target_goals
from examples.online_summary.typed_stub import TYPES
from examples.online_summary.generic_abi import configuration, describe, instrument_body


def discover(source, names, target_key, changes, clang='clang-13',
             shared_changes=(), protected_files=(), stub=False, typed=False, cflags=(),
             compiled_c=False, source_cflags=None, generic_config=None):
    if stub and typed:
        raise ValueError('Select one stub ABI')
    functions = []
    definitions = {}
    global_declarations = {}
    source_bytes = {}
    aliases = {}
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
        aliases[name] = {part['name']: part['type'].get('desugaredQualType', part['type']['qualType'])
                         for part in tree.get('inner', []) if part.get('kind') == 'TypedefDecl'}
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
    functions = analyze_graph(functions, target_key, changes, shared_changes)
    by_key = {function['key']: function for function in functions}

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

    for function in functions:
        function['nonlocal_state_refs'] = nonlocal_state_refs(function)
    candidates = []
    for function in functions:
        if typed:
            if (not function['reachable'] or not function['relevant_reasons'] or function['protected']
                    or (not function['edges'] and not (generic_config is not None and
                                                       function['external_calls'])) or
                    (generic_config is None and function['file'] in protected_files)):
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
            candidates.append(dict(key=function['key'], file=function['file'], name=function['name'],
                                   parameters=[part['name'] for part in parameters],
                                   parameter_types=([part['c_type'] for part in generic['parameters']]
                                                    if generic else parameter_types),
                                   return_type=generic['result']['c_type'] if generic else return_type,
                                   **({'generic_signature': generic} if generic else {}),
                                   abi='generic' if generic else 'parser' if parser_abi else
                                       'scalar_output' if scalar_abi else
                                       'byte_buffer' if buffer_abi else 'scalar_array',
                                   body_begin=function['body_begin'], source=function['source'],
                                   relevant_reasons=function['relevant_reasons'],
                                   summary_mode='speculative_unbound_state' if unbound_state else 'bound_formals',
                                   unbound_state=unbound_state,
                                   internal_callees=function['edges'],
                                   support_sources={member['key']: member['source'] for member in subtree
                                                    if member['key'] != function['key']}))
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
    for index, candidate in enumerate(candidates):
        candidate['id'] = index
    target = definitions.get(target_key)
    if target:
        target_file = by_key[target_key]['file']
        call_dependencies = {}
        for candidate in candidates:
            context = caller_context(functions, definitions, source_bytes, target_key, candidate['key'])
            candidate['caller_context'] = context
            for path in context['call_chains']:
                if len(path) > 1:
                    call_dependencies.setdefault(by_key[path[1]]['name'], set()).add(candidate['key'])
        goals = extract_target_goals(target, source_bytes[target_file],
                                     changes.get(target_file, ()), candidates, call_dependencies)
        for candidate in candidates:
            candidate['target_goals'] = goals.get(candidate['key'], [])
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
                edits.append((candidate['body_begin'] + 1, instrument_body(candidate)))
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
