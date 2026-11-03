"""Compile a bounded C parser stub into the in-KLEE symbolic bytecode VM."""

import json
import os
import subprocess


OPERATORS = {'+': 20, '-': 21, '*': 22, '/': 23, '%': 24,
             '==': 25, '!=': 26, '<': 27, '<=': 28, '>': 29, '>=': 30}
UNARY = {'!': 13, '-': 14, '~': 15}
ROLES = ('result', 'nptr', 'nptr_len', 'endptr', 'base')
TYPES = ('int64_t *', 'const char *', 'size_t', 'const char **', 'int')


def token(opcode, immediate=0):
    return opcode << 32 | immediate


def compile_typed_stub(source, name, parameters):
    if len(parameters) != len(ROLES) or len(set(parameters)) != len(ROLES):
        raise ValueError('Invalid typed parser parameter mapping')
    roles = dict(zip(ROLES, parameters))
    parsed = subprocess.run([os.environ.get('ODA_CLANG', 'clang-13'), '-x', 'c', '-std=c11',
                             '-Xclang', '-ast-dump=json', '-fsyntax-only', '-'],
                            input='#include <stdint.h>\n#include <stddef.h>\n' + source,
                            text=True, capture_output=True, check=True, timeout=10)
    tree = json.loads(parsed.stdout)
    functions = [node for node in tree.get('inner', []) if node.get('kind') == 'FunctionDecl'
                 and any(child.get('kind') == 'CompoundStmt' for child in node.get('inner', []))]
    if len(functions) != 1 or functions[0]['name'] != name:
        raise ValueError('Stub must define exactly the selected parser')
    function = functions[0]
    if function['type']['qualType'] != 'int (' + ', '.join(TYPES) + ')':
        raise ValueError('Unsupported parser ABI')
    parameters = [node for node in function['inner'] if node['kind'] == 'ParmVarDecl']
    if [node.get('name') for node in parameters] != list(roles.values()):
        raise ValueError('Stub parameter names must match the parser ABI')
    if [node['type']['qualType'] for node in parameters] != list(TYPES):
        raise ValueError('Unsupported parser ABI')
    program = []
    locals_by_name = {}
    loop_exits = []

    def emit(opcode, immediate=0):
        program.append(token(opcode, immediate))
        if len(program) > 512:
            raise ValueError('Stub exceeds 512 VM words')
        return len(program) - 1

    def literal(value):
        emit(2)
        program.append(value & 0xffffffffffffffff)
        if len(program) > 512:
            raise ValueError('Stub exceeds 512 VM words')

    def patch(index, destination):
        program[index] = token(program[index] >> 32, destination)

    def unwrap(node):
        while node['kind'] in ('ImplicitCastExpr', 'ParenExpr', 'CStyleCastExpr', 'ConstantExpr'):
            node = node['inner'][0]
        return node

    def reference(node):
        node = unwrap(node)
        if node['kind'] != 'DeclRefExpr':
            return None
        return node['referencedDecl'].get('name')

    def expression(node):
        node = unwrap(node)
        kind = node['kind']
        if kind in ('IntegerLiteral', 'CharacterLiteral'):
            literal(int(node['value']))
        elif kind == 'DeclRefExpr':
            name = reference(node)
            if name in locals_by_name:
                emit(3, locals_by_name[name])
            elif name == roles['nptr_len']:
                emit(1)
            elif name == roles['base']:
                emit(4)
            elif name == roles['endptr']:
                emit(5)
            else:
                raise ValueError('Unsupported parameter reference: ' + str(name))
        elif kind == 'ArraySubscriptExpr':
            base, index = node['inner']
            if reference(base) != roles['nptr']:
                raise ValueError('Only nptr[index] reads are supported')
            expression(index)
            emit(7)
        elif kind == 'UnaryOperator' and node['opcode'] in UNARY:
            expression(node['inner'][0])
            emit(UNARY[node['opcode']])
        elif kind == 'BinaryOperator' and node['opcode'] in ('&&', '||'):
            left, right = node['inner']
            if node['opcode'] == '&&':
                expression(left)
                first_false = emit(11)
                expression(right)
                second_false = emit(11)
                literal(1)
                skip_false = emit(12)
                patch(first_false, len(program))
                patch(second_false, len(program))
                literal(0)
                patch(skip_false, len(program))
            else:
                expression(left)
                evaluate_right = emit(11)
                literal(1)
                first_end = emit(12)
                patch(evaluate_right, len(program))
                expression(right)
                second_false = emit(11)
                literal(1)
                second_end = emit(12)
                patch(second_false, len(program))
                literal(0)
                patch(first_end, len(program))
                patch(second_end, len(program))
        elif kind == 'BinaryOperator' and node['opcode'] in OPERATORS:
            expression(node['inner'][0])
            expression(node['inner'][1])
            emit(OPERATORS[node['opcode']])
        else:
            raise ValueError('Unsupported expression: ' + kind)

    def statement(node):
        kind = node['kind']
        if kind == 'CompoundStmt':
            for child in node.get('inner', []):
                statement(child)
        elif kind == 'DeclStmt':
            for declaration in node['inner']:
                if declaration['kind'] != 'VarDecl' or not declaration.get('inner'):
                    raise ValueError('Every local must have an initializer')
                name = declaration.get('name')
                if not name or name in locals_by_name or len(locals_by_name) >= 32:
                    raise ValueError('Duplicate or excess local')
                slot = len(locals_by_name)
                locals_by_name[name] = slot
                expression(declaration['inner'][-1])
                emit(6, slot)
        elif kind == 'IfStmt':
            children = node['inner']
            if len(children) not in (2, 3):
                raise ValueError('Unsupported if statement')
            expression(children[0])
            false_jump = emit(11)
            statement(children[1])
            if len(children) == 3:
                end_jump = emit(12)
                patch(false_jump, len(program))
                statement(children[2])
                patch(end_jump, len(program))
            else:
                patch(false_jump, len(program))
        elif kind == 'WhileStmt':
            head = len(program)
            expression(node['inner'][0])
            exit_jump = emit(11)
            loop_exits.append([])
            statement(node['inner'][1])
            emit(12, head)
            patch(exit_jump, len(program))
            for jump in loop_exits.pop():
                patch(jump, len(program))
        elif kind == 'BreakStmt' and loop_exits:
            loop_exits[-1].append(emit(12))
        elif kind == 'BinaryOperator' and node['opcode'] == '=':
            left = unwrap(node['inner'][0])
            right = node['inner'][1]
            if left['kind'] == 'DeclRefExpr' and reference(left) in locals_by_name:
                expression(right)
                emit(6, locals_by_name[reference(left)])
            elif left['kind'] == 'UnaryOperator' and left['opcode'] == '*':
                pointer = reference(left['inner'][0])
                if pointer == roles['result']:
                    expression(right)
                    emit(8)
                elif pointer == roles['endptr']:
                    offset = unwrap(right)
                    if (offset['kind'] != 'BinaryOperator' or offset['opcode'] != '+' or
                            reference(offset['inner'][0]) != roles['nptr']):
                        raise ValueError('Only *endptr = nptr + offset is supported')
                    expression(offset['inner'][1])
                    emit(9)
                else:
                    raise ValueError('Unsupported pointer write')
            else:
                raise ValueError('Unsupported assignment target')
        elif kind == 'ReturnStmt' and len(node.get('inner', [])) == 1:
            expression(node['inner'][0])
            emit(10)
        else:
            raise ValueError('Unsupported statement: ' + kind)

    statement(next(child for child in function['inner'] if child['kind'] == 'CompoundStmt'))
    if not program or program[-1] >> 32 != 10:
        raise ValueError('Stub must end with return')
    for index, instruction in enumerate(program):
        if instruction >> 32 in (11, 12) and instruction & 0xffffffff >= len(program):
            raise ValueError('Jump outside program at ' + str(index))
    return program
