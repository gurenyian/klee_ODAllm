"""Request a guarded symbolic expression at a live KLEE dependency call."""
import ast
import hashlib
import json
import operator
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env


OPERATORS = {
    ast.Add: (3, operator.add), ast.Sub: (4, operator.sub),
    ast.Mult: (5, operator.mul), ast.BitAnd: (6, operator.and_),
    ast.BitOr: (7, operator.or_), ast.BitXor: (8, operator.xor),
    ast.LShift: (9, lambda left, right: left << (right & 31)),
    ast.RShift: (10, lambda left, right: left >> (right & 31)),
}
UNARY = {ast.Invert: (11, operator.invert), ast.USub: (12, operator.neg)}
MASK = (1 << 32) - 1


def compile_expression(expression):
    tree = ast.parse(expression, mode='eval')
    tokens = []

    def visit(node):
        if isinstance(node, ast.Name) and node.id == 'input':
            tokens.append(1 << 32)
        elif isinstance(node, ast.Constant) and type(node.value) is int and 0 <= node.value <= MASK:
            tokens.append((2 << 32) | node.value)
        elif isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            visit(node.left)
            visit(node.right)
            tokens.append(OPERATORS[type(node.op)][0] << 32)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in UNARY:
            visit(node.operand)
            tokens.append(UNARY[type(node.op)][0] << 32)
        else:
            raise ValueError('Unsupported expression syntax')

    visit(tree.body)
    if not 1 <= len(tokens) <= 64:
        raise ValueError('Expression must have 1..64 tokens')
    return tokens


def evaluate(tokens, input_value):
    stack = []
    for token in tokens:
        opcode, immediate = token >> 32, token & MASK
        if opcode == 1:
            stack.append(input_value)
        elif opcode == 2:
            stack.append(immediate)
        elif opcode in (11, 12):
            stack.append(UNARY[ast.Invert if opcode == 11 else ast.USub][1](stack.pop()) & MASK)
        else:
            right, left = stack.pop(), stack.pop()
            operation = next(function for code, function in OPERATORS.values() if code == opcode)
            stack.append(operation(left, right) & MASK)
    if len(stack) != 1:
        raise ValueError('Invalid expression stack')
    value = stack[0]
    return value if value < (1 << 31) else value - (1 << 32)


def evaluate_native(tokens, first, last):
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / 'evaluate.c'
        executable = Path(directory) / 'evaluate'
        constants = ', '.join(str(token) + 'ULL' for token in tokens)
        source.write_text('''#include <stdint.h>
#include <stdio.h>
#include "expression_runtime.h"
static const uint64_t program[] = {''' + constants + '''};
uint64_t oda_online_program_state(unsigned site, unsigned input)
{ (void)site; (void)input; return UINT64_MAX; }
unsigned oda_online_program_length(unsigned site)
{ (void)site; return sizeof(program) / sizeof(program[0]); }
uint64_t oda_online_program_token(unsigned site, unsigned index)
{ (void)site; return program[index]; }
int main(void)
{
    for (uint32_t input = ''' + str(first) + 'u; input < ' + str(last) + '''u; ++input) {
        int valid;
        uint32_t result = oda_online_eval(0, input, &valid);
        if (!valid) return 2;
        printf("%d\\n", (int)result);
    }
    return 0;
}
''', encoding='utf-8')
        subprocess.run([os.environ.get('ODA_CLANG', 'clang-13'), '-std=c11', '-O0',
                        '-I' + str(Path(__file__).resolve().parent), str(source), '-o', str(executable)],
                       check=True, capture_output=True, text=True, timeout=10)
        return [int(value) for value in subprocess.check_output(
            [str(executable)], text=True, timeout=10).splitlines()]


