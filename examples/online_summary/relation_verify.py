"""Verify compiled relation IR against the real TU, retaining counterexamples."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import struct
import time

from examples.online_summary.relation_spec import Compiler, SpecError


def declaration(candidate, name):
    prefix = candidate['source'][:candidate['source'].index(candidate['original_body'])]
    return re.sub(r'\b'+re.escape(candidate['name'])+r'\b', name, prefix)


def miter_source(candidate, spec, source, phase='full', replay_cases=None):
    compiler = Compiler(candidate, spec)
    body = compiler.compile(proof=True,guard_trace=phase=='guard')
    lines = ['#define ODA_RELATION_VERIFY 1', '#include <stdint.h>', '#include <stddef.h>', '#include <stdlib.h>',
             '#include <klee/klee.h>', '#include '+json.dumps(str((source/candidate['file']).resolve())),
             'static int oda_rel_hit;']
    # Prevent opt from merging distinct diagnostic string addresses into a
    # symbolic pointer that KLEE's string API cannot accept.
    lines += ['static __attribute__((noinline)) void oda_rel_guard_reject_'+str(i)+
              '(void) { klee_print_expr("'+check['marker']+'", 1); }'
              for i,check in enumerate(compiler.guard_checks)]
    lines += [declaration(candidate, 'oda_rel_summary')+body]
    # Enumerate object sizes, rather than allowing KLEE to concretize symbolic
    # malloc sizes. Every size up to the declared bound has its own proof path.
    maximum = max([m['max'] for m in compiler.memory.values()] or [1])
    lines += ['static void *oda_rel_alloc(size_t n, size_t unit) {', 'switch(n) {']
    for n in range(maximum+1):
        lines.append('case '+str(n)+': return malloc('+str(n)+' * unit);')
    lines += ['default: klee_abort(); return 0;', '}', '}', 'int main(void) {']
    cases=[dict(case.get('objects',[])) for case in (replay_cases or [])]
    if cases:
        lines += ['unsigned oda_rel_case;',
            'klee_make_symbolic(&oda_rel_case,sizeof(oda_rel_case),"regression_case");',
            'klee_assume(oda_rel_case < '+str(len(cases))+');']
    def bind_input(expression, size, name):
        for i,case in enumerate(cases):
            if name not in case:
                raise SpecError('Historical counterexample lacks input object: '+name)
            data=bytes.fromhex(case[name])
            lines.append('if (oda_rel_case == '+str(i)+') {')
            lines.append('if (('+size+') != '+str(len(data))+') return 0;')
            for j,value in enumerate(data):
                lines.append('klee_assume(((unsigned char *)('+expression+'))['+str(j)+'] == '+str(value)+');')
            lines.append('}')
    parameters = candidate['parameter_declarations']
    for p in parameters:
        name = p['name']; t = compiler.types[name]
        if not t['depth']:
            lines += [p['c_type']+' '+name+';', 'klee_make_symbolic(&'+name+', sizeof('+name+'), '+json.dumps('input_'+name)+');']
            bind_input('&'+name,'sizeof('+name+')','input_'+name)
    # These are the executable scalar part of the summary guard, not extra
    # assumptions from a desired branch. Inputs outside it retain original.
    for name,bound in compiler.scalars.items():
        lines.append('if ('+name+' < '+compiler.expr(bound['min'])+' || '+name+' > '+compiler.expr(bound['max'])+') return 0;')
    extents = {}
    for name, memory in compiler.memory.items():
        extent = 'oda_rel_n_'+name; extents[name] = extent
        lines += ['ptrdiff_t '+extent+' = '+compiler.scalar_expr(memory['extent'])+';',
                  'if ('+extent+' < 0 || '+extent+' > '+str(memory['max'])+') return 0;']
    for name,memory in compiler.memory.items():
        t = compiler.types[name]
        if t['depth'] != 1: continue
        for prefix in ('a_', 'b_'):
            lines.append(t['base']+' *'+prefix+name+' = ('+t['base']+' *)oda_rel_alloc('+extents[name]+', sizeof('+t['base']+'));')
        lines += ['klee_make_symbolic(a_'+name+', '+extents[name]+' * sizeof(*a_'+name+'), '+json.dumps('memory_'+name)+');']
        bind_input('a_'+name,extents[name]+' * sizeof(*a_'+name+')','memory_'+name)
        lines += ['for (size_t j=0; j<(size_t)'+extents[name]+'; ++j) b_'+name+'[j] = a_'+name+'[j];']
    for name,memory in compiler.memory.items():
        t = compiler.types[name]
        if t['depth'] != 2: continue
        slot_type = ('const ' if t['const'] else '')+t['base']+' *'
        lines += [slot_type+'a_'+name+';',
                  'klee_make_symbolic(&a_'+name+', sizeof(a_'+name+'), '+json.dumps('prior_pointer_'+name)+');']
        bind_input('&a_'+name,'sizeof(a_'+name+')','prior_pointer_'+name)
        lines += [slot_type+'b_'+name+' = a_'+name+';']
    def arguments(prefix):
        return ', '.join(('&' if compiler.types[p['name']]['depth']==2 else '')+prefix+p['name']
                         if compiler.types[p['name']]['depth'] else p['name'] for p in parameters)
    result = compiler.result_type
    lines += ['oda_rel_hit = 0;', (result+' rb = ' if result!='void' else '')+'oda_rel_summary('+arguments('b_')+');',
              'if (!oda_rel_hit) return 0;']
    if phase=='guard':
        lines += ['klee_assert(0 && "ODA_GUARD_WITNESS");', 'return 0;', '}']
        return '\n'.join(lines)+'\n'
    lines += [(result+' ra = ' if result!='void' else '')+candidate['name']+'('+arguments('a_')+');']
    if result != 'void':
        if '*' in result:
            # Normalize to the input objects, never compare clone addresses.
            comparisons = ['(ra == 0 && rb == 0)']
            for name,t in compiler.types.items():
                if t['depth']==1:
                    comparisons.append('((uintptr_t)ra - (uintptr_t)a_'+name+' == (uintptr_t)rb - (uintptr_t)b_'+name+')')
            lines.append('klee_assert('+ ' || '.join(comparisons)+');')
        else:
            # Fresh observation variables are exactly bound, giving concrete
            # expected/actual values in an assertion counterexample KTest.
            lines += [result+' observed_original, observed_summary;',
                'klee_make_symbolic(&observed_original,sizeof(observed_original),"observed_original");',
                'klee_make_symbolic(&observed_summary,sizeof(observed_summary),"observed_summary");',
                'klee_assume(observed_original == ra); klee_assume(observed_summary == rb);',
                'klee_assert(ra == rb);']
    for name,t in compiler.types.items():
        if t['depth']==1:
            if not t['const']:
                for side in ('a','b'):
                    observed='oda_rel_observed_'+side+'_'+name
                    lines += [t['base']+' *'+observed+' = ('+t['base']+' *)oda_rel_alloc('+extents[name]+',sizeof(*'+side+'_'+name+'));',
                        'klee_make_symbolic('+observed+','+extents[name]+' * sizeof(*'+observed+'),'+
                        json.dumps(('observed_original_' if side=='a' else 'observed_summary_')+name)+');',
                        'for (size_t j=0; j<(size_t)'+extents[name]+'; ++j) klee_assume('+observed+'[j] == '+side+'_'+name+'[j]);']
            lines.append('for (size_t j=0; j<(size_t)'+extents[name]+'; ++j) klee_assert(a_'+name+'[j] == b_'+name+'[j]);')
        elif t['depth']==2:
            target = compiler.memory[name]['points_to']
            lines += ['klee_assert(a_'+name+' == b_'+name+' || (a_'+name+' && b_'+name+' && '+
                '(uintptr_t)a_'+name+' - (uintptr_t)a_'+target+' == (uintptr_t)b_'+name+' - (uintptr_t)b_'+target+'));']
    lines += ['return 0;', '}']
    return '\n'.join(lines)+'\n'


PURE_RUNTIME = {'strlen', 'strnlen', 'memcmp', 'strcmp', 'strncmp', 'memchr',
                'memcpy', 'memmove', 'memset', '__ctype_b_loc', '__ctype_tolower_loc',
                '__ctype_toupper_loc', 'tolower', 'toupper', 'isspace', 'isdigit',
                '__assert_fail', '__assert_rtn'}


def localize_counterexamples(candidate, spec, examples):
    """Concrete summary values + syntactic dependency cone, not a source proof."""
    bindings={b['name']: b for b in spec.get('lets', [])}
    def references(node):
        if isinstance(node,str): return {node} & bindings.keys()
        if isinstance(node,list):
            return set().union(*(references(x) for x in node)) if node else set()
        if isinstance(node,dict):
            return set().union(*(references(x) for x in node.values())) if node else set()
        return set()
    source=candidate.get('original_body','').splitlines()
    positions=set()
    for i,line in enumerate(source):
        if re.search(r'\b(break|continue|return|while|for)\b',line):
            positions.update(range(max(0,i-2),min(len(source),i+2)))
    excerpts=[dict(body_line=i+1,code=source[i]) for i in sorted(positions)]
    result=[]
    for example in examples:
        detail=example.get('detail','')
        outputs=[]
        for w in spec.get('writes',[]):
            if 'a_'+w['pointer'] in detail: outputs.append(w)
        expressions=[w['value'] for w in outputs]
        if 'ra == rb' in detail: expressions.append(spec.get('result'))
        if not expressions:
            expressions=[w['value'] for w in spec.get('writes',[])]+[spec.get('result')]
        needed=references(expressions)
        while True:
            expanded=needed | set().union(*(references(bindings[n]['value']) for n in needed))
            if expanded==needed:break
            needed=expanded
        values={r['name']:r for r in example.get('decoded',[])}
        result.append(dict(failed_output_writes=outputs,
            summary_dependency_cone=[dict(binding=bindings[n],
                concrete_value=values.get('summary_let_'+n)) for n in bindings if n in needed],
            observed_outputs=[v for n,v in values.items() if n.startswith('observed_')],
            source_control_excerpts=excerpts,
            scope='Actual KTest intermediate values; syntactic summary dependencies and source excerpts. Root cause requires source reasoning; these are not inferred input assumptions.'))
    return result


def instrument_effects(ir):
    """Reject *executed* unmodeled effects in original code during the miter.

    Instrumentation only affects verification. It never becomes a summary and
    does not erase an error/global effect to make a candidate pass.
    """
    definitions = set(re.findall(r'^define\b[^\n]*?@([\w.$]+)\(', ir, re.M))
    globals_ = set()
    for match in re.finditer(r'^@([\w.$]+)\s*=\s*(.*)$', ir, re.M):
        if not re.search(r'\bconstant\b', match[2]) and not match[1].startswith(('llvm.', 'oda_rel_')):
            globals_.add(match[1])
    lines, sites, function = [], [], None
    for line in ir.splitlines():
        definition = re.match(r'^define\b.*?@([\w.$]+)\(', line)
        if definition: function = definition[1]
        reason = None
        # Generated driver and relation cannot contain arbitrary operations;
        # their UB/memory errors are still checked by sanitizers and KLEE.
        original = function and function != 'main' and not function.startswith('oda_rel_')
        if original and line.startswith(' ') and not line.lstrip().startswith(';'):
            mutable = globals_ & set(re.findall(r'@([\w.$]+)', line))
            calls = re.findall(r'\b(?:call|invoke)\b[^@\n]*@([\w.$]+)\(', line)
            unknown = [n for n in calls if n not in definitions and n not in PURE_RUNTIME
                       and not n.startswith(('llvm.', '__ubsan_handle_'))]
            if mutable: reason = 'mutable global state: '+', '.join(sorted(mutable))
            elif unknown: reason = 'unmodeled external call: '+', '.join(unknown)
            elif re.search(r'\b(?:call|invoke)\b[^@\n]*%[\w.]+\(', line): reason = 'indirect call'
            elif re.search(r'\b(?:volatile|atomicrmw|cmpxchg|asm)\b', line): reason = 'volatile/atomic/assembly'
        # KLEE versions differ in sanitizer runtime handling: make UB always
        # fail explicitly, in the original and generated calculation alike.
        if function and re.search(r'\bcall\b.*@__ubsan_handle_', line): reason = 'undefined C arithmetic'
        if reason:
            if reason == 'undefined C arithmetic':
                lines.append('  call void @klee_abort()')
            else:
                lines.append('  call void @oda_rel_unsupported_effect()')
            sites.append(dict(function=function, reason=reason, instruction=line.strip()))
        lines.append(line)
        if line == '}': function = None
    if '@klee_abort(' not in ir:
        lines.append('declare void @klee_abort()')
    if any(site['reason'] != 'undefined C arithmetic' for site in sites):
        # A distinct stack frame distinguishes a verifier limitation from UB
        # or an observable mismatch. noinline survives proof normalization.
        lines += ['define internal void @oda_rel_unsupported_effect() noinline {',
                  '  call void @klee_abort()', '  ret void', '}']
    return '\n'.join(lines)+'\n', sites


def verify(candidate, spec, source, build, names, directory, clang, klee, klee_root,
           cflags=(), source_cflags=None, budget=45, phase='full', replay_cases=None, solver_timeout=10):
    start = time.monotonic(); directory = Path(directory); directory.mkdir(parents=True, exist_ok=True)
    source, build, klee_root = Path(source), Path(build), Path(klee_root)
    report = dict(status='unverified', candidate=candidate['key'], budget_seconds=budget,phase=phase,
        scope='bounded valid disjoint parameter objects; all parameter bytes, return and pointer offsets; no executed unmodeled effects',
        runtime_domain=dict(required=bool(spec.get('memory')), mechanism='klee_oda_memory_domain_v1',
            checks=['live object and offset', 'readable extent', 'write permission', 'alignment', 'distinct objects'],
            unknown='original fallback without assumptions', observed_entry_sizes_are_universal=False),
        commands=[], spec_sha256=hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest())
    def finish():
        report['seconds'] = time.monotonic()-start
        (directory/'verification.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        return report
    try:
        if phase not in {'full','guard','regression'}: raise SpecError('Unknown verification phase')
        if phase=='regression' and not replay_cases: raise SpecError('Regression needs historical counterexamples')
        raw = (source/candidate['file']).read_bytes()
        if raw[candidate['body_begin']:candidate['body_end']].decode() != candidate['original_body']:
            raise SpecError('Original source changed since candidate extraction')
        code = miter_source(candidate,spec,source,phase,replay_cases)
        if phase=='guard':
            compiler=Compiler(candidate,spec);compiler.compile(proof=True,guard_trace=True)
            report['guard_checks']=compiler.guard_checks
            report['guard_specification']={k:spec.get(k) for k in ('scalars','memory','guard','lets','requires')}
        if phase=='regression': report['historical_case_count']=len(replay_cases)
        (directory/'miter.c').write_text(code,encoding='utf-8')
        flags = (source_cflags or {}).get(candidate['file'],cflags)
        environment = dict(os.environ, KLEE_RUNTIME_LIBRARY_PATH=str(klee_root/'lib/klee/runtime'))
        def run(args,label,allow_failure=False):
            args = list(map(str,args)); report['commands'].append(args)
            remaining = budget - (time.monotonic()-start)
            if remaining <= 0: raise subprocess.TimeoutExpired(args,budget)
            try:
                result = subprocess.run(args,capture_output=True,text=True,timeout=remaining,env=environment)
            except subprocess.TimeoutExpired as exc:
                for stream in ('stdout','stderr'):
                    output=getattr(exc,stream,None) or ''
                    if isinstance(output,bytes): output=output.decode(errors='replace')
                    (directory/(label+'.'+stream)).write_text(output,encoding='utf-8')
                raise
            (directory/(label+'.stdout')).write_text(result.stdout,encoding='utf-8')
            (directory/(label+'.stderr')).write_text(result.stderr,encoding='utf-8')
            if result.returncode and not allow_failure:
                report['failure_kind']='compile_error' if label=='compile' else 'verification_setup_error'
                raise SpecError(label+': '+result.stderr[-2500:])
            return result
        run([clang,*flags,'-std=gnu11','-I'+str(klee_root/'include'),'-O0','-g',
             '-Xclang','-disable-O0-optnone',
             '-fsanitize=signed-integer-overflow,integer-divide-by-zero,shift',
             '-emit-llvm','-c',directory/'miter.c','-o',directory/'miter.bc'],'compile')
        objects=[]
        for index,name in enumerate(names):
            if name==candidate['file'] or name.endswith('harness.c'): continue
            path=build/'original-cache'/(str(index)+'.bc')
            if not path.is_file(): path=build/('baseline-'+str(index)+'.bc')
            if not path.is_file(): raise SpecError('Original dependency bitcode missing: '+str(path))
            objects.append(path)
        run(['llvm-link-13',directory/'miter.bc',*objects,'-o',directory/'linked.bc'],'link')
        run(['opt-13','-internalize','-internalize-public-api-list=main','-globaldce',
             directory/'linked.bc','-o',directory/'live.bc'],'dce')
        run(['llvm-dis-13',directory/'live.bc','-o',directory/'live.ll'],'disassemble')
        audited, sites = instrument_effects((directory/'live.ll').read_text())
        report['effect_checks']=sites
        (directory/'checked.ll').write_text(audited,encoding='utf-8')
        run(['llvm-as-13',directory/'checked.ll','-o',directory/'checked.bc'],'assemble')
        # Verification-only normalization reduces avoidable branches in BOTH
        # sides. The A/B/C execution modules retain their frozen build flags.
        run(['opt-13','-O1',directory/'checked.bc','-o',directory/'proof.bc'],'normalize')
        report['proof_normalization']='LLVM opt -O1 after effect instrumentation; benchmark configuration unchanged'
        remaining=max(1,int(budget-(time.monotonic()-start)-1))
        execution=run([klee,'--libc=uclibc','--external-calls=concrete','--external-call-warnings=all','--exit-on-error',
             '--max-memory=1500','--max-time='+str(remaining)+'s','--max-solver-time='+str(solver_timeout)+'s',
             '--output-dir='+str(directory/'klee'),directory/'proof.bc'],'klee',allow_failure=True)
        log=execution.stderr
        errors=sorted(p.name for p in (directory/'klee').glob('*.err'))
        from oda_commit import read_ktest
        examples=[]
        unreadable=[]
        for error in errors[:6]:
            if error.endswith('.solver.err'):
                # A solver witness does not establish a behavioral counterexample.
                continue
            test=directory/'klee'/(error.split('.',1)[0]+'.ktest')
            if test.is_file():
                try:
                    objects=read_ktest(test)
                except (OSError,ValueError,struct.error) as exc:
                    unreadable.append(dict(test=str(test),error=type(exc).__name__+': '+str(exc)))
                    continue
                decoded=[]
                for n,h in objects:
                    row=dict(name=n,hex=h)
                    if len(h)<=16:
                        row.update(unsigned=int.from_bytes(bytes.fromhex(h),'little'),
                            signed=int.from_bytes(bytes.fromhex(h),'little',signed=True))
                    if n.startswith('memory_'):
                        row['bytes']=list(bytes.fromhex(h))
                        row['text']=bytes.fromhex(h).decode('ascii',errors='backslashreplace')
                    decoded.append(row)
                examples.append(dict(error=error,test=str(test),objects=objects,decoded=decoded,
                    detail=(directory/'klee'/error).read_text(errors='replace')[:1600]))
        complete=re.search(r'(?<!partially )completed paths = (\d+)',log)
        partial=re.search(r'partially completed paths = (\d+)',log)
        external=re.findall(r'calling external: (\w+)\(',log)
        report.update(exit_code=execution.returncode,completed_paths=int(complete[1]) if complete else 0,
            partial_paths=int(partial[1]) if partial else None,errors=errors,counterexamples=examples,
            fast_path_hits=log.count('ODA_RELATION_PROOF_HIT'),external_calls=external,
            counterexample_read_errors=unreadable,
            original_source_sha256=hashlib.sha256(raw).hexdigest())
        report['localization']=localize_counterexamples(candidate,spec,examples)
        if phase=='guard':
            report['rejected_checks']=[dict(check,hits=log.count(check['marker']+':'))
                for check in report['guard_checks'] if check['marker']+':' in log]
        if unreadable:
            report.update(status='unverified',failure_kind='counterexample_artifact_error',
                reason='Counterexample file could not be decoded; retain logs and rerun or reduce proof domain')
        elif phase=='guard' and examples and all('ODA_GUARD_WITNESS' in e['detail'] for e in examples):
            report.update(status='reachable',witnesses=examples,counterexamples=[],localization=[],
                reason='Concrete applicability witness; does not establish behavior equivalence')
        elif errors and all(e.endswith('.solver.err') for e in errors):
            report.update(status='unverified',failure_kind='solver_timeout',
                reason='Solver could not finish a proof query; no behavioral counterexample',
                counterexamples=[],localization=[])
        elif errors:
            details = [(directory/'klee'/e).read_text(errors='replace') for e in errors]
            unsupported = all('oda_rel_unsupported_effect' in detail for detail in details)
            report.update(status='unverified' if unsupported else 'rejected',
                failure_kind='unsupported_effect' if unsupported else 'behavior_or_safety_error',
                reason='Executed effect outside the verifier model; refine applicability or model the effect'
                if unsupported else 'Observable mismatch or invalid memory/arithmetic')
        elif execution.returncode or not complete or not int(complete[1]) or not partial or int(partial[1]) or set(external)-{'ioctl'} or any(
                token in log for token in ('HaltTimer','halting execution','Query timed out','concretized symbolic')):
            report.update(status='unverified',failure_kind='incomplete_proof',reason='Incomplete symbolic proof or unsupported runtime call')
        elif phase=='regression':
            report.update(status='regression_passed',reason='Historical inputs agree or use original fallback; not a full proof')
        elif not report['fast_path_hits']:
            report.update(status='rejected',failure_kind='empty_guard',reason='Empty or unreachable summary guard')
        else:
            report.update(status='verified',limitations=['finite bounds, disjoint objects and scalar integer types',
                'pointer output prior bits are symbolic; complex pointer graphs are unsupported',
                'pure libc helpers use the configured KLEE runtime, including its locale',
                'this proves the declared relation, not a measured speed improvement'])
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        report.update(failure_kind='budget_exhausted' if isinstance(exc,subprocess.TimeoutExpired) else report.get('failure_kind','verification_setup_error'),
                      reason=type(exc).__name__+': '+str(exc)[-2500:])
    return finish()
