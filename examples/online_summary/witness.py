"""Confirm a proposed dependency-output witness on the original program."""

import hashlib
import json
from pathlib import Path
import re
import struct

from oda_commit import read_ktest
from examples.online_summary.ktest_validation import validate


class WitnessProposalError(ValueError):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def check_proposal(proposal):
    """Check a local output proposal; target directions are context only."""
    if not isinstance(proposal, dict):
        raise WitnessProposalError('invalid_witness_schema', 'Witness proposal must be a JSON object')
    if 'error' in proposal:
        raise WitnessProposalError('witness_not_proposed', 'Model could not propose a witness: ' + str(proposal['error']))
    expected = proposal.get('expected_observations')
    if (not isinstance(expected, list) or not expected or
            any(not isinstance(part, dict) or not isinstance(part.get('name'), str)
                or not part['name'] for part in expected)):
        raise WitnessProposalError('invalid_witness_schema', 'Witness must specify named dependency outputs')


def local_call_pairs(trace, candidate_key):
    """Keep entry and exit from the same observed candidate invocation."""
    pairs, stack = [], []
    for index, row in enumerate(trace):
        if row.get('candidate') != candidate_key:
            raise ValueError('Unexpected candidate in local witness trace')
        if row.get('phase') == 'entry':
            stack.append((index, row))
        elif row.get('phase') == 'exit' and stack:
            entry_index, entry = stack.pop()
            pairs.append(dict(entry=entry, exit=row, entry_index=entry_index, exit_index=index))
        else:
            raise ValueError('Unpaired candidate boundary in local witness trace')
    if stack:
        raise ValueError('Candidate did not return in local witness trace')
    return pairs


def check_proposal_goal(proposal, uncovered):
    """Distinguish a model's explicit inability from an actual wrong goal."""
    if not isinstance(proposal, dict):
        raise WitnessProposalError('invalid_witness_schema', 'Witness proposal must be a JSON object')
    if 'error' in proposal:
        raise WitnessProposalError('witness_not_proposed', 'Model could not propose a witness: ' + str(proposal['error']))
    if type(proposal.get('target_line')) is not int or proposal.get('outcome') not in ('true', 'false'):
        raise WitnessProposalError('invalid_witness_schema', 'Witness requires integer target_line and true/false outcome')
    if not any(row['line'] == proposal['target_line'] and row['outcome'] == proposal['outcome']
               for row in uncovered):
        raise WitnessProposalError('witness_goal_not_uncovered', 'Proposed outcome was not uncovered in the baseline')


def propose_inputs(response, originals, directory):
    """Change only complete, existing harness objects in a baseline KTest."""
    proposal = json.loads(response)
    if not isinstance(proposal, dict) or not isinstance(proposal.get('objects'), dict):
        raise ValueError('Witness must name complete KTest objects')
    base = proposal.get('base_ktest')
    available = {path.name: path for path in originals}
    if base not in available:
        raise ValueError('Witness base_ktest is not an existing baseline KTest')
    original = available[base]
    known = {name: bytes.fromhex(value) for name, value in read_ktest(original)}
    replacements = {}
    for name, value in proposal['objects'].items():
        if name not in known or name.startswith('oda_summary_') or not isinstance(value, str):
            raise ValueError('Witness changes an unknown or reserved KTest object')
        data = bytes.fromhex(value)
        if len(data) != len(known[name]):
            raise ValueError('Witness changes KTest object size')
        replacements[name] = data
    if not replacements:
        raise ValueError('Witness must supply at least one harness input object')
    raw = original.read_bytes()
    offset = 9
    def number():
        nonlocal offset
        if offset + 4 > len(raw):
            raise ValueError('Truncated KTest')
        value = struct.unpack('>I', raw[offset:offset + 4])[0]
        offset += 4
        return value
    for _ in range(number()):
        size = number()
        offset += size
    if struct.unpack('>I', raw[5:9])[0] >= 2:
        offset += 8
    header = raw[:offset]
    word = lambda value: struct.pack('>I', value)
    blob = lambda value: word(len(value)) + value
    entries = [(name, replacements.get(name, data)) for name, data in known.items()]
    modified = header + word(len(entries)) + b''.join(
        blob(name.encode()) + blob(data) for name, data in entries)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (hashlib.sha256(modified).hexdigest() + '.ktest')
    path.write_bytes(modified)
    if read_ktest(path) != [(name, data.hex()) for name, data in entries]:
        raise ValueError('Written witness KTest did not round-trip')
    return proposal, path


