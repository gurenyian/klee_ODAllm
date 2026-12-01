"""Synthesize a bounded input relation, then verify it against compiled source.

The decimal template is a hypothesis selected by ABI, never a built-in claim
that a function is strtol. No function name, commit, target line, or overflow
threshold is encoded here. A completed original-code miter is mandatory.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from examples.online_summary.predicate_relations import solve_relations


def decimal_spec(candidate, solved, timeout_ms=1000):
    parameters = candidate.get('parameter_declarations', [])
    types = [re.sub(r'\s+', '', p['c_type']) for p in parameters]
    if types != ['int64_t*', 'constchar*', 'size_t', 'constchar**', 'int']:
        return dict(status='unsupported', reason='No verified input template for this ABI')
    if not solved.get('goals'):
        return dict(status='unsupported', reason='No solved caller goal')
    import z3
    names = [p['name'] for p in parameters]
    result_name, end_name = 'out_' + names[0], 'out_' + names[3] + '_at_0'
    observables = candidate['target_relation_analysis']['observables']
    numeric = next((o for o in observables if o['symbol'] == result_name), None)
    if not numeric:
        return dict(status='unsupported', reason='Caller does not expose numeric output')
    max_digits = 1
    while 10 ** (max_digits + 1) - 1 <= numeric['maximum']:
        max_digits += 1
    maximum = 10 ** max_digits - 1
    inventory = {g['query_sha256']: g for g in candidate['target_relation_analysis']['goals']}
    rows, suffixes = [], set()
    for goal in solved['goals']:
        if goal['status'] != 'sat': continue
        query = inventory[goal['query_sha256']]['constraints_smt2']
        end = next((p for p in goal['projections'] if p['symbol'] == end_name), None)
        if not end or end['interval_hull'][0] != end['interval_hull'][1]: continue
        suffix = end['interval_hull'][0]
        if suffix is None or suffix < 0 or suffix > 127 or 48 <= suffix <= 57: continue
        number = z3.Int(result_name)
        solver = z3.Solver(); solver.set(timeout=timeout_ms); solver.from_string(query)
        solver.add(z3.Int('return_value') == 0, number >= 1, number <= maximum,
                   z3.Int(end_name) == suffix)
        # The chosen template terminates immediately after the optional suffix.
        if end_name[:-1] + '1' in query:
            solver.add(z3.Int(end_name[:-1] + '1') == 0)
        status = solver.check()
        row = dict(line=goal['line'], query_sha256=goal['query_sha256'], status=str(status))
        if status == z3.sat:
            bounds = []
            for minimize in (True, False):
                opt = z3.Optimize(); opt.set(timeout=timeout_ms); opt.add(*solver.assertions())
                handle = opt.minimize(number) if minimize else opt.maximize(number)
                checked = opt.check()
                bound = (opt.lower(handle) if minimize else opt.upper(handle)) if checked == z3.sat else None
                bounds.append(bound.as_long() if bound is not None and z3.is_int_value(bound) else None)
            if None in bounds:
                row.update(status='unknown', reason='range optimization incomplete')
            else:
                # Prove that this really is an interval, not just an interval hull.
                negated = z3.Solver(); negated.set(timeout=timeout_ms)
                substitutions = [(z3.Int('return_value'), z3.IntVal(0)),
                                 (z3.Int(end_name), z3.IntVal(suffix))]
                # Caller pointer names are not fixed; set any remaining Boolean
                # nullness atom to true for the nonnull decimal template.
                from z3.z3util import get_vars
                formula = z3.And(*solver.assertions())
                for atom in get_vars(formula):
                    if z3.is_bool(atom): substitutions.append((atom, z3.BoolVal(True)))
                    elif str(atom) == end_name[:-1] + '1': substitutions.append((atom, z3.IntVal(0)))
                formula = z3.simplify(z3.substitute(formula, *substitutions))
                # Extra caller inputs cannot be existentially discarded as though
                # they were guaranteed by the decimal string.
                remaining = [v for v in get_vars(formula) if str(v) != result_name]
                negated.add(number >= bounds[0], number <= bounds[1], z3.Not(formula))
                complete = not remaining and negated.check() == z3.unsat
                text = str(bounds[0]) + (chr(suffix) if suffix else '')
                row.update(numeric_interval=bounds, interval_proved=complete,
                    suffix=suffix, witness=text,
                    relation={'return': 0, '*' + names[0]: 'decimal_value(input[0:digits])',
                              '*' + names[3]: names[1] + ' + digits'},
                    constraints_smt2=solver.to_smt2())
                suffixes.add(suffix)
        rows.append(row)
    if not any(r.get('interval_proved') for r in rows):
        return dict(status='unsupported', reason='No complete decimal preimage interval', goals=rows)
    # Demand-driven proof domain: the shortest feasible spelling for each
    # target path. Longer or differently formatted inputs take exact fallback.
    counts = sorted({len(str(r['numeric_interval'][0])) for r in rows if r.get('interval_proved')})
    bases = {site.get('constant_arguments', {}).get(names[4])
             for goal in candidate['target_relation_analysis']['goals'] for site in goal['call_sites']}
    bases = sorted(bases) if bases and bases <= {0, 10} else [0, 10]
    for row in rows:
        if row.get('interval_proved'):
            low, high = row['numeric_interval']
            row['summary_interval'] = [low, min(high, 10**len(str(low))-1)]
    return dict(version=1, status='hypothesis_requires_original_miter', kind='bounded_positive_decimal',
        parameters=names, digit_count=[min(counts), max(counts)], digit_counts=counts,
        numeric_maximum=maximum, bases=bases, requires_suffix=0 not in suffixes,
        suffix_bytes=sorted(suffixes - {0}), goals=rows,
        guard='nonnull pointers; nonzero leading decimal digit; bounded decimal prefix; optional one-byte suffix',
        fallback='byte-identical original body for every input outside the guard',
        semantic_origin='ABI-selected hypothesis; caller ranges are SMT-derived; parser relation must pass original compiled-code miter',
        source_sha256=hashlib.sha256(candidate['source'].encode()).hexdigest())


def prepare(candidate, feedback, directory=None):
    solved = solve_relations(candidate, feedback)
    candidate['solved_output_relations'] = solved
    spec = decimal_spec(candidate, solved)
    candidate['input_relation_spec'] = spec
    if directory is not None:
        Path(directory).mkdir(parents=True, exist_ok=True)
        for name, content in (('output-relations.json', solved), ('input-relation.json', spec)):
            (Path(directory) / name).write_text(json.dumps(content, indent=2), encoding='utf-8')
    return spec


def generate_decimal_body(candidate, spec, trace=False):
    if spec.get('kind') != 'bounded_positive_decimal':
        raise ValueError('Unsupported input relation')
    result, text, length, end, base = spec['parameters']
    digits = spec['digit_count'][1]
    bases = ' || '.join('BASE == '+str(b) for b in spec['bases'])
    counts = ' | '.join('(oda_count == '+str(n)+')' for n in spec['digit_counts'])
    required = 'oda_suffix && ' if spec['requires_suffix'] else ''
    def disjoint(a, size_a, b, size_b):
        return ('((uintptr_t)('+a+') >= (uintptr_t)('+b+') ? '
                '(uintptr_t)('+a+') - (uintptr_t)('+b+') >= ('+size_b+') : '
                '(uintptr_t)('+b+') - (uintptr_t)('+a+') >= ('+size_a+'))')
    nonalias = ' && '.join((disjoint(result, 'sizeof(*'+result+')', text, length),
        disjoint(end, 'sizeof(*'+end+')', text, length),
        disjoint(result, 'sizeof(*'+result+')', end, 'sizeof(*'+end+')')))
    suffix = ' | '.join('(oda_last == ' + str(c) + ')' for c in spec['suffix_bytes']) or '0'
    marker = ('\n#ifdef ODA_POLICY\n                klee_print_expr(' +
              json.dumps('ODA_RELATION_FAST ' + candidate['key']) + ', oda_value);\n#endif\n'
              if trace else '')
    # Output writes occur only after all reads; fallback remains exactly the
    # original implementation. The verifier checks the active guard domain.
    return '''{
    if (TEXT && RESULT && END && (BASES) && LENGTH >= 1 && LENGTH <= MAXLEN && NONALIAS) {
#if defined(ODA_POLICY) || defined(ODA_RELATION_VERIFY)
        extern uintptr_t klee_oda_memory_domain(const void *, size_t, int);
        if ((uintptr_t)RESULT % __alignof__(*RESULT) ||
            (uintptr_t)END % __alignof__(*END)) goto oda_decimal_fallback;
        uintptr_t oda_text_object = klee_oda_memory_domain(TEXT, LENGTH, 0);
        uintptr_t oda_result_object = klee_oda_memory_domain(RESULT, sizeof(*RESULT), 1);
        uintptr_t oda_end_object = klee_oda_memory_domain(END, sizeof(*END), 1);
        if (!oda_text_object || !oda_result_object || !oda_end_object ||
            oda_text_object == oda_result_object || oda_text_object == oda_end_object ||
            oda_result_object == oda_end_object) goto oda_decimal_fallback;
#else
        goto oda_decimal_fallback;
#endif
        size_t oda_count, oda_i;
        unsigned int oda_suffix, oda_bad;
        unsigned char oda_last = (unsigned char)TEXT[LENGTH - 1];
        int64_t oda_value = 0;
        oda_suffix = SUFFIX;
        oda_count = LENGTH - oda_suffix;
        if (REQUIRED (COUNTS)) {
            oda_bad = (unsigned int)(TEXT[0] < '1') | (unsigned int)(TEXT[0] > '9');
            for (oda_i = 0; oda_i < oda_count; ++oda_i) {
                unsigned char oda_c = (unsigned char)TEXT[oda_i];
                oda_bad |= (unsigned int)(oda_c < '0') | (unsigned int)(oda_c > '9');
            }
            if (!oda_bad) {
                for (oda_i = 0; oda_i < oda_count; ++oda_i)
                    oda_value = oda_value * 10 + (TEXT[oda_i] - '0');
                MARKER
                *RESULT = oda_value;
                if (END) *END = TEXT + oda_count;
                return 0;
            }
        }
    }
    oda_decimal_fallback: ;
    ORIGINAL
}'''.replace('MAXLEN', str(digits + 1)).replace('BASES', bases).replace('NONALIAS', nonalias).replace(
        'COUNTS', counts).replace('REQUIRED', required).replace(
        'SUFFIX', suffix).replace('MARKER', marker).replace('TEXT', text).replace('RESULT', result).replace(
        'LENGTH', length).replace('BASE', base).replace('END', end).replace('ORIGINAL', candidate['original_body'])


def verify_decimal(candidate, spec, source, build, names, directory, clang, klee,
                   klee_root, cflags=(), source_cflags=None, budget=45):
    """Compile the real TU plus a miter; link cached *original* dependency objects.

    A symbolic length covers every template length in one run. A timeout,
    external concretization, unfinished path or error is never a certificate.
    This checks disjoint caller-owned input/output objects, not arbitrary aliases.
    """
    started = time.monotonic(); directory = Path(directory); directory.mkdir(parents=True, exist_ok=True)
    report = dict(status='unverified', scope='bounded nonaliasing decimal relation; original compiler-active TU/dependencies',
                  budget_seconds=budget, candidate=candidate['key'])
    def finish():
        report['seconds'] = time.monotonic() - started
        (directory / 'verification.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        return report
    if spec.get('kind') != 'bounded_positive_decimal':
        report.update(reason='No supported input relation'); return finish()
    try:
        raw = (source / candidate['file']).read_bytes()
        if raw[candidate['body_begin']:candidate['body_end']].decode() != candidate['original_body']:
            raise ValueError('Candidate source changed since AST extraction')
        body = generate_decimal_body(candidate, spec)
        maxdigits = spec['digit_count'][1]
        prefix = candidate['source'][:candidate['source'].index(candidate['original_body'])]
        declaration = re.sub(r'\b' + re.escape(candidate['name']) + r'\b', 'oda_relation_summary', prefix)
        suffix_test = ' | '.join('(buf[n] == ' + str(c) + ')' for c in spec['suffix_bytes']) or '0'
        # No replacement of macros or helper behavior: include the original TU.
        code = '#include <klee/klee.h>\n#include "' + str((source / candidate['file']).resolve()) + '"\n'
        code += declaration + body + '''
static void oda_check(size_t n, int base, int with_suffix) {
    char buf[MAXBUF]; size_t i, len; int null_end = 0;
    int64_t a, b; const char *ea = buf, *eb = buf; int ra, rb;
    klee_make_symbolic(buf, sizeof(buf), "relation_bytes");
    klee_make_symbolic(&a, sizeof(a), "relation_prior_output"); b = a;
    for(i=0; i<n; ++i) {
        klee_assume(buf[i] >= (i == 0 ? '1' : '0')); klee_assume(buf[i] <= '9');
    }
    if (with_suffix) klee_assume(SUFFIX_TEST);
    len = n + with_suffix; buf[len] = 0;
    ra = ORIGINAL(&a, buf, len, null_end ? 0 : &ea, base);
    rb = oda_relation_summary(&b, buf, len, null_end ? 0 : &eb, base);
    klee_assert(ra == rb); klee_assert(a == b); klee_assert(ea == eb);
    klee_assert(ra == 0);
    return;
}
'''.replace('MAXBUF', str(maxdigits+2)).replace(
            'SUFFIX_TEST', suffix_test).replace('ORIGINAL', candidate['name'])
        combinations = [(n, b, s) for n in spec['digit_counts'] for b in spec['bases']
                        for s in ([1] if spec['requires_suffix'] else [0, 1])]
        code += ('int main(void) { unsigned choice; klee_make_symbolic(&choice, sizeof(choice), "relation_domain"); '
                 'klee_assume(choice < '+str(len(combinations))+'); switch (choice) {\n')
        for index, (n, b, s) in enumerate(combinations):
            code += f'case {index}: oda_check({n}, {b}, {s}); break;\n'
        code += '} return 0; }\n'
        path = directory / 'miter.c'; path.write_text(code, encoding='utf-8')
        (directory / 'body.c').write_text(body, encoding='utf-8')
        flags = (source_cflags or {}).get(candidate['file'], cflags)
        commands = []
        def run(args, name):
            remaining = budget - (time.monotonic()-started)
            if remaining <= 0: raise subprocess.TimeoutExpired(args, budget)
            commands.append(list(map(str, args)))
            environment = dict(os.environ)
            runtime = klee_root / 'lib/klee/runtime'
            if runtime.is_dir(): environment.setdefault('KLEE_RUNTIME_LIBRARY_PATH', str(runtime))
            result = subprocess.run(list(map(str, args)), capture_output=True, text=True,
                                    timeout=remaining, env=environment)
            (directory / (name+'.stdout')).write_text(result.stdout, encoding='utf-8')
            (directory / (name+'.stderr')).write_text(result.stderr, encoding='utf-8')
            if result.returncode: raise ValueError(name + ': ' + result.stderr[-1500:])
            return result
        run([clang, *flags, '-DODA_RELATION_VERIFY', '-I'+str(klee_root/'include'), '-O0', '-g', '-emit-llvm',
             '-c', path, '-o', directory/'miter.bc'], 'compile')
        objects = []
        for index, name in enumerate(names):
            if name == candidate['file'] or name.endswith('harness.c'): continue
            obj = build / 'original-cache' / (str(index) + '.bc')
            if not obj.is_file(): obj = build / ('baseline-' + str(index) + '.bc')
            if not obj.is_file():
                raise ValueError('Missing original cached bitcode: ' + str(obj))
            objects.append(obj)
        run(['llvm-link-13', directory/'miter.bc', *objects, '-o', directory/'linked.bc'], 'link')
        run(['opt-13', '-internalize', '-internalize-public-api-list=main', '-globaldce',
             directory/'linked.bc', '-o', directory/'proof.bc'], 'opt')
        remaining = max(1, int(budget-(time.monotonic()-started)-2))
        execution = run([klee, '--libc=uclibc', '--external-calls=concrete',
            '--external-call-warnings=all', '--max-memory=1500',
            '--max-time='+str(remaining)+'s', '--max-solver-time=15s',
            '--output-dir='+str(directory/'klee'), directory/'proof.bc'], 'klee')
        log = execution.stderr
        errors = [p.name for p in (directory/'klee').glob('*.err')]
        from oda_commit import read_ktest
        counterexamples = []
        for error in errors[:4]:
            test = directory/'klee'/(error.split('.',1)[0]+'.ktest')
            if test.is_file() and '.assert.' in error:
                counterexamples.append(dict(error=error, test=str(test), objects=read_ktest(test),
                    detail=(directory/'klee'/error).read_text(errors='replace')[:1800]))
        partial = re.search(r'partially completed paths = (\d+)', log)
        completed = re.search(r'completed paths = (\d+)', log)
        external = re.findall(r'calling external: (\w+)\(', log)
        report.update(errors=errors, counterexamples=counterexamples, external_calls=external, partial_paths=int(partial[1]) if partial else None,
                      completed_paths=int(completed[1]) if completed else None, commands=commands,
                      body_sha256=hashlib.sha256(body.encode()).hexdigest())
        if errors or not completed or int(completed[1]) == 0 or (partial and int(partial[1])) or set(external) - {'ioctl'} or any(
                token in log for token in ('HaltTimer', 'halting execution', 'Query timed out')):
            report.update(status='rejected', reason='Miter did not finish without errors or unsupported effects')
        else:
            report.update(status='verified', original_source_sha256=hashlib.sha256(
                (source/candidate['file']).read_bytes()).hexdigest(), all_template_lengths=True,
                verified_digit_counts=spec['digit_counts'], verified_bases=spec['bases'],
                limitations=['nonaliasing input and output objects (enforced by summary guard)',
                             'return, output, end pointer relation; not a complete global/TLS effect proof'],
                runtime_external_allowlist=['ioctl for uclibc stdio startup'])
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report.update(status='unverified', reason=str(exc)[-1800:])
    return finish()


def synthesize(candidate, feedback, source, build, names, directory, clang, klee,
               klee_root, cflags=(), source_cflags=None, budget=45):
    """Production entry: inverse -> spec -> code -> original miter -> certificate.

    Failure retains a concrete diagnostic for the existing LLM repair route.
    No summary body leaves this function without a completed bounded proof.
    """
    started = time.monotonic()
    spec = prepare(candidate, feedback, directory)
    if spec.get('kind') != 'bounded_positive_decimal':
        return None, time.monotonic()-started, spec.get('reason')
    remaining = budget - (time.monotonic()-started)
    if remaining < 1:
        return None, time.monotonic()-started, 'Input relation budget exhausted'
    verification = verify_decimal(candidate, spec, source, build, names, Path(directory)/'verification',
        clang, klee, klee_root, cflags, source_cflags, budget=remaining)
    candidate['input_relation_verification'] = verification
    spec['verification'] = verification
    spec['status'] = 'bounded_verified' if verification['status'] == 'verified' else 'unverified'
    (Path(directory)/'input-relation.json').write_text(json.dumps(spec, indent=2), encoding='utf-8')
    if verification['status'] != 'verified':
        return None, time.monotonic()-started, verification.get('reason', 'Input relation validation incomplete')
    return generate_decimal_body(candidate, spec, trace=True), time.monotonic()-started, None
