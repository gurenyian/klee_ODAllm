"""Compile a restricted same-signature C stub and prove its KLEE memory effects."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env

OPERATORS = {'+': 3, '-': 4, '*': 5, '&': 6, '|': 7, '^': 8, '<<': 9, '>>': 10,
             '==': 13, '!=': 14, '<': 15, '<=': 16, '>': 17, '>=': 18}
UNARY = {'~': 11, '-': 12, '!': 19}


def token(opcode, immediate=0):
    return (opcode << 32) | immediate


def compile_stub(source, candidate):
    clang = os.environ.get('ODA_CLANG', 'clang-13')
    parsed = subprocess.run([clang, '-x', 'c', '-std=c11', '-Xclang', '-ast-dump=json',
                             '-fsyntax-only', '-'], input=source, text=True, capture_output=True,
                            timeout=10, check=True)
    tree = json.loads(parsed.stdout)
    functions = [node for node in tree.get('inner', []) if node.get('kind') == 'FunctionDecl'
                 and any(child.get('kind') == 'CompoundStmt' for child in node.get('inner', []))]
    if len(functions) != 1 or functions[0]['name'] != candidate['name']:
        raise ValueError('Stub must define exactly the selected dependency')
    function = functions[0]
    if function['type']['qualType'] != 'int (unsigned int, unsigned int *)':
        raise ValueError('Stub signature must match int(unsigned, unsigned *)')
    parameters = [node for node in function['inner'] if node['kind'] == 'ParmVarDecl']
    if [node.get('name') for node in parameters] != [candidate['argument'], candidate['output']]:
        raise ValueError('Stub parameter names must match original source')
    program = []

    def emit(opcode, immediate=0):
        program.append(token(opcode, immediate))
        if len(program) > 128:
            raise ValueError('Stub exceeds 128 instructions')
        return len(program) - 1

    def unwrap(node):
        while node['kind'] in ('ImplicitCastExpr', 'ParenExpr', 'CStyleCastExpr'):
            node = node['inner'][0]
        return node

    def expression(node):
        node = unwrap(node)
        kind = node['kind']
        if kind == 'IntegerLiteral':
            value = int(node['value'])
            if not 0 <= value <= 0xffffffff:
                raise ValueError('Integer constant outside uint32')
            emit(2, value)
        elif kind == 'DeclRefExpr' and node['referencedDecl'].get('name') == candidate['argument']:
            emit(1)
        elif kind == 'UnaryOperator' and node['opcode'] == '*':
            pointer = unwrap(node['inner'][0])
            if pointer['kind'] != 'DeclRefExpr' or pointer['referencedDecl'].get('name') != candidate['output']:
                raise ValueError('Only the output pointer may be read')
            emit(25)
        elif kind == 'UnaryOperator' and node['opcode'] in UNARY:
            expression(node['inner'][0])
            emit(UNARY[node['opcode']])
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
        elif kind == 'IfStmt':
            children = node['inner']
            if len(children) not in (2, 3):
                raise ValueError('Unsupported if statement')
            expression(children[0])
            false_jump = emit(22)
            statement(children[1])
            if len(children) == 3:
                end_jump = emit(23)
                program[false_jump] = token(22, len(program))
                statement(children[2])
                program[end_jump] = token(23, len(program))
            else:
                program[false_jump] = token(22, len(program))
        elif kind == 'BinaryOperator' and node['opcode'] == '=':
            target = unwrap(node['inner'][0])
            if target['kind'] != 'UnaryOperator' or target['opcode'] != '*':
                raise ValueError('Only *output assignments are allowed')
            pointer = unwrap(target['inner'][0])
            if pointer['kind'] != 'DeclRefExpr' or pointer['referencedDecl'].get('name') != candidate['output']:
                raise ValueError('Only the output pointer may be written')
            expression(node['inner'][1])
            emit(20)
        elif kind == 'ReturnStmt' and len(node.get('inner', [])) == 1:
            expression(node['inner'][0])
            emit(21)
        else:
            raise ValueError('Unsupported statement: ' + kind)

    statement(next(child for child in function['inner'] if child['kind'] == 'CompoundStmt'))
    if not program or program[-1] >> 32 != 21:
        raise ValueError('Stub must end with return')
    return program


def prove_stub(candidate, program, budget=20):
    klee_root = Path(os.environ.get('ODA_KLEE_ROOT', '/snap/klee/current/usr/local'))
    klee = os.environ.get('ODA_STATE_AWARE_KLEE', str(klee_root / 'bin/klee'))
    clang = os.environ.get('ODA_CLANG', 'clang-13')
    project_sources = candidate.get('proof_sources', [])
    original = ('int oda_original_dependency(unsigned input, unsigned *output);' if project_sources else
                re.sub(r'\b' + re.escape(candidate['name']) + r'\b', 'oda_original_dependency',
                       candidate['source'], count=1))
    values = ', '.join(str(value) + 'ULL' for value in program)
    proof = f'''#include <stdint.h>
#include <klee/klee.h>
#include "stub_runtime.h"
{original}
static const uint64_t instructions[] = {{{values}}};
int oda_online_stub_state(unsigned site, unsigned input) {{ (void)site; (void)input; return 1; }}
unsigned oda_online_stub_length(unsigned site) {{ (void)site; return sizeof(instructions) / sizeof(instructions[0]); }}
uint64_t oda_online_stub_token(unsigned site, unsigned index) {{ (void)site; return instructions[index]; }}
int main(void) {{
    uint32_t input, initial;
    klee_make_symbolic(&input, sizeof(input), "input");
    klee_make_symbolic(&initial, sizeof(initial), "initial");
    uint32_t real_output = initial, stub_output = initial;
    int real_return = oda_original_dependency(input, &real_output);
    int valid;
    int stub_return = oda_online_stub_eval(0, input, &stub_output, &valid);
    klee_assert(valid && real_return == stub_return && real_output == stub_output);
    return 0;
}}
'''
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        source = directory / 'proof.c'
        bitcode = directory / 'proof.bc'
        source.write_text(proof, encoding='utf-8')
        includes = ['-I' + str(EXAMPLE), '-I' + str(klee_root / 'include'),
                    *['-I' + str(Path(path).parent) for path in project_sources]]
        objects = []
        for index, path in enumerate([source, *project_sources]):
            object_path = directory / f'proof-{index}.bc'
            subprocess.run([clang, '-std=c11', '-O0', '-g', '-emit-llvm', '-Xclang',
                            '-disable-O0-optnone', *includes,
                            *([*candidate.get('proof_cflags', []),
                               '-D' + candidate['name'] + '=oda_original_dependency']
                              if index else []), '-c', path, '-o', object_path],
                           check=True, capture_output=True, text=True, timeout=10)
            objects.append(object_path)
        subprocess.run(['llvm-link-13', *objects, '-o', bitcode],
                       check=True, capture_output=True, text=True, timeout=10)
        environment = dict(os.environ)
        environment.pop('LD_PRELOAD', None)
        snap_libraries = klee_root.parent / 'lib/x86_64-linux-gnu'
        if snap_libraries.is_dir():
            environment['LD_LIBRARY_PATH'] = str(snap_libraries) + ':' + environment.get('LD_LIBRARY_PATH', '')
        result = subprocess.run([klee, '--libc=klee', '--max-time=' + str(budget) + 's',
                                 '--max-memory=2000', '--max-solver-time=5s',
                                 '--output-dir=' + str(directory / 'klee'), str(bitcode)],
                                env=environment, capture_output=True, text=True, timeout=budget + 5)
        log = result.stderr
        errors = list((directory / 'klee').glob('*.err'))
        completed = re.search(r'KLEE: done: completed paths = (\d+)', log)
        complete = (result.returncode == 0 and not errors and
                    completed is not None and int(completed.group(1)) > 0 and
                    'partially completed paths = 0' in log and
                    'HaltTimer' not in log and 'max-time exceeded' not in log and
                    'halting execution' not in log.lower() and
                    'memory limit' not in log.lower() and
                    'solver timed out' not in log.lower() and
                    'calling external:' not in log.lower())
        if not complete:
            raise ValueError('KLEE equivalence proof incomplete or failed: ' + log[-1500:])
        return dict(complete=True, exit_code=result.returncode, errors=0, stderr=log,
                    completed_paths=int(completed.group(1)))


def request_site(site, response=None):
    inventory = json.loads(Path(os.environ['ODA_ONLINE_INVENTORY']).read_text(encoding='utf-8'))
    candidate = inventory[site]
    context = Path(os.environ['ODA_ONLINE_CONTEXT']).read_text(encoding='utf-8')
    event_dir = Path(os.environ['ODA_ONLINE_EVENT_DIR'])
    started = time.time()
    record = dict(site=site, key=candidate['key'], trigger_time=started,
                  parent_pid=os.getppid(), context=context, validated=False,
                  fresh_model_request=response is None,
                  internal_callees=candidate.get('internal_callees', []),
                  source_sha256=hashlib.sha256(candidate['source'].encode()).hexdigest())
    try:
        record['parent_argv'] = [os.fsdecode(argument) for argument in
                                 Path(f'/proc/{record["parent_pid"]}/cmdline').read_bytes().split(b'\0') if argument]
    except OSError:
        record['parent_argv'] = []
    try:
        if 'constraints (KQuery):' not in context or 'arguments:' not in context:
            raise ValueError('Missing live KLEE path context')
        if response is None:
            config = load_llm_config_from_env()
            config.retries = 0
            config.max_tokens = 1000
            config.timeout_s = min(config.timeout_s, 35)
            prompt = ('Write a simplified C stub for this repository-internal dependency. '
                      'Return only C source, with exactly the same name and signature. '
                      'Allowed body: if/else, *output assignment, return; expressions may use '
                      'input, *output, unsigned 32-bit constants, + - * & | ^ << >>, == != < <= > >=, ~ - !. '
                      'No calls, loops, local variables, tables, macros, or changes to other memory. '
                      'Preserve return AND output-memory semantics for all uint32 inputs and initial output values. '
                      'The changed target predicate is context, not a substitute for dependency semantics. '
                      'Inline the necessary effects of internal helper calls; do not call helpers from the stub.\n'
                      'Dependency source:\n' + candidate['source'] +
                      '\nInternal helper implementations:\n' + '\n'.join(
                          key + ':\n' + body for key, body in candidate.get('support_sources', {}).items()) +
                      '\nChanged target predicate:\n' +
                      candidate['target_predicate'] + '\nTarget source:\n' + candidate['target_source'] +
                      '\nCurrent live KLEE state:\n' + context)
            record['model'] = config.model
            record['prompt'] = prompt
            response = OpenAICompatLLM(config).generate(prompt, system='Return only compilable C code.')
        record['response'] = response
        program = compile_stub(response, candidate)
        proof_started = time.time()
        record['proof'] = prove_stub(candidate, program, max(5, min(20, int(os.environ.get(
            'ODA_ONLINE_PROOF_SECONDS', '20')))))
        record['proof']['seconds'] = time.time() - proof_started
        event_dir.mkdir(parents=True, exist_ok=True)
        (event_dir / f'stub-{site}.c').write_text(response, encoding='utf-8')
        (event_dir / f'stub-{site}.txt').write_text(
            str(len(program)) + '\n' + '\n'.join(map(str, program)) + '\n', encoding='ascii')
        record.update(validated=True, program_tokens=len(program))
    except Exception as exc:
        record['failure'] = type(exc).__name__
        record['failure_detail'] = str(exc)
    record['seconds'] = time.time() - started
    event_dir.mkdir(parents=True, exist_ok=True)
    (event_dir / f'site-{site}.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return record['validated']


if __name__ == '__main__':
    print(1 if request_site(int(sys.argv[1])) else 0)