def validate_response(raw, reference_path, site):
    candidate = json.loads(raw)
    if set(candidate) != {'input_min', 'input_max_exclusive', 'expression'}:
        raise ValueError('Expected input_min, input_max_exclusive and expression')
    first, last = candidate['input_min'], candidate['input_max_exclusive']
    if (type(first) is not int or type(last) is not int or not 0 <= first < last <= MASK
            or last - first > 4096):
        raise ValueError('Guard interval must contain 1..4096 unsigned values')
    if not isinstance(candidate['expression'], str):
        raise ValueError('Expression must be a string')
    tokens = compile_expression(candidate['expression'])
    expected = [int(value) for value in subprocess.check_output(
        [str(reference_path), str(site), str(first), str(last)], text=True, timeout=10).splitlines()]
    if len(expected) != last - first:
        raise ValueError('Reference output count differs from guard size')
    if any(evaluate(tokens, input_value) != real_value
           for input_value, real_value in zip(range(first, last), expected)):
        raise ValueError('Symbolic expression differs from original dependency in guard interval')
    if evaluate_native(tokens, first, last) != expected:
        raise ValueError('Compiled symbolic interpreter differs from original dependency')
    return first, last, tokens


def request_site(site, response=None):
    inventory = json.loads(Path(os.environ['ODA_ONLINE_INVENTORY']).read_text(encoding='utf-8'))
    candidate = inventory[site]
    if candidate['id'] != site:
        raise ValueError('Candidate index mismatch')
    reference_path = Path(os.environ['ODA_ONLINE_REFERENCE'])
    event_dir = Path(os.environ['ODA_ONLINE_EVENT_DIR'])
    context = Path(os.environ['ODA_ONLINE_CONTEXT']).read_text(encoding='utf-8')
    started = time.time()
    record = dict(site=site, key=candidate['key'], trigger_time=started,
                  parent_pid=os.getppid(), context=context, validated=False,
                  fresh_model_request=response is None,
                  source_sha256=hashlib.sha256(candidate['source'].encode()).hexdigest(),
                  reference_sha256=hashlib.sha256(reference_path.read_bytes()).hexdigest())
    try:
        record['parent_argv'] = [os.fsdecode(argument) for argument in
                                 Path(f'/proc/{record["parent_pid"]}/cmdline').read_bytes().split(b'\0') if argument]
    except OSError:
        record['parent_argv'] = []
    try:
        if 'constraints (KQuery):' not in context or 'arguments:' not in context:
            raise ValueError('Missing live symbolic KLEE context')
        if response is None:
            config = load_llm_config_from_env()
            config.retries = 0
            config.max_tokens = 700
            config.timeout_s = min(config.timeout_s, 40)
            prompt = ('Summarize ONLY the return of this C dependency as one unsigned 32-bit '
                      'arithmetic/bitwise expression over the variable input:\n'
                      + candidate['source']
                      + '\nReturn exactly JSON with keys input_min, input_max_exclusive, expression. '
                      'Choose a contiguous unsigned input interval relevant to the current KLEE '
                      'path, with at most 4096 values; prefer a broad interval when the source '
                      'supports it rather than the old fixed 0..15 range. Outside it the original '
                      'function runs. '
                      'The expression must equal this dependency return for EVERY value in that '
                      'interval, not the target return. Expression syntax: input, integer constants, '
                      'parentheses, +, -, *, &, |, ^, <<, >>, unary ~ and unary -. '
                      'No calls, loops, comparisons or ternary operators. '
                      'In KQuery the final false is the query expression, not a function result.\n'
                      'Changed target predicate:\n' + candidate['target_predicate']
                      + '\nTarget source (context only):\n' + candidate['target_source']
                      + '\nCurrent live KLEE state:\n' + context)
            record['model'] = config.model
            record['prompt'] = prompt
            response = OpenAICompatLLM(config).generate(
                prompt, system='Produce a symbolic expression for the dependency, never a lookup table.')
        record['response'] = response
        first, last, tokens = validate_response(response, reference_path, site)
        event_dir.mkdir(parents=True, exist_ok=True)
        (event_dir / f'program-{site}.txt').write_text(
            f'{first} {last} {len(tokens)}\n' + '\n'.join(map(str, tokens)) + '\n', encoding='ascii')
        record.update(validated=True, input_min=first, input_max_exclusive=last,
                      program_tokens=len(tokens), exhaustive_inputs=last - first,
                      native_interpreter_validated=True)
    except Exception as exc:
        record['failure'] = type(exc).__name__
        record['failure_detail'] = str(exc)
    record['seconds'] = time.time() - started
    event_dir.mkdir(parents=True, exist_ok=True)
    (event_dir / f'site-{site}.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return record['validated']


if __name__ == '__main__':
    print(1 if request_site(int(sys.argv[1])) else 0)