def output_matches(expected, actual):
    """Compare a proposed concrete output with one observed original exit value."""
    if not isinstance(expected, dict) or not isinstance(expected.get('name'), str):
        return False
    value = next((part for part in actual if part['name'] == expected['name']), None)
    if value is None:
        return False
    if 'bytes_hex' in expected:
        try:
            return value.get('bytes') == list(bytes.fromhex(expected['bytes_hex']))
        except (ValueError, TypeError):
            return False
    if 'is_null' in expected or expected.get('operator') == 'is_null':
        is_null = expected.get('is_null', expected.get('value'))
        if type(is_null) is not bool:
            return False
        if 'is_null' in expected and expected.get('operator') == 'is_null' and expected.get('value') is not is_null:
            return False
        if 'pointer' in value:
            return (value['pointer'] is None) == is_null
        if 'object' in value:
            return is_null is False
        return False
    if 'value' not in value or type(expected.get('value')) is not int:
        return False
    operators = {'==': lambda a,b:a==b, '!=':lambda a,b:a!=b,
                 '<':lambda a,b:a<b, '<=':lambda a,b:a<=b,
                 '>':lambda a,b:a>b, '>=':lambda a,b:a>=b}
    operator = operators.get(expected.get('operator'))
    number = int(value['value'])
    spelling = re.sub(r'\b(const|volatile|restrict)\b', '', value.get('c_type', ''))
    spelling = ' '.join(spelling.split())
    # Use source type evidence, never the sign of the proposed output. Plain
    # char and enum signedness are implementation-defined; do not guess them.
    signed = bool(re.fullmatch(
        r'signed(?: char)?|(?:signed )?(?:short(?: int)?|int|long(?: long)?(?: int)?)|'
        r'int(?:8|16|32|64)_t|ssize_t|ptrdiff_t|intptr_t', spelling))
    if signed:
        width = int(value['width'])
        if not 1 <= width <= 128:
            raise ValueError('Invalid observed integer width')
        number &= (1 << width) - 1
        if number & (1 << (width - 1)):
            number -= 1 << width
    return operator(number,expected['value']) if operator else False


def confirm(candidate, response, baseline_tests, source, build, names, directory,
            clang, klee, klee_root, cflags, source_cflags, environment,
            target, budget, libc='klee'):
    """Confirm one proposed dependency output on an actual original-code call."""
    directory = Path(directory)
    report = dict(status='unverified', candidate=candidate['key'],
                  validation_mode='dependency_local_io', target_binding_checked=False)
    try:
        check_proposal(json.loads(response))
        proposal, test = propose_inputs(response, baseline_tests, directory / 'inputs')
        report.update(proposal=proposal, ktest=str(test))
        expected = proposal.get('expected_observations')
        if not isinstance(expected, list) or not expected:
            raise ValueError('Witness must specify at least one expected dependency output')
        required = {item['channel'] for item in candidate.get(
            'caller_output_obligations', {}).get('required_outputs', [])}
        if required and not any(
                (part.get('name') == 'oda_path_result' and 'return' in required) or
                any(part.get('name') == channel or part.get('name','').startswith(channel + '.')
                    for channel in required if channel != 'return')
                for part in expected if isinstance(part, dict)):
            raise ValueError('Witness output is unrelated to caller-required output channels')
        replay = validate(source, build, [candidate], names, {}, [test], directory / 'original-replay',
                          clang, klee, klee_root, cflags, source_cflags, environment,
                          budget=budget, target=None, libc=libc, original_only=True)
        row = replay['tests'][0] if replay['tests'] else {}
        report['original_replay_status'] = replay.get('status')
        report['original_replay_reason'] = row.get('reason') or replay.get('reason')
        trace_path = directory / 'original-replay' / 'original' / '0' / 'trace.json'
        trace = json.loads(trace_path.read_text()) if trace_path.exists() else []
        if row.get('status') != 'path_checked':
            raise ValueError('Original candidate call or complete entry/exit state not confirmed')
        pairs=local_call_pairs(trace,candidate['key'])
        matched=next((pair for pair in pairs if all(output_matches(part,pair['exit'].get('values',[]))
                                                   for part in expected)),None)
        if matched is None:
            raise ValueError('No complete candidate call matched the proposed dependency output')
        report.update(status='confirmed', original_trace=trace, matched_call=matched,
                      verification_scope='one actual candidate call with paired input and output on a concrete harness input; no target-origin or target-outcome binding, not all-input correctness')
    except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
        report['reason'] = str(exc)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'report.json').write_text(json.dumps(report, indent=2))
    return report
