"""Request a same-signature restricted C stub when a selected site is reached."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env
from examples.online_summary.typed_stub import compile_typed_stub
from examples.online_summary.typed_stub import TYPES
from examples.online_summary.generic_abi import declaration, prompt_rules, validate_context
from examples.online_summary.target_goals import backward_predicate_context
from examples.online_summary.input_relations import prepare as prepare_input_relations


OWNERSHIP_CALLS = frozenset({
    'malloc', 'calloc', 'realloc', 'free',
    'git__malloc', 'git__calloc', 'git__realloc', 'git__free',
    'oda_online_owned_realloc', 'oda_online_owned_free',
})


def validate_online_bitcode(bitcode, generated_name, allowed_external_calls=()):
    allowed = set(allowed_external_calls) & OWNERSHIP_CALLS
    disassembled = subprocess.run(['llvm-dis-13', '-o', '-', str(bitcode)],
                                  text=True, capture_output=True, timeout=10, check=True)
    lines = disassembled.stdout.splitlines()
    definitions = [line for line in lines if line.startswith('define ')]
    if len(definitions) != 1 or f'@{generated_name}(' not in definitions[0]:
        raise ValueError('Stub bitcode must define exactly the selected function')
    if any(line.startswith('@') for line in lines):
        raise ValueError('Stub bitcode defines global state')
    inside_function = False
    for line in lines:
        if line.startswith('define '):
            inside_function = True
        elif inside_function and line == '}':
            inside_function = False
        elif inside_function:
            instruction = line.split(';', 1)[0]
            if re.search(r'^\s*unreachable\s*$', instruction):
                raise ValueError('Stub bitcode contains an unreachable instruction, likely undefined behavior')
            if re.search(r'\b(invoke|callbr)\b', instruction):
                raise ValueError('Stub bitcode contains an unsupported call')
            if re.search(r'\bcall\b', instruction):
                intrinsic = re.search(r'@llvm\.([A-Za-z0-9_.]+)\(', instruction)
                if intrinsic:
                    if intrinsic.group(1).startswith(('memset.', 'memcpy.', 'memmove.')):
                        raise ValueError('Stub bitcode contains a memory intrinsic the online loader cannot import: '
                                         + intrinsic.group(1))
                    if not re.fullmatch(r'(?:[us](?:add|sub|mul)\.with\.overflow\.i\d+|'
                                        r'lifetime\.(?:start|end)\.p\d+i\d+|'
                                        r'va_(?:copy|end))',
                                        intrinsic.group(1)):
                        raise ValueError('Stub bitcode contains an unsupported LLVM intrinsic: '
                                         + intrinsic.group(1))
                else:
                    direct = re.search(r'\bcall\b[^@]*@([A-Za-z_][A-Za-z_0-9]*)\(',
                                       instruction)
                    if not direct or direct.group(1) not in allowed:
                        raise ValueError('Stub bitcode contains an external or indirect call')


def validate_literal_byte_indices(source, candidate, context):
    code = re.sub(r'/\*.*?\*/|//[^\n]*', '', source, flags=re.S)
    for parameter in candidate['generic_signature']['parameters']:
        if parameter['kind'] != 'pointer' or parameter.get('pointee') not in (
                'char', 'signed char', 'unsigned char', 'int8_t', 'uint8_t'):
            continue
        match = re.search(r'^argument\[' + str(parameter['index']) +
                          r'\]\.remaining: (\d+)$', context, re.M)
        if not match:
            continue
        remaining = int(match.group(1))
        aliases = {parameter['name']}
        declarations = re.findall(
            r'\b(?:const\s+)?(?:signed\s+|unsigned\s+)?(?:char|int8_t|uint8_t)\s*\*\s*'
            r'([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*;', code)
        for _ in range(len(declarations)):
            aliases.update(alias for alias, origin in declarations if origin in aliases)
        for alias in aliases:
            for indexed in re.finditer(r'\b' + re.escape(alias) +
                                       r'\s*\[\s*(\d+)\s*\]', code):
                if int(indexed.group(1)) >= remaining:
                    raise ValueError(f'Stub indexes {alias}[{indexed.group(1)}] beyond '
                                     f'{parameter["name"]} remaining {remaining} bytes')


def previous_variant_feedback(event_dir, site, variant):
    reasons = []
    for earlier in range(variant):
        path = event_dir / f'site-{site}-variant-{earlier}.json'
        if not path.is_file():
            continue
        event = json.loads(path.read_text(encoding='utf-8'))
        for attempt in event.get('attempts', []):
            reason = attempt.get('reason')
            if reason and reason not in reasons:
                reasons.append(reason)
        reason = event.get('reason')
        if reason and reason not in reasons:
            reasons.append(reason)
    return reasons[-4:]


def request_site(site):
    inventory = json.loads(Path(os.environ['ODA_ONLINE_INVENTORY']).read_text(encoding='utf-8'))
    candidate = inventory[site]
    generic = candidate.get('abi') == 'generic'
    scalar_output = candidate.get('abi') == 'scalar_output'
    memory_array = candidate.get('abi') in ('byte_buffer', 'scalar_array')
    variant = int(os.environ['ODA_ONLINE_VARIANT'])
    event_dir = Path(os.environ['ODA_ONLINE_EVENT_DIR'])
    compiled_c = os.environ.get('ODA_ONLINE_BITCODE') == '1'
    event_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    event = dict(site=site, variant=variant, key=candidate['key'], abi=candidate.get('abi', 'parser'),
                 trigger_time=started, adopted=False,
                 summary_mode=candidate.get('summary_mode', 'bound_formals'),
                 bound_state=candidate.get('bound_state', []),
                 unbound_state=candidate.get('unbound_state', []),
                 validation=('Clang C/ABI and loader-IR preflight only; native replay checks generated tests'
                             if compiled_c else
                             'restricted C/ABI compilation only; native replay checks generated tests'))
    try:
        event['parent_pid'] = os.getppid()
        event['parent_argv'] = [os.fsdecode(part) for part in
                                Path(f'/proc/{event["parent_pid"]}/cmdline').read_bytes().split(b'\0') if part]
        offline_seed = os.environ.get('ODA_OFFLINE_SEED') == '1'
        context = ('' if offline_seed else
                   Path(os.environ['ODA_ONLINE_CONTEXT']).read_text(encoding='utf-8'))
        if not offline_seed and 'constraints (KQuery):' not in context:
            raise ValueError('Patched KLEE did not provide live path constraints')
        event['context'] = context
        event['offline_seed'] = offline_seed
        event['export_sequence'] = next((line.split(':', 1)[1].strip() for line in context.splitlines()
                                         if line.startswith('export_sequence:')), None)
        event['state_id'] = next((line.split(':', 1)[1].strip() for line in context.splitlines()
                                  if line.startswith('state_id:')), None)
        if generic:
            if not compiled_c:
                raise ValueError('Generic ABI requires compiled C stubs')
            if not offline_seed:
                validate_context(context, candidate)
            event['generic_signature'] = candidate['generic_signature']
        elif scalar_output:
            if not compiled_c or (not offline_seed and 'input_binding: scalar_value' not in context):
                raise ValueError('No scalar symbolic input binding for this KLEE state')
        elif not offline_seed and ('input_binding: complete_object' not in context or
                                   'input_byte[0]:' not in context):
            raise ValueError('No complete typed symbolic input binding for this KLEE state')
        if memory_array and not offline_seed:
            if 'input_length_within_object: true' not in context:
                raise ValueError('KLEE did not prove memory length within the bound object')
        event['source_sha256'] = hashlib.sha256(candidate['source'].encode()).hexdigest()
        event['target_goals'] = candidate.get('target_goals', [])
        event['caller_context'] = candidate.get('caller_context', {})
        prepare_input_relations(candidate, event.get('feedback'))
        backward_context = backward_predicate_context(candidate)
        event['backward_predicate_context'] = backward_context
        harness = Path(os.environ['ODA_ONLINE_HARNESS']).read_text(encoding='utf-8')
        if generic:
            prompt = prompt_rules(candidate)
            if candidate.get('bound_state'):
                if candidate.get('state_binding_kind') == 'git_str_init':
                    prompt += ('LIVE BOUND SENTINELS: oda_initstr and oda_oom are the '
                               'same KLEE objects as git_str__initstr and git_str__oom. '
                               'Use these arguments for pointer identity and assignments; '
                               'never refer to the globals by name. For initial_size > 0, '
                               'preserve the original growth and allocation-failure paths. '
                               'A positive asize requires an actual allocated pointer from '
                               'oda_online_owned_realloc, which runs the original allocator '
                               'through the source wrapper. Use oda_online_owned_free to '
                               'release an owned pointer. Do not set positive asize while '
                               'ptr points to a sentinel. '
                               'Only free an owned allocation.\n')
                else:
                    prompt += ('LIVE BOUND STATE: ' + ', '.join(candidate['bound_state']) +
                           ' are passed as extra pointer parameters in the signature above. '
                           'They point to the same mutable KLEE objects used by the original function, '
                           'and their object IDs, offsets, bytes and path constraints are in the live '
                           'context below. Use oda_state_values instead of the global tlsdata_values '
                           'and *oda_state_count instead of the global tlsdata_cnt. '
                           'The project typedef tlsdata_value is supplied. Preserve the exact key '
                           'bounds and conditional write from the original source; do not access '
                           'the globals by name or change destroy_fn. This binding applies to '
                           'the no-thread fallback shown in this compiled source.\n')
            if candidate.get('effect_inventory'):
                prompt += ('AST EFFECT INVENTORY (syntactic evidence, not an equivalence proof):\n' +
                           json.dumps(candidate['effect_inventory'], separators=(',', ':')) +
                           '\nPreserve listed parameter-memory writes and return behavior. '
                           'A missing write in this inventory does not prove the original has no effect. '
                           'Do not invent ownership or nonlocal state.\n')
            active = set(candidate.get('active_enum_constants', []))
            referenced = set(re.findall(r'\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b',
                                        candidate['source'] + candidate.get('target_source', '') + harness))
            prefixes = {token.rsplit('_', 1)[0] + '_' for token in referenced if token in active}
            relevant_enums = sorted(name for name in active
                                    if any(name.startswith(prefix) for prefix in prefixes))[:64]
            if relevant_enums:
                prompt += ('ACTIVE ENUM CONSTANTS for this exact compiled revision: ' +
                           ', '.join(relevant_enums) + '. Raw headers may contain other '
                           '#ifdef branches; use only active constants listed here for '
                           'these enum families. Do not invent missing variants.\n')
            if candidate.get('type_declarations'):
                prompt += 'Project type declarations from included headers:\n' + candidate['type_declarations'] + '\n'
            for parameter in candidate['generic_signature']['parameters']:
                if parameter['kind'] != 'pointer':
                    continue
                match = re.search(r'^argument\[' + str(parameter['index']) +
                                  r'\]\.remaining: (\d+)$', context, re.M)
                if match:
                    prompt += (f'Live pointer {parameter["name"]} has only '
                               f'{match.group(1)} remaining bytes in this state. '
                               'Do not read or write beyond this bound, including through '
                               'local aliases or fixed-index lookahead.\n')
        elif scalar_output:
            input_name, result = candidate['parameters']
            void_scalar = candidate.get('return_type') == 'void'
            prompt = (f"Return only one C definition of "
                      f"{'oda_scalar_stub' if void_scalar else candidate['name']} with "
                      f"{'int return type' if void_scalar else 'its exact original signature'} "
                      f"and original parameter types and names. The live second argument "
                      f"binds to {input_name}; preserve writes to *{result}. "
                      + ("The original dependency returns void; return any int from the adapter "
                         "because KLEE ignores it. " if void_scalar else
                         "Preserve the original return value. ") +
                      "Use ordinary C control flow and initialized locals. Return one self-contained "
                      "function: no calls to other C functions, globals, extra definitions or writes "
                      "to unrelated memory. Local stack variables are allowed. This is a candidate, "
                      "not an equivalence proof. Do not replace the changed target.\n")
        elif memory_array:
            buffer_name, length_name = candidate['parameters']
            element_type = candidate['parameter_types'][0][:-2]
            prompt = ("Return exactly one C function with this adapter signature: "
                      "int oda_memory_stub(int64_t *unused_result, const char *input, "
                      "size_t length, const char **unused_end, int unused_base). "
                      f"It replaces {candidate['name']} only at this call site: input points "
                      f"to the same writable {element_type} array as {buffer_name}; "
                      f"length is {length_name} elements, not bytes. "
                      f"Cast input to {element_type} * before reads and writes. "
                      "For a void original return any int (ignored); otherwise preserve its "
                      "return value. Preserve every in-place write "
                      "within array[0..length-1] "
                      "reachable under the harness and live constraints. Do not modify "
                      "unused_result or unused_end. Do not call other C functions, use globals, "
                      "dynamically allocate, or write outside the buffer. Initialized local stack "
                      "variables are allowed. "
                      "The current KLEE state gets its own candidate; this is not an "
                      "equivalence proof. Return only that C function.\n")
        else:
            result, input_name, length_name, endptr, base_name = candidate['parameters']
            body_rules = ("Use ordinary C control flow and initialized local variables, including for loops "
                          "and increment operators if useful. Return one self-contained C function: "
                          "no calls to other C functions, globals, or extra definitions. "
                          if compiled_c else
                          "Use only initialized scalar locals, assignments, if/else, while, break, "
                          f"byte reads from {input_name}[index], *{result} and *{endptr} writes, and return. "
                          f"Write the end pointer only as *{endptr} = {input_name} + offset. "
                          "No calls, helpers, globals, for, ++, --, goto, macros or ternaries. ")
            prompt = (f"Return only one C definition of {candidate['name']} with its exact original signature "
                  "and parameter names. Simplify only behavior reachable under the supplied harness "
                  "and live KLEE constraints; preserve return value, conditional int64 output writes "
                  "and conditional end-pointer writes. This is a candidate, not a proof. "
                  + body_rules +
                  f"The live input_byte[i] expressions bind to {input_name}[i]; "
                  f"arguments 2 and 3 bind to {length_name} and {base_name}. "
                  "The current state gets its own stub; do not assume constraints of another state. "
                  "Do not replace the changed target.\n")
        if candidate.get('online_precondition'):
            prompt += ('The request is made only when this source-derived precondition holds: ' +
                       candidate['online_precondition'] + '. The global fallback branch is unreachable '
                       'for this request. Preserve the behavior of the other branches and formal-memory '
                       'writes; do not refer to the fallback global in the stub.\n')
        elif candidate.get('unbound_state'):
            prompt += ('The dependency subtree reads or writes nonlocal state or calls external code: '
                       + json.dumps(candidate['unbound_state']) + '. Except for the explicitly '
                       'allowed allocator wrappers, these values and effects are NOT '
                       'bound by the live state request; a declaration initializer is not a '
                       'snapshot of the current runtime value. Generate a speculative stub focused on the '
                       'changed predicate and formal input/output effects; do not assume a fixed '
                       'global value or claim equivalence. Other missing effects cannot be modeled by this '
                       'adapter. Coverage is credited only by replay on the original program.\n')
        prompt += ('Original dependency:\n' + candidate['source'] +
                  '\nInternal callees:\n' + json.dumps(candidate['support_sources']) +
                  '\nChanged target:\n' + candidate['target_source'] +
                  '\nChanged lines and predicate:\n' + candidate['target_predicate'] +
                  '\nCaller chains, actual/formal bindings and intermediate implementations:\n' +
                  json.dumps(candidate.get('caller_context', {})) +
                  '\nAST-extracted changed-region branch goals (syntactic influence only; '
                  'not current KLEE path constraints):\n' +
                  json.dumps(candidate.get('target_goals', [])) +
                  '\nTreat required_outcome as a coverage goal, not permission to force a '
                  'constant result. Preserve the dependency input/output relation and '
                  'parameter-visible writes; KLEE must solve the inputs and original-code '
                  'replay decides whether coverage counts. An empty list means no supported '
                  'goal was extracted, not that no predicate exists. output_requirements '
                  'contains only simple literal comparisons implied by that branch; an '
                  'empty array does not mean there are no required outputs. Conditions in '
                  'path_conditions are combined with all_of at their recorded source locations. '
                  'avoid_early_return means the earlier returning branch must not be taken. '
                  'A comparison constrains its named caller expression, not automatically the '
                  'candidate return: intermediate functions may transform returns or fail on '
                  'output-memory checks after a successful dependency. Use the supplied caller '
                  'implementations to preserve these alternatives; call_chains alone prove '
                  'reachability, not an identity relation or an inverse solution.\n' +
                  '\nPredicate-to-input backward context (source evidence, not a solved input):\n' +
                  json.dumps(backward_context) +
                  '\nFor each extracted goal, reason backward from the required target '
                  'output predicate through the listed call-site actual/formal bindings '
                  'and intermediate implementations to this dependency\'s return or '
                  'parameter writes. Then trace its branch predicates and statements '
                  'back to its formal inputs. Intersect those possible input conditions '
                  'with the available KLEE constraints, if any; keep every feasible behavior and '
                  'let KLEE solve the input. Never set a return or output merely to '
                  'satisfy a coverage goal. If inverse_status is no_simple_output_inverse '
                  'or a route is truncated, use the supplied source without inventing '
                  'an inverse or treating a wrapper return as this dependency\'s return.\n' +
                  '\nInput harness:\n' + harness +
                  ('\nOffline first round: no live KLEE state exists yet. Generate a '
                   'source-derived summary for all inputs allowed by the harness. Do not '
                   'assume a concrete pointer target or byte bound that is not in the source.\n'
                   if offline_seed else '\nLive KLEE state:\n' + context) +
                  '\nFinal constraints: specialize to inputs the harness can construct; do not copy '
                  'unreachable branches. Keep the stub compact. '
                  'Every local declaration must include an initializer, such as size_t index = 0; '
                  'never declare a local first and assign it later. Return only the C function.\n')
        output_name = ('oda_memory_stub' if memory_array else
                       'oda_scalar_stub' if scalar_output and candidate.get('return_type') == 'void'
                       else candidate.get('stub_name', candidate['name']))
        prompt += (f'OUTPUT CONTRACT: Define exactly {output_name}, not the changed target '
                   'shown above. The changed target is context only. '
                   'Return no other function definition.\n')
        offline_feedback = os.environ.get('ODA_OFFLINE_FEEDBACK')
        if offline_feedback:
            prompt += ('\nPREVIOUS OFFLINE ROUND FAILED:\n' + offline_feedback[:4000] +
                       '\nRepair the stub while preserving the original input/output relation. '
                       'Do not force a target branch.\n')
        failures = previous_variant_feedback(event_dir, site, variant)
        if failures:
            prompt += ('PREVIOUS VARIANTS AT THIS SITE FAILED PREFLIGHT:\n' +
                       '\n'.join('- ' + reason[:300] for reason in failures) +
                       '\nAvoid repeating those constructs. Preserve real input/output effects; '
                       'if they cannot be represented, this site will use the original function.\n')
        config = load_llm_config_from_env()
        config.retries = 0
        config.timeout_s = min(config.timeout_s, 35)
        config.max_tokens = min(config.max_tokens, 2400)
        event['model'] = config.model
        event['attempts'] = []
        attempts = (3 if generic and any(parameter.get('aggregate') for parameter in
                                         candidate['generic_signature']['parameters']) else 2)
        for attempt in range(attempts):
            (event_dir / f'prompt-{site}-variant-{variant}.txt').write_text(
                prompt, encoding='utf-8')
            (event_dir / f'prompt-{site}-variant-{variant}-{attempt}.txt').write_text(
                prompt, encoding='utf-8')
            event['prompt_sha256'] = hashlib.sha256(prompt.encode()).hexdigest()
            response = OpenAICompatLLM(config).generate(
                prompt, system=(f'Return only one self-contained C function definition named '
                                f'{output_name}. Never define the changed target. '
                                + ('Call only the explicitly allowed allocation functions.'
                                   if candidate.get('allowed_ownership_calls') else
                                   'Do not call other C functions.')))
            (event_dir / f'candidate-{site}-variant-{variant}.c').write_text(
                response, encoding='utf-8')
            (event_dir / f'candidate-{site}-variant-{variant}-{attempt}.c').write_text(
                response, encoding='utf-8')
            candidate_source = response.strip()
            if candidate_source.startswith('```'):
                candidate_source = candidate_source.split('\n', 1)[1].rsplit('```', 1)[0].strip()
            try:
                if compiled_c:
                    if generic:
                        validate_literal_byte_indices(candidate_source, candidate, context)
                    generated_name = ('oda_memory_stub' if memory_array else
                                      'oda_scalar_stub' if scalar_output and void_scalar else
                                      candidate.get('stub_name', candidate['name']))
                    if not re.search(r'\b' + re.escape(generated_name) + r'\s*\(',
                                     candidate_source):
                        raise ValueError('Missing selected function definition')
                    if generic:
                        prototype = declaration(candidate) + ';\n'
                    elif memory_array:
                        prototype = ('int oda_memory_stub(int64_t *unused_result, '
                                       'const char *input, size_t length, '
                                       'const char **unused_end, int unused_base);\n')
                    elif scalar_output and void_scalar:
                        parameter_types = candidate['parameter_types']
                        prototype = ('int oda_scalar_stub(' +
                                       ', '.join(type_name + ' ' + formal for type_name, formal in
                                                 zip(parameter_types, candidate['parameters'])) + ');\n')
                    else:
                        parameter_types = candidate.get('parameter_types', TYPES)
                        prototype = ('int ' + candidate['name'] + '(' +
                                       ', '.join(type_name + ' ' + formal for type_name, formal in
                                                 zip(parameter_types, candidate['parameters'])) + ');\n')
                    bitcode = event_dir / f'stub-{variant}.bc'
                    source_text = ('#include <stdint.h>\n#include <stddef.h>\n#include <stdbool.h>\n'
                                   '#include <stdarg.h>\n' +
                                   '\n'.join(candidate.get('type_includes', [])) + '\n' +
                                   '\n'.join(candidate.get('local_type_declarations', [])) + '\n' +
                                   ('extern void *oda_online_owned_realloc(void *, size_t);\n'
                                    'extern void oda_online_owned_free(void *);\n'
                                    if candidate.get('state_binding_kind') == 'git_str_init' else '') +
                                   prototype +
                                   candidate_source)
                    type_flags = ([*candidate.get('type_cflags', []),
                                   '-I' + candidate['type_include_dir']]
                                  if candidate.get('type_includes') else [])
                    compiled = subprocess.run(
                        [os.environ.get('ODA_CLANG', 'clang-13'), *type_flags, '-std=c11',
                         '-O0' if candidate.get('allowed_ownership_calls') else '-O1',
                         '-Werror=uninitialized', '-emit-llvm', '-c', '-x', 'c', '-',
                         '-D' + generated_name + f'=oda_online_generated_{variant}',
                         '-o', str(bitcode)], input=source_text, text=True,
                        capture_output=True, timeout=10)
                    if compiled.returncode:
                        raise ValueError(compiled.stderr[-500:])
                    validate_online_bitcode(
                        bitcode, f'oda_online_generated_{variant}',
                        candidate.get('allowed_ownership_calls', ()))
                else:
                    program = compile_typed_stub(candidate_source, candidate['name'],
                                                 candidate['parameters'])
                event['attempts'].append(dict(number=attempt + 1, accepted=True))
                break
            except Exception as exc:
                event['attempts'].append(dict(number=attempt + 1, accepted=False,
                                              reason=str(exc)[-500:]))
                if attempt == attempts - 1:
                    raise
                prompt += ('\nThe previous candidate was rejected: ' + str(exc)[-500:] +
                           '\nRepair within the restricted syntax. '
                           + ('C string literals compile to LLVM globals; compare bytes '
                              'directly instead of using string literals or static arrays. '
                              if 'global state' in str(exc) else '')
                           + ('Respect the live pointer remaining-byte bound on every '
                              'literal index, including through local aliases. '
                              if 'remaining' in str(exc) and 'beyond' in str(exc) else '')
                           + (f'Return a definition named {generated_name} only, with the '
                              'exact requested parameter and return types. '
                              if compiled_c and 'Missing selected function definition' in str(exc)
                              else '')
                           + ('Replace every external or indirect call with explicit, bounded '
                              'C state updates and branch conditions. Return one self-contained '
                              'C function; local stack variables are allowed. The candidate is used only to explore '
                              'inputs before replay on the original function. '
                              if 'external or indirect call' in str(exc) else '') + '\n')
                if 'memory intrinsic the online loader cannot import' in str(exc):
                    prompt += ('Avoid local arrays and bulk zero initialization; Clang emits '
                               'a memory intrinsic that the online loader rejects. Express '
                               'the needed comparison with scalar variables and bounded '
                               'input-byte reads instead.\n')
        if compiled_c:
            event.update(adopted=True, bitcode_compiled=True)
        else:
            (event_dir / f'stub-{variant}.txt').write_text(
                str(len(program)) + '\n' + '\n'.join(map(str, program)) + '\n', encoding='ascii')
            event.update(adopted=True, program_words=len(program))
    except Exception as exc:
        event.update(failure=type(exc).__name__, reason=str(exc))
    event['seconds'] = time.time() - started
    (event_dir / f'site-{site}-variant-{variant}.json').write_text(
        json.dumps(event, indent=2) + '\n', encoding='utf-8')
    return int(event['adopted'])


if __name__ == '__main__':
    print(request_site(int(sys.argv[1])))
