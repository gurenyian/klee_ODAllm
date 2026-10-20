"""Frozen multi-commit dependency-selection pilot. Windows: fetch/generate; WSL: build/run."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import random
import shlex
import shutil
import subprocess
import tarfile
import time
import urllib.request
from source_cache import ensure_source

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'evidence/multicommit-policy-20261019'
WORK = Path(os.environ.get('ODA_WORK_ROOT','/tmp/klee-odallm')) / 'multicommit-policy-20261019'
KROOT = Path(os.environ.get('ODA_KLEE_ROOT','/snap/klee/current/usr/local'))
KLEE_BIN = os.environ.get('ODA_KLEE_BIN','/snap/bin/klee')
CASES = [
    dict(id='int64', sha='1e9bbdc068642beb7cecd780d4c58e9571a0d787',
         target='git_config_parse_int64', file='src/libgit2/config.c', kind='integer',
         dependencies=['git__strntol64']),
    dict(id='boolean', sha='6d63f4b63af72aa41e41be3d7b3acaf5b093fd33',
         target='git_config_parse_bool', file='src/libgit2/config.c', kind='boolean',
         dependencies=['git__parse_bool', 'git_config_parse_int32']),
    dict(id='unescape', sha='7bf87ab6987cf6b9e166e23d2d9dbdcd2511fb32',
         target='git_buf_text_unescape', file='src/buf_text.c', kind='unescape',
         dependencies=['git__unescape']),
]


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def cmd(args, log, cwd=None, timeout=300, check=True, env=None, input_bytes=None):
    log.parent.mkdir(parents=True, exist_ok=True)
    cwd = cwd or ROOT
    started = time.monotonic()
    try:
        result = subprocess.run([str(x) for x in args], cwd=cwd, env=env,
                                capture_output=True, timeout=timeout, input=input_bytes)
        rc, stdout, stderr = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as exc:
        rc, stdout, stderr = -999, exc.stdout or b'', exc.stderr or b''
    log.write_bytes(stdout)
    log.with_suffix(log.suffix + '.stderr').write_bytes(stderr)
    record = dict(command=[str(x) for x in args], cwd=str(cwd or Path.cwd()),
                  exit_code=rc, seconds=time.monotonic()-started, log=str(log.relative_to(OUT)))
    with (OUT/'commands.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record) + '\n')
    print(log.name, rc, round(record['seconds'], 2), flush=True)
    if check and rc:
        raise RuntimeError(str(log) + ': ' + stderr.decode(errors='replace')[-2500:])
    return dict(**record, stdout=stdout.decode(errors='replace'), stderr=stderr.decode(errors='replace'))


def fetch():
    OUT.mkdir(parents=True, exist_ok=True)
    save(OUT/'protocol.json', dict(cases=CASES, execution_mode='offline_profile_then_generate',
         online_state_injection=False, budget_seconds=300, dependency_probe_seconds=5,
         leaf_escalation='probe reaches 5 seconds or remains partial at the limit',
         nonleaf_rule='priority candidate; cheap probes retain original',
         max_tests=512, repeat_count=1, baseline='same driver and original dependencies',
         protected='all selected target changed code and modified dependency bodies',
         caveat='pilot; no promised coverage improvement; same domain in all groups'))
    for case in CASES:
        directory = OUT/case['id']
        directory.mkdir(exist_ok=True)
        metadata = directory/'commit.json'
        if not metadata.exists():
            shutil.copyfile(ROOT/'fixtures/multicommit-policy-20261019'/case['id']/'commit.json', metadata)
        data = load(metadata)
        archive = directory/'source.tar.gz'
        if not archive.exists():
            shutil.copyfile(ensure_source(case['id']),archive)
        frozen_lock = load(ROOT/'fixtures/multicommit-policy-20261019'/case['id']/'source-lock.json')
        if data['sha'] != case['sha'] or sha256(archive.read_bytes()) != frozen_lock['archive_sha256']:
            raise ValueError('Pinned commit/archive mismatch: '+case['id'])
        parent = data['parents'][0]['sha']
        save(directory/'source-lock.json', dict(commit=case['sha'], parent=parent,
             archive_sha256=sha256(archive.read_bytes()), url=data['html_url'],
             message=data['commit']['message'], files=data['files']))
        print(case['id'], case['sha'][:8], len(archive.read_bytes()), flush=True)


def build():
    WORK.mkdir(parents=True, exist_ok=True)
    for case in CASES:
        directory = OUT/case['id']
        source = WORK/case['id']/'source'
        build_dir = WORK/case['id']/'build'
        lock = load(directory/'source-lock.json')
        assert sha256((directory/'source.tar.gz').read_bytes()) == lock['archive_sha256']
        if not (source/'.source-lock').exists():
            source.mkdir(parents=True, exist_ok=True)
            skipped = []
            with tarfile.open(directory/'source.tar.gz') as bundle:
                for member in bundle.getmembers():
                    rel = Path(*Path(member.name).parts[1:])
                    if not rel.parts:
                        continue
                    destination = (source/rel).resolve()
                    if not destination.is_relative_to(source.resolve()):
                        raise ValueError('Archive escapes experiment root')
                    if member.issym() or member.islnk():
                        skipped.append(member.name)
                        continue
                    member.name = str(rel)
                    bundle.extract(member, source)
            (source/'.source-lock').write_text(case['sha'])
            save(directory/'skipped-fixture-links.json', skipped)
        flags = '-O0 -g -ffunction-sections -fdata-sections -fprofile-instr-generate -fcoverage-mapping'
        args = ['cmake', '-S', source, '-B', build_dir, '-DCMAKE_C_COMPILER=clang-13',
                '-DCMAKE_BUILD_TYPE=Debug', '-DCMAKE_EXPORT_COMPILE_COMMANDS=ON',
                '-DBUILD_SHARED_LIBS=OFF', '-DBUILD_TESTS=OFF', '-DBUILD_CLAR=OFF',
                '-DBUILD_EXAMPLES=OFF', '-DUSE_SSH=OFF', '-DUSE_HTTPS=OFF',
                '-DUSE_AUTH_NTLM=OFF', '-DCMAKE_C_FLAGS='+flags]
        cmd(args, directory/'configure.log', timeout=120)
        cmd(['cmake', '--build', build_dir, '-j', '4'], directory/'build.log', timeout=300)
        shutil.copyfile(build_dir/'compile_commands.json', directory/'compile_commands.json')
        archives = list(build_dir.rglob('libgit2.a'))
        if len(archives) != 1:
            raise ValueError('Expected one static libgit2 archive: '+str(archives))
        save(directory/'build.json', dict(source=str(source), build=str(build_dir), archive=str(archives[0])))


def compiler_flags(case, suffix):
    entries = load(OUT/case['id']/'compile_commands.json')
    entry = next(item for item in entries if item['file'].endswith(suffix))
    result, skip = [], False
    for item in shlex.split(entry['command'])[1:]:
        if skip:
            skip = False
            continue
        if item == '-o':
            skip = True
        elif item not in ('-c', entry['file']) and not item.startswith(('-O', '-fprofile-', '-fcoverage-')):
            result.append(item)
    return result, entry


def ast_function(case, filename, name):
    directory = OUT/case['id']
    opts, entry = compiler_flags(case, filename)
    result = cmd(['clang-13', *opts, '-fsyntax-only', '-Xclang', '-ast-dump=json',
                  '-Xclang', '-ast-dump-filter', '-Xclang', name, entry['file']],
                 directory/('ast-'+name+'.log'), cwd=entry['directory'])
    import fullflow
    definitions = [node for node in fullflow.json_stream(result['stdout'])
                   if node.get('name') == name and any(child.get('kind') == 'CompoundStmt'
                   for child in node.get('inner', []))]
    assert len(definitions) == 1, (filename, name)
    node = definitions[0]
    raw = Path(entry['file']).read_bytes()
    begin, end = node['range']['begin'], node['range']['end']
    begin, end = begin.get('expansionLoc', begin), end.get('expansionLoc', end)
    first = raw[:begin['offset']].count(b'\n') + 1
    last = raw[:end['offset']].count(b'\n') + 1
    body = raw[begin['offset']:end['offset']+end['tokLen']].decode()
    calls, conditions, stores = [], [], []
    for item in fullflow.nodes(node):
        if item.get('kind') == 'CallExpr':
            refs = [x['referencedDecl']['name'] for x in fullflow.nodes(item['inner'][0])
                    if x.get('referencedDecl', {}).get('kind') == 'FunctionDecl']
            calls.append(refs[0] if len(refs) == 1 else '<indirect>')
        if item.get('kind') in ('IfStmt', 'ForStmt', 'WhileStmt', 'SwitchStmt'):
            conditions.append(item['kind'])
        if item.get('kind') == 'BinaryOperator' and item.get('opcode') == '=':
            left = item.get('inner', [{}])[0]
            if left.get('kind') in ('UnaryOperator', 'MemberExpr', 'ArraySubscriptExpr'):
                stores.append(left.get('kind'))
    text = directory/'original'/(name+'.c')
    text.parent.mkdir(exist_ok=True)
    text.write_text(body+'\n')
    return dict(function=name, file=filename, absolute_file=entry['file'], first_line=first,
                last_line=last, code=body, calls=calls, control_nodes=conditions,
                direct_store_kinds=stores, sha256=sha256(body.encode()),
                ast_seconds=result['seconds'])


def changed_lines(patch):
    position, added = 0, []
    for line in patch.splitlines():
        if line.startswith('@@'):
            position = int(re.search(r'\+(\d+)', line).group(1))
        elif line.startswith('+') and not line.startswith('+++'):
            added.append(position)
            position += 1
        elif not line.startswith(('-', '\\')):
            position += 1
    return added


def prelude(case, native=False):
    headers = '#include "buf_text.h"\n#include "util.h"\n' if case['kind'] == 'unescape' else '#include "util.h"\n#include "git2/config.h"\n'
    if native:
        headers += '#include "git2.h"\n'
    return headers + '#include <stdint.h>\n#include <stdio.h>\n#include <stdlib.h>\n#include <string.h>\n' + ('' if native else '#include <klee/klee.h>\n')


def input_code(case):
    if case['kind'] == 'unescape':
        return r'''
#define RAW_N 12
static void make_value(const unsigned char *raw, char *value) {
    const char alphabet[] = {97,98,92,0};
    unsigned i;
    for (i = 0; i < 12; ++i) value[i] = alphabet[raw[i]];
    value[12] = 0;
}
'''
    return r'''
#define RAW_N 21
static void make_value(const unsigned char *raw, char *value) {
    unsigned n = 1 + 9*(raw[0]==1) + 15*(raw[0]==2) + 18*(raw[0]==3);
    unsigned i;
    const char suffixes[] = "KMG";
    unsigned char suffix = SUFFIX_EXPR;
    for (i = 0; i < 19; ++i)
        value[i] = (char)(raw[i+2]*(i<n) + suffix*(i==n));
    value[19] = (char)(suffix*(n==19));
    value[20] = 0;
}
'''.replace('SUFFIX_EXPR', 'suffixes[raw[1]]' if case['kind']=='integer' else '0')


def domain(case):
    if case['kind'] == 'unescape':
        return dict(raw_bytes=12, encoding='each raw byte 0..2 maps to a,b,backslash',
                    string_length=12, nul_index=12, object_bytes=21,
                    observations=['return_length', 'all 21 mutable input bytes'], nonaliasing=True)
    return dict(raw_bytes=21, selector_lengths=[1,10,16,19],
                suffixes=['K','M','G'] if case['kind']=='integer' else [],
                first_digit='1..9' if case['kind']=='integer' else '0..9 only for one digit; otherwise 1..9',
                remaining_digits='0..9', base=0, object_bytes=21,
                observations=['return_status','output integer','end pointer for parser'],
                nonaliasing=True, excluded_effects=['diagnostic_thread_local_state'])


def symbolic_main(case, invoke):
    if case['kind'] == 'unescape':
        assumptions = 'for (i=0;i<RAW_N;++i) klee_assume(raw[i] <= 2);'
    else:
        assumptions = '''klee_assume(raw[0] <= 3);
    klee_assume(SUFFIX_ASSUMPTION);
    klee_assume((raw[2] >= '0') & (raw[2] <= '9'));
    klee_assume(FIRST_ASSUMPTION);
    for (i=3;i<RAW_N;++i) klee_assume((raw[i]>='0') & (raw[i]<='9'));'''
        assumptions = assumptions.replace('SUFFIX_ASSUMPTION','raw[1] <= 2' if case['kind']=='integer' else 'raw[1] == 0')
        assumptions = assumptions.replace('FIRST_ASSUMPTION', "raw[2] >= '1'" if case['kind']=='integer' else "(raw[0] == 0) | (raw[2] >= '1')")
    return '''
int main(void) {
    unsigned char raw[RAW_N]; unsigned i;
    char value[21] = {0};
    klee_make_symbolic(raw, sizeof(raw), "raw");
    ASSUMPTIONS
    make_value(raw, value);
    INVOKE
    return 0;
}
'''.replace('ASSUMPTIONS', assumptions).replace('INVOKE', invoke)


def invoke_code(case, function):
    if function == 'git__strntol64':
        return 'int64_t out=0; const char *end=0; volatile int ret=git__strntol64(&out,value,strlen(value),&end,0); (void)ret;'
    if function in ('git__parse_bool','git_config_parse_int32','git_config_parse_bool'):
        return 'int out=0; volatile int ret='+function+'(&out,value); (void)ret;'
    if function == 'git_config_parse_int64':
        return 'int64_t out=0; volatile int ret=git_config_parse_int64(&out,value); (void)ret;'
    if function == 'git__unescape':
        return 'volatile size_t out=git__unescape(value); (void)out;'
    return 'git_buf buf={value,sizeof(value),12}; git_buf_text_unescape(&buf);'


def real_code(case, replacements=None):
    entries = load(OUT/case['id']/'functions.json')
    chunks = []
    if case['kind'] != 'unescape':
        chunks.append((ROOT/'fixtures/common/diagnostic_summary.c').read_text(encoding='utf-8'))
    for entry in entries:
        replacement = (replacements or {}).get(entry['function'])
        chunks.append(replacement if replacement is not None else entry['code'])
    return '\n\n'.join(chunks)


def compile_bc(case, code, stem):
    directory = OUT/case['id']
    source = directory/(stem+'.c')
    source.write_text(code)
    opts, entry = compiler_flags(case, case['file'])
    result = cmd(['clang-13', *opts, '-fno-builtin', '-I'+str(KROOT/'include'), '-emit-llvm',
                  '-c', '-g', '-O0', '-Xclang', '-disable-O0-optnone', source, '-o',source.with_suffix('.bc')],
                 directory/(stem+'-compile.log'), cwd=entry['directory'])
    return source.with_suffix('.bc'), result


def run_klee(case, bc, name, seconds):
    directory = OUT/case['id']
    initial_name = name
    attempt = 1
    while (directory/(name+'-klee')).exists():
        attempt += 1
        name = initial_name+'-attempt'+str(attempt)
    output = directory/(name+'-klee')
    result = cmd([KLEE_BIN,'--libc=uclibc','--max-memory=2048',
                  '--max-tests=512','--max-time='+str(max(1,int(seconds)))+'s',
                  '--output-dir='+str(output), bc],
                 directory/(name+'-klee.log'), timeout=max(30,seconds+20), check=False)
    text = result['stdout']+result['stderr']
    counts = {}
    for key in ('completed paths','partially completed paths','generated tests'):
        match = re.search(re.escape(key)+r'\s*=\s*(\d+)',text)
        counts[key] = int(match.group(1)) if match else None
    errors = [path.name for path in output.glob('*.err')]
    result = {key:value for key,value in result.items() if key not in ('stdout','stderr')}
    result.update(counts=counts, errors=errors, directory=str(output),
                  timeout='HaltTimer' in text or 'max-time' in text,
                  tests=len(list(output.glob('*.ktest'))))
    save(directory/(name+'-result.json'),result)
    return result


def prepare_cases():
    protocol = load(OUT/'protocol.json')
    protocol['path_pressure_threshold'] = 64
    protocol['driver_source'] = 'deterministic generation from frozen domain; not an LLM claim'
    save(OUT/'protocol.json',protocol)
    for case in CASES:
        directory = OUT/case['id']
        if (directory/'selection.json').exists() and load(directory/'selection.json').get('schema_version') == 2:
            print('Keeping frozen selection',case['id'],flush=True)
            continue
        if (directory/'selection.json').exists():
            shutil.copyfile(directory/'selection.json',directory/'selection-invalid-initial.json')
        started = time.monotonic()
        if case['kind'] == 'unescape':
            requests = [('src/util.c','git__unescape'),(case['file'],case['target'])]
        elif case['kind'] == 'integer':
            requests = [('src/util/util.c','git__strntol64'),(case['file'],case['target'])]
        else:
            requests = [('src/util/util.c','git__strntol64'),
                        (case['file'],'git_config_parse_int64'),
                        (case['file'],'git_config_parse_int32'),
                        ('src/util/util.c','git__parse_bool'),(case['file'],case['target'])]
        entries = [ast_function(case,*request) for request in requests]
        save(directory/'functions.json',entries)
        lock = load(directory/'source-lock.json')
        patches = {item['filename']:changed_lines(item.get('patch','')) for item in lock['files']}
        target = next(entry for entry in entries if entry['function']==case['target'])
        region = [line for line in patches.get(case['file'],[]) if target['first_line']<=line<=target['last_line']]
        if not region:
            raise ValueError('No changed target lines: '+case['id'])
        save(directory/'region.json',dict(file=case['file'],target=case['target'],
             first_line=target['first_line'],last_line=target['last_line'],changed_lines=region,
             whole_commit_coverage=False))
        (directory/'input.c').write_text(input_code(case))
        save(directory/'domain.json',domain(case))
        real_bc, compilation = compile_bc(case,prelude(case)+real_code(case)+input_code(case)+
                                         symbolic_main(case,invoke_code(case,case['target'])),'real')
        decisions = []
        for name in case['dependencies']:
            entry = next(item for item in entries if item['function']==name)
            protected = any(entry['first_line']<=line<=entry['last_line'] for line in patches.get(entry['file'],[]))
            ordinary = [callee for callee in entry['calls'] if not callee.startswith('__builtin_')]
            stem = 'probe-'+name
            bc, compiled = compile_bc(case,prelude(case)+real_code(case)+input_code(case)+
                                     symbolic_main(case,invoke_code(case,name)),stem)
            probe = run_klee(case,bc,stem,5)
            if probe['tests'] == 0 or probe['exit_code'] not in (0,):
                raise RuntimeError('Invalid dependency probe; do not classify as cheap: '+name)
            pressure = max(0,probe['counts']['completed paths'] or 0)+max(0,probe['counts']['partially completed paths'] or 0)
            expensive = probe['seconds']>=4.5 or pressure>=64
            eligible = not protected and expensive and not probe['errors']
            decisions.append(dict(function=name,nonleaf=bool(ordinary),ordinary_calls=ordinary,
                 protected_changed_body=protected,probe=probe,path_pressure=pressure,
                 expensive=expensive,request_llm=eligible,
                 decision='candidate' if eligible else 'retain_real',
                 reason='cost-limited nonleaf candidate' if eligible and ordinary else
                        'leaf escalated by measured cost/path pressure' if eligible else
                        'protected target change' if protected else 'cheap or unsupported probe'))
        save(directory/'selection.json',dict(schema_version=2, decisions=decisions,
             source_analysis_seconds=sum(entry['ast_seconds'] for entry in entries),
             preparation_wall_seconds=time.monotonic()-started,
             diagnostic_model='reused historical LLM No-op, excluded TLS diagnostic state',
             leaf_definition='direct ordinary CallExpr in compile-database AST; builtins excluded',
             classification_is_not_runtime_injection=True))
        print('Selected',case['id'],[item['function'] for item in decisions if item['request_llm']],flush=True)


def generate(refinement=False):
    import concurrent.futures
    import pilot

    def one(case, decision):
        base = OUT/case['id']/'llm'/decision['function']
        directory = base/'attempt-2' if refinement else base
        directory.mkdir(parents=True,exist_ok=True)
        if (directory/'receipt.json').exists():
            print('Keeping model receipt',case['id'],decision['function'],flush=True)
            return
        entries = load(OUT/case['id']/'functions.json')
        function = next(item for item in entries if item['function']==decision['function'])
        context = dict(commit=case['sha'],target=case['target'],function=function,
                       caller=next(item for item in entries if item['function']==case['target']),
                       supporting_implementations=entries,domain=domain(case),
                       input_builder=input_code(case),selected_reason=decision['reason'],
                       analysis_mode='offline fixed driver, not runtime ExecutionState')
        save(directory/'context.json',context)
        prompt = '''Generate a C dependency summary for a KLEE test-generation experiment.
Return STRICT JSON, exactly these keys: function, preconditions, summary_code,
preserved_behaviors, unmodeled_effects, unknowns, reasoning.
function must equal the requested function. preconditions must copy the supplied
domain JSON without weakening or narrowing. summary_code must define ONLY the
requested function with the exact source signature, no includes or directives.
Derive its observable input/output relationship from the supplied real code and
call context. Preserve status, output parameters, pointer offsets and mutable
buffer bytes. Do not implement the tested caller or its commit changes.
No fresh symbolic values, klee APIs, assume/assert, nondeterministic values,
allocation, I/O, calling the original function, or introducing helper functions.
Existing integer types and constants from the headers are available.
The frozen caller domain is intentional and identical for every compared method.
Use it to simplify unreachable cases. Prefer bounded loops and bitwise/select
expressions over data-dependent branches if equivalent; preserve precise effects
including the remaining bytes after a string terminator. Never just return a
constant unless it follows from this implementation under ALL supplied inputs.
Diagnostic TLS/text state is excluded; no other unknown effects may be dropped.
If context is insufficient, list unknowns rather than inventing semantics.
This is test generation for real coverage, not satisfying a target correctness
oracle. No target expected outputs are supplied.
CONTEXT:\n'''+json.dumps(context,ensure_ascii=False,indent=2)
        if refinement:
            previous = load(base/'candidate.json')
            prompt += '''\nVALIDATION FEEDBACK FOR A NEW CANDIDATE:
The first candidate retained the generic implementation and did not actually
reduce its control flow. It is NOT adopted. Specialize to the precise supplied
domain instead of copying original source. Eliminate unreachable whitespace,
sign, arbitrary-base, locale and literal-string cases. No ordinary function
calls are allowed in this refined summary. Integer bounds are standard C99
INT64_MAX/UINT64_MAX; all input bytes are ASCII in the supplied domains.
For a fixed-length mutable buffer use a bounded scan and branchless state/index
updates where possible, preserving bytes beyond the new terminator exactly.
Use the existing source to derive failure writes and end-pointer behavior, not
an imagined contract. The numeric caller has a nonempty decimal digit run of
one of the supplied lengths; unescape has exactly 12 non-NUL input characters.
You may provide a constant result only if the supplied domain proves it.
Do not narrow the preconditions. unknowns must be empty only when every needed
behavior is derived; omit the extra type=json_object field from the JSON.
PREVIOUS CANDIDATE:\n'''+json.dumps(previous,ensure_ascii=False,indent=2)
        (directory/'prompt.txt').write_text(prompt,encoding='utf-8')
        cfg = pilot.load_llm_config_from_env()
        cfg.max_tokens, cfg.timeout_s, cfg.retries, cfg.temperature = 3200,120,0,0
        client = pilot.OpenAICompatLLM(cfg)
        client._client = client._client.with_options(max_retries=0)
        started = time.monotonic()
        try:
            response = client._client.chat.completions.create(model=cfg.model,
                messages=[dict(role='system',content='You are a careful C semantic modeling expert.'),
                          dict(role='user',content=prompt)],temperature=cfg.temperature,
                max_tokens=cfg.max_tokens,timeout=cfg.timeout_s,
                response_format={'type':'json_object'})
            raw = response.choices[0].message.content or ''
            (directory/'response.txt').write_text(raw,encoding='utf-8')
            candidate = pilot.parse_json_reply(raw)
            save(directory/'candidate.json',candidate)
            save(directory/'receipt.json',dict(requested_model=cfg.model,returned_model=response.model,
                 response_id=response.id,usage=response.usage.model_dump() if response.usage else None,
                 seconds=time.monotonic()-started,prompt_sha256=sha256(prompt.encode()),
                 response_sha256=sha256(raw.encode()),fresh_request=True,
                 candidate_status='unverified',failure=None))
            print('LLM generated',case['id'],decision['function'],round(time.monotonic()-started,2),flush=True)
        except Exception as exc:
            save(directory/'receipt.json',dict(requested_model=cfg.model,seconds=time.monotonic()-started,
                 prompt_sha256=sha256(prompt.encode()),fresh_request=True,
                 candidate_status='generation_failed',failure=type(exc).__name__))
            print('LLM failed',case['id'],decision['function'],type(exc).__name__,flush=True)

    jobs = [(case,decision) for case in CASES for decision in load(OUT/case['id']/'selection.json')['decisions']
            if decision['request_llm']]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(one,*job) for job in jobs]
        for future in futures:
            future.result()


def refine():
    generate(refinement=True)


def native_compile(case, text, stem):
    directory = OUT/case['id']
    source = directory/(stem+'.c')
    source.write_text(text)
    opts, entry = compiler_flags(case,case['file'])
    result = cmd(['clang-13',*opts,'-O0','-fprofile-instr-generate','-fcoverage-mapping',
                  source,load(directory/'build.json')['archive'],'-lz','-lcrypto',
                  '-lpthread','-ldl','-lrt','-o',source.with_suffix('')],
                 directory/(stem+'-compile.log'),cwd=entry['directory'])
    return source.with_suffix(''),result


def native_init(case):
    return 'git_threads_init();' if case['kind']=='unescape' else 'git_libgit2_init();'


def raw_reader():
    return r'''
static int read_raw(unsigned char *raw) {
    char line[100]; unsigned i, x;
    if (!fgets(line,sizeof(line),stdin)) return 0;
    if (strlen(line) < 2*RAW_N) exit(7);
    for(i=0;i<RAW_N;i++) { if(sscanf(line+2*i,"%2x",&x)!=1) exit(8); raw[i]=(unsigned char)x; }
    return 1;
}
'''


def sample_raws(case, count=5000):
    rng = random.Random(20261019)
    if case['kind']=='unescape':
        return [bytes([rng.randrange(3) for _ in range(12)]) for _ in range(count)]
    result = []
    for selector, n in enumerate([1,10,16,19]):
        literals = ['1'*n,'9'*n,'1'+'0'*(n-1)]
        if case['kind']=='boolean' and n==1:
            literals += ['0']
        if n==19:
            literals += ['9223372036854775806','9223372036854775807',
                         '9223372036854775808','9999999999999999999']
        if n==10:
            literals += ['2147483647','2147483648','4294967295']
        for literal in literals:
            for suffix in range(3 if case['kind']=='integer' else 1):
                result.append(bytes([selector,suffix])+literal.encode()+b'1'*(19-n))
    for _ in range(count):
        selector = rng.randrange(4)
        first = rng.randrange(49 if case['kind']=='integer' or selector else 48,58)
        result.append(bytes([selector,rng.randrange(3) if case['kind']=='integer' else 0,first]+
                            [rng.randrange(48,58) for _ in range(18)]))
    return result


def checker_code(case,name,candidate):
    renamed = re.sub(r'\b'+re.escape(name)+r'\s*\(', 'summary_'+name+'(',candidate,count=1)
    if name=='git__strntol64':
        comparison = r'''
    int64_t a=sentinel,b=sentinel; const char *ea=0,*eb=0;
    int ra=git__strntol64(&a,left,strlen(left),&ea,0);
    int rb=summary_git__strntol64(&b,right,strlen(right),&eb,0);
    long oa=ea?ea-left:-1,ob=eb?eb-right:-1;
    return ra==rb && a==b && oa==ob && memcmp(left,right,21)==0;
'''
    elif name=='git__parse_bool':
        comparison = r'''
    int a=sentinel,b=sentinel;
    int ra=git__parse_bool(&a,left),rb=summary_git__parse_bool(&b,right);
    return ra==rb && a==b && memcmp(left,right,21)==0;
'''
    else:
        comparison = r'''
    size_t a=git__unescape(left),b=summary_git__unescape(right);
    return a==b && memcmp(left,right,21)==0;
'''
    main = r'''
int main(void) {
    unsigned char raw[RAW_N]; unsigned long count=0;
    INIT
    while(read_raw(raw)) {
        if(!one(raw,0) || !one(raw,1234567)) { fprintf(stderr,"mismatch at %lu\n",count);return 2; }
        count++;
    }
    printf("checked=%lu sentinels=2 mismatches=0\n",count);return 0;
}
'''
    if case['kind']=='unescape':
        main = r'''
int main(void) {
    unsigned char raw[RAW_N]; unsigned long count, x; unsigned i;
    INIT
    for(count=0;count<531441;count++) {
        x=count;for(i=0;i<RAW_N;i++){raw[i]=x%3;x/=3;}
        if(!one(raw,0) || !one(raw,1234567)){fprintf(stderr,"mismatch at %lu\n",count);return 2;}
    }
    printf("checked=%lu sentinels=2 mismatches=0\n",count);return 0;
}
'''
    return prelude(case,True)+renamed+'\n'+input_code(case)+raw_reader()+'''
static int one(const unsigned char *raw,int sentinel) {
    char left[21]={0},right[21]={0}; make_value(raw,left);memcpy(right,left,21);
'''+comparison+'}\n'+main.replace('INIT',native_init(case))


def validate():
    # Declared before candidate measurements. Wall time is only pilot evidence;
    # no single-run speedup is generalized beyond this bounded experiment.
    save(OUT/'adoption-rule.json',dict(schema='exact function/domain, no unknowns or forbidden APIs',
         consistency='numeric seeded samples plus boundaries; unescape all 3^12 inputs; two output sentinels',
         cost='candidate probe <= 90 percent of original probe wall time, same 5s limit; otherwise retain real',
         scope='offline pilot, not proof or a statistically stable speedup claim'))
    for case in CASES:
        directory=OUT/case['id']
        if (directory/'adoption.json').exists():
            print('Keeping adoption',case['id'],flush=True);continue
        started=time.monotonic();adoptions=[]
        for decision in load(directory/'selection.json')['decisions']:
            if not decision['request_llm']:
                adoptions.append(dict(function=decision['function'],adopted=False,reason=decision['reason']));continue
            name=decision['function'];modeldir=directory/'llm'/name/'attempt-2'
            candidate=load(modeldir/'candidate.json');code=candidate['summary_code']
            expected={'function','preconditions','summary_code','preserved_behaviors','unmodeled_effects','unknowns','reasoning'}
            schema_ok=(set(candidate)==expected and candidate['function']==name and
                       candidate['preconditions']==domain(case) and not candidate['unknowns'] and
                       not re.search(r'\bklee_|\b(?:malloc|calloc|realloc|free|assert|assume|printf|fopen)\s*\(|^\s*#',code,re.M))
            if not schema_ok:raise ValueError('Candidate schema rejected: '+name)
            checker,compiled=native_compile(case,checker_code(case,name,code),'check-'+name)
            raws=sample_raws(case)
            corpus=b''.join(raw.hex().encode()+b'\n' for raw in raws)
            if case['kind']!='unescape':(directory/('validation-'+name+'.hex')).write_bytes(corpus)
            environment=dict(os.environ,LLVM_PROFILE_FILE=str(directory/('validation-'+name+'-%p.profraw')))
            checked=cmd([checker],directory/('check-'+name+'.log'),env=environment,
                        input_bytes=corpus if case['kind']!='unescape' else None)
            bc,compilation=compile_bc(case,prelude(case)+real_code(case,{name:code})+input_code(case)+
                                     symbolic_main(case,invoke_code(case,name)),'summary-probe-'+name)
            probe=run_klee(case,bc,'summary-probe-'+name,5)
            usable=probe['exit_code']==0 and probe['tests']>0 and not probe['errors']
            reduced=probe['seconds']<=0.9*decision['probe']['seconds']
            adopted=usable and reduced
            row=dict(function=name,adopted=adopted,candidate=str(modeldir/'candidate.json'),
                llm_code_sha256=sha256(code.encode()),schema_ok=schema_ok,
                validation=checked['stdout'].strip(),validation_seconds=checked['seconds'],
                validation_compile_seconds=compiled['seconds'],probe_compile_seconds=compilation['seconds'],
                probe=probe,real_probe_seconds=decision['probe']['seconds'],
                reason='passed bounded behavior checks and pilot cost rule' if adopted else
                       'cost rule did not improve; retain real' if usable else 'candidate KLEE probe failed')
            adoptions.append(row)
            print('Adoption',case['id'],name,adopted,round(probe['seconds'],3),flush=True)
        save(directory/'adoption.json',dict(decisions=adoptions,validation_stage_wall_seconds=time.monotonic()-started))


def native_replay_code(case):
    if case['kind']=='integer':
        invoke='int64_t out=0; int status=git_config_parse_int64(&out,value); printf("%d %lld\\n",status,(long long)out);'
    elif case['kind']=='boolean':
        invoke='int out=0; int status=git_config_parse_bool(&out,value); printf("%d %d\\n",status,out);'
    else:
        invoke='git_buf buf={value,sizeof(value),12}; unsigned i; git_buf_text_unescape(&buf);printf("%lu ",(unsigned long)buf.size);for(i=0;i<21;i++)printf("%02x",(unsigned char)value[i]);puts("");'
    return prelude(case,True)+input_code(case)+raw_reader()+'''
int main(void) {
    unsigned char raw[RAW_N]; INIT
    while(read_raw(raw)) {char value[21]={0};make_value(raw,value);INVOKE}
    return 0;
}
'''.replace('INIT',native_init(case)).replace('INVOKE',invoke)


def previous_command(log):
    relative=str(log.relative_to(OUT))
    records=[json.loads(line) for line in (OUT/'commands.jsonl').read_text().splitlines()]
    return next(row for row in reversed(records) if row['log']==relative and row['exit_code']==0)


def replay_and_coverage(case,group,klee_result,executable):
    import fullflow
    directory=OUT/case['id'];dest=directory/'coverage'/group;dest.mkdir(parents=True,exist_ok=True)
    raws={}
    for path in sorted(Path(klee_result['directory']).glob('*.ktest')):
        raw=fullflow.read_ktest(path)['raw'];raws.setdefault(raw.hex(),[]).append(path.name)
    save(dest/'test-inputs.json',[dict(raw_hex=raw,ktests=paths) for raw,paths in raws.items()])
    corpus=''.join(raw+'\n' for raw in raws).encode()
    (dest/'inputs.hex').write_bytes(corpus)
    environment=dict(os.environ,LLVM_PROFILE_FILE=str(dest/'replay-%p.profraw'))
    replay=previous_command(dest/'replay.log') if (dest/'replay.log').exists() else cmd(
        [executable],dest/'replay.log',env=environment,input_bytes=corpus)
    profiles=list(dest.glob('replay-*.profraw'))
    cmd(['llvm-profdata-13','merge','-sparse',*profiles,'-o',dest/'coverage.profdata'],dest/'merge.log')
    source=str(WORK/case['id']/'source'/case['file'])
    export=cmd(['prlimit','--as=4294967296','--','llvm-cov-13','export',executable,'-instr-profile='+str(dest/'coverage.profdata'),
                '-name='+case['target'],source],dest/'coverage-export.json',timeout=90)
    annotated=cmd(['llvm-cov-13','show',executable,'-instr-profile='+str(dest/'coverage.profdata'),
                   '-name='+case['target'],'-show-line-counts','-use-color=0',source],dest/'annotated-source.txt',timeout=90)
    lines={}
    for line in annotated['stdout'].splitlines():
        match=re.match(r'\s*(\d+)\|\s*([0-9.]+[kMG]?)\|',line)
        if match:
            number,count=match.groups();lines[int(number)]=float(re.sub('[kMG]','',count))>0
    region=load(directory/'region.json')
    changed=[line for line in region['changed_lines'] if line in lines]
    target=[line for line in lines if region['first_line']<=line<=region['last_line']]
    data=json.loads(export['stdout'])['data'][0]
    function=next(item for item in data['functions'] if item['name']==case['target'])
    branches=function.get('branches',[])
    metrics=dict(changed_lines_hit=sum(lines[x] for x in changed),changed_lines_total=len(changed),
         changed_lines_executable=changed,changed_lines_covered=[x for x in changed if lines[x]],
         target_lines_hit=sum(lines[x] for x in target),target_lines_total=len(target),
         target_branch_sides_hit=sum(int(b[4]>0)+int(b[5]>0) for b in branches),
         target_branch_sides_total=2*len(branches),native_replay_exit_code=replay['exit_code'],
         native_replay_seconds=replay['seconds'],unique_inputs=len(raws),ktests=klee_result['tests'],
         all_dependencies_real=True,whole_commit_coverage=False)
    if not changed:raise ValueError('No instrumented changed lines '+case['id'])
    save(dest/'metrics.json',metrics);return metrics


def evaluate():
    results=[]
    for case in CASES:
        directory=OUT/case['id']
        if (directory/'result.json').exists():
            results.append(load(directory/'result.json'));continue
        adoption=load(directory/'adoption.json');selection=load(directory/'selection.json')
        replacements={row['function']:load(Path(row['candidate']))['summary_code']
                      for row in adoption['decisions'] if row['adopted']}
        policy_text=prelude(case)+real_code(case,replacements)+input_code(case)+symbolic_main(case,invoke_code(case,case['target']))
        if (directory/'policy.bc').exists() and (directory/'policy.c').read_text()==policy_text:
            policy_bc,policy_compilation=directory/'policy.bc',previous_command(directory/'policy-compile.log')
        else:policy_bc,policy_compilation=compile_bc(case,policy_text,'policy')
        replay_text=native_replay_code(case)
        if (directory/'native-replay').exists() and (directory/'native-replay.c').read_text()==replay_text:
            replay_exe,replay_compile=directory/'native-replay',previous_command(directory/'native-replay-compile.log')
        else:replay_exe,replay_compile=native_compile(case,replay_text,'native-replay')
        llm_seconds=sum(load(path)['seconds'] for path in (directory/'llm').rglob('receipt.json'))
        probe_seconds=sum(row['probe']['seconds'] for row in selection['decisions'])
        method_overhead=(selection['preparation_wall_seconds']+llm_seconds+
                         adoption['validation_stage_wall_seconds']+policy_compilation['seconds'])
        # Reserve native replay time and compiler startup; any actual overrun is reported.
        remaining=max(1,300-method_overhead-10)
        baseline=load(directory/'baseline-result.json') if (directory/'baseline-result.json').exists() else run_klee(case,directory/'real.bc','baseline',300-10)
        policy=load(directory/'policy-result.json') if (directory/'policy-result.json').exists() else run_klee(case,policy_bc,'policy',remaining)
        bcoverage=replay_and_coverage(case,'baseline',baseline,replay_exe)
        pcoverage=replay_and_coverage(case,'policy',policy,replay_exe)
        result=dict(case=case,domain=domain(case),adopted=list(replacements),budget_seconds=300,
            method_overhead_seconds=method_overhead,llm_seconds=llm_seconds,
            budget_accounting='sum all fresh LLM request durations, complete AST/probe preparation wall stage including probe compiles, validation/summary probe wall stage, policy compile; common full builds and frozen driver setup excluded in both groups',
            baseline=dict(klee=baseline,coverage=bcoverage,total_charged_seconds=baseline['seconds']+bcoverage['native_replay_seconds']),
            policy=dict(klee=policy,coverage=pcoverage,total_charged_seconds=method_overhead+policy['seconds']+pcoverage['native_replay_seconds']),
            replay_compile_common_seconds=replay_compile['seconds'],repeat_count=1)
        save(directory/'result.json',result);results.append(result)
        print('Coverage',case['id'],bcoverage['changed_lines_hit'],pcoverage['changed_lines_hit'],bcoverage['changed_lines_total'],flush=True)
    save(OUT/'results.json',results)


def record():
    """Audit saved inputs, model provenance and real-replay results; write the study log."""
    import pilot
    rows=load(OUT/'results.json');audit=[];receipts=[];details=[]
    for result in rows:
        case=result['case'];directory=OUT/case['id'];lock=load(directory/'source-lock.json')
        assert lock['commit']==case['sha'] and sha256((directory/'source.tar.gz').read_bytes())==lock['archive_sha256']
        entries=load(directory/'functions.json');selection=load(directory/'selection.json');adoption=load(directory/'adoption.json')
        with tarfile.open(directory/'source.tar.gz') as bundle:
            members={'/'.join(Path(m.name).parts[1:]):m for m in bundle.getmembers() if m.isfile()}
            for entry in entries:
                text=bundle.extractfile(members[entry['file']]).read().decode()
                assert entry['code'] in text and sha256(entry['code'].encode())==entry['sha256']
        inventory=[]
        for entry in entries:
            if entry['function']==case['target']:
                treatment='protected target code, original body retained'
            else:
                adopted=next((row for row in adoption['decisions'] if row['function']==entry['function']),None)
                treatment='adopt LLM summary' if adopted and adopted['adopted'] else 'execute original implementation'
            inventory.append(dict(function=entry['function'],calls=entry['calls'],
                builtins=[x for x in entry['calls'] if x.startswith('__builtin_')],
                nonleaf=any(not x.startswith('__builtin_') for x in entry['calls']),
                treatment=treatment,source_hash=entry['sha256']))
        for decision in selection['decisions']:
            entry=next(x for x in entries if x['function']==decision['function'])
            parent=directory/'parent-files'/entry['file']
            if not parent.exists():
                parent.parent.mkdir(parents=True,exist_ok=True)
                url='https://raw.githubusercontent.com/libgit2/libgit2/'+lock['parent']+'/'+entry['file']
                with urllib.request.urlopen(url,timeout=60) as response:parent.write_bytes(response.read())
            assert entry['code'] in parent.read_text(encoding='utf-8'), 'Dependency changed in this commit'
            decision['exact_body_present_in_parent']=True
            if not decision['request_llm']:continue
            name=decision['function'];base=directory/'llm'/name
            for modeldir in (base,base/'attempt-2'):
                receipt=load(modeldir/'receipt.json');raw=(modeldir/'response.txt').read_text(encoding='utf-8')
                prompt=(modeldir/'prompt.txt').read_text(encoding='utf-8');candidate=load(modeldir/'candidate.json')
                assert receipt['fresh_request'] and receipt['response_id'] and not receipt['failure']
                assert sha256(raw.encode())==receipt['response_sha256'] and sha256(prompt.encode())==receipt['prompt_sha256']
                assert pilot.parse_json_reply(raw)==candidate
                (modeldir/'summary.c').write_text(candidate['summary_code']+'\n',encoding='utf-8')
                receipts.append(dict(case=case['id'],function=name,attempt=2 if modeldir.name=='attempt-2' else 1,**receipt))
            candidate=load(base/'attempt-2/candidate.json');adopt=next(x for x in adoption['decisions'] if x['function']==name)
            assert sha256(candidate['summary_code'].encode())==adopt['llm_code_sha256']
            assert candidate['summary_code'] in (directory/('policy.c' if adopt['adopted'] else 'summary-probe-'+name+'.c')).read_text()
            context=load(base/'attempt-2/context.json')
            assert context['function']['sha256']==entry['sha256'] and context['domain']==domain(case)
            save(base/'final-decision.json',dict(**adopt,applicable_domain=domain(case),
                provenance='generation receipt remains immutable; this file records the later checks and adoption',
                consistency_scope='bounded domain only; numeric checks are sampled'))
            cache=dict(commit=case['sha'],source_sha256=entry['sha256'],domain=domain(case),
                       caller=case['target'],input_builder_sha256=sha256(input_code(case).encode()),
                       caller_source_sha256=next(x['sha256'] for x in entries if x['function']==case['target']),
                       driver_main_sha256=sha256(symbolic_main(case,invoke_code(case,case['target'])).encode()),
                       llm_code_sha256=adopt['llm_code_sha256'],check_kind=adopt['validation'],
                       reuse_rule='exact version, caller, domain, observations, compiler flags and memory preconditions; otherwise invalidate',
                       compiler_flags_sha256=sha256((directory/'compile_commands.json').read_bytes()))
            cache['key']=sha256(json.dumps(cache,sort_keys=True).encode());save(base/'reuse-manifest.json',cache)
        save(directory/'dependency-inventory.json',dict(entries=inventory,selection_parent_checks=selection['decisions'],
            runtime_models={'strlen':'KLEE-uclibc','strcasecmp':'KLEE-uclibc when retained',
                            'overflow_macros':'real compiler overflow intrinsics',
                            'git_error_set':'historical common diagnostic No-op in both KLEE groups; real in native replay'},
            inventory_scope='frozen target function slice, not repository-wide automatic slicing'))
        real=(directory/'real.c').read_text();policy=(directory/'policy.c').read_text()
        target=next(x for x in entries if x['function']==case['target'])
        assert target['code'] in real and target['code'] in policy
        assert input_code(case) in real and input_code(case) in policy
        assert symbolic_main(case,invoke_code(case,case['target'])) in real and symbolic_main(case,invoke_code(case,case['target'])) in policy
        for group in ('baseline','policy'):
            run=result[group];assert run['klee']['exit_code']==0 and run['klee']['tests']>0 and not run['klee']['errors']
            assert run['coverage']['all_dependencies_real'] and run['coverage']['native_replay_exit_code']==0
            assert run['total_charged_seconds']<300
        assert result['baseline']['coverage']['changed_lines_total']==result['policy']['coverage']['changed_lines_total']
        audit.append(dict(case=case['id'],archive_hash=True,original_target_unchanged=True,same_driver=True,
                          model_raw_response_matches_compiled_code=True,parent_dependency_body_unchanged=True,
                          real_replay=True,budget_within_300=True))
        decision_rows=[]
        for dec in selection['decisions']:
            adopt=next(x for x in adoption['decisions'] if x['function']==dec['function'])
            decision_rows.append('| `'+dec['function']+'` | '+('非叶' if dec['nonleaf'] else '叶')+' | '+f"{dec['probe']['seconds']:.3f}s / {dec['path_pressure']} 路径"+' | '+('请求 LLM' if dec['request_llm'] else '不请求')+' | '+('采用摘要' if adopt['adopted'] else '保留真实实现')+' |')
        models=[]
        for dec in adoption['decisions']:
            if 'candidate' not in dec:continue
            name=dec['function'];models.append(f"- `{name}`：{dec['validation']}；原探测 {dec['real_probe_seconds']:.3f}s，摘要探测 {dec['probe']['seconds']:.3f}s。最终：{dec['reason']}。候选、提示和 API 回执位于 `{case['id']}/llm/{name}/attempt-2/`。")
        details.append(f"""### {case['id']}：`{case['target']}`

提交 [{case['sha'][:8]}](https://github.com/libgit2/libgit2/commit/{case['sha']})，父提交 `{lock['parent']}`。
提交说明：{lock['message'].splitlines()[0]}。指标仅覆盖 `{case['file']}` 中所选目标函数与新增行，不代表整个 commit。

```c
{target['code']}
```

| 依赖 | AST 分类 | 原实现探测（整个驱动墙钟/路径数） | 模型请求 | 最终处理 |
| --- | --- | --- | --- | --- |
{chr(10).join(decision_rows)}

{chr(10).join(models)}

输入条件：`{json.dumps(domain(case),ensure_ascii=False)}`。
原始依赖代码见 `{case['id']}/original/`；逐调用清单见 `dependency-inventory.json`；最终 KLEE 程序见 `real.c`、`policy.c`；回放入口见 `native-replay.c`。
""")
    save(OUT/'audit.json',dict(status='passed',checks=audit,model_requests=receipts,
         no_new_application_output_oracle=True,online_execution_state_injection=False))
    protocol=load(OUT/'protocol.json')
    protocol['implemented_cost_rule']='original probe wall >= 4.5s OR completed+partial paths >= 64'
    protocol['leaf_escalation']='same implemented cost rule; 5s is KLEE probe limit, not an inclusive function-time measurement'
    protocol['measurement_exclusions']='common native library/replay builds, frozen fixture/driver setup, post-run coverage export and report generation; retained engineering failures are outside formal repetitions'
    save(OUT/'protocol.json',protocol)
    table=[]
    for result in rows:
        b,p=result['baseline'],result['policy'];bc,pc=b['coverage'],p['coverage']
        branch=f"{bc['target_branch_sides_hit']}/{bc['target_branch_sides_total']} → {pc['target_branch_sides_hit']}/{pc['target_branch_sides_total']}" if bc['target_branch_sides_total'] else '目标函数无分支'
        table.append(f"| {result['case']['sha'][:8]} | {bc['changed_lines_hit']}/{bc['changed_lines_total']} → {pc['changed_lines_hit']}/{pc['changed_lines_total']} | {branch} | {b['klee']['seconds']:.2f} → {p['klee']['seconds']:.2f}s | {b['total_charged_seconds']:.2f} → {p['total_charged_seconds']:.2f}s | {bc['unique_inputs']} → {pc['unique_inputs']} |")
    improved=sum(r['policy']['coverage']['changed_lines_hit']>r['baseline']['coverage']['changed_lines_hit'] for r in rows)
    cheaper=sum(r['policy']['total_charged_seconds']<r['baseline']['total_charged_seconds'] for r in rows)
    adopted_count=sum(len(r['adopted']) for r in rows)
    report=f"""# Commit 依赖选择与 LLM 摘要实验记录

本次完成 {len(rows)} 个固定 libgit2 案例、{len(receipts)} 次真实模型请求，采用 {adopted_count} 个摘要。所选修改行覆盖增加的案例为 {improved} 个，总计费耗时降低的案例为 {cheaper} 个。以下均来自本次保存的数据；单次固定域试验不作为统计稳定或通用有效性的结论。

## 1. 冻结的执行流程与标准

1. 从真实 commit/parent 元数据和完整源码归档确定受测目标、修改行；保护目标函数及修改依赖，不能用摘要跳过受测修改。另取 parent 原文件确认候选依赖函数体确实未改变。
2. 使用真实 `compile_commands.json` 和 Clang AST 识别普通调用与编译器内建。非叶函数优先列为候选；叶函数默认原实现。标准库保留 KLEE-uclibc，溢出宏保留内建语义。当前清单是冻结的目标函数切片，尚未实现全仓自动切片。
3. 对内部候选执行最长 5 秒、最多 512 个测试的真实实现探测。当前试验阈值：驱动墙钟至少 4.5 秒，或完成加未完成路径至少 64。非叶若便宜则保留；叶若超限则升级。**阈值是开发试验启发式；测到的是驱动整体成本，不能称为单次依赖的包含耗时。** 本轮全部有效探测正常完成，没有因错误退出而被误判为便宜。
4. 上下文包包含精确版本、原函数/调用者/辅助实现、AST 事实、输入构造和约束、对象与别名前提、观察字段、成本理由。由项目客户端读取配置模型；保存提示、原始回复、结构化候选、请求和返回模型标识、响应 ID/token/耗时和哈希。凭据不写入证据。
5. 每个被选候选执行两轮请求：第一轮为草稿，不直接采用；第二轮要求按固定域细化，为实际受检候选。没有手工修改模型生成的函数语义。驱动由程序按预先冻结的域生成，不冒称 LLM 自动推断出来的输入域。
6. 检查结构/类型/前提；使用真实完整静态库对照依赖必要行为。整数/布尔为固定种子样本加边界，反转义穷举当前 12 字节字母表域；对输出参数采用两个初值。检查返回值、结果、结束指针或全部 21 字节缓冲区。不引入应用级正确输出 Oracle，采样检查也不是全域等价证明。
7. 在相同驱动上探测摘要。预先写入的采用规则要求候选通过检查、KLEE 正常运行，且墙钟不超过原探测的 90%；否则保留原实现。缓存记录版本/源码/调用点/输入域/观察范围/编译配置哈希；改变条件必须失效。当前是离线固定域的前提核验，没有运行时状态蕴含检查。
8. 每组总测试预算上限 300 秒；基线和策略使用相同输入域、KLEE 配置及原始目标函数。策略计入 AST/探测准备阶段（含编译）、两轮模型请求、行为检查/编译/摘要探测、策略编译、最终 KLEE 和原生回放。模型并行请求按各请求耗时之和保守计费。预留 10 秒回放；所有实际计费均低于 300 秒。共同的整库构建、固定驱动准备、事后覆盖导出/报告耗时均从两组排除。
9. 将 KTest 的 `raw` 输入解码，直接调用提交版本的完整真实静态库；原生回放中没有摘要和诊断 No-op。用 LLVM profile 统计 diff 新增的可执行行，另报告目标函数分支两侧覆盖；不把摘要或驱动自身覆盖算入指标。

**重要边界**：KLEE 对照使用真实函数切片，两个组共同复用历史 LLM 的 `git_error_set` No-op，排除了诊断 TLS 状态；其余指定依赖真实执行或按上述规则替换。`strlen` 等使用 KLEE-uclibc，不能称为系统 libc 原封执行。原生覆盖回放则使用全部真实库实现。当前流程是“离线探测→摘要→KLEE”，没有改造 KLEE 做同步运行时注入。

## 2. 三例原始目标代码与选择经过

案例选择沿用固定整数解析、布尔解析和反转义案例。历史筛选背景见项目 notes，所选代码与源码锁在 fixtures 中。每次新的依赖选择及最终是否采用，以本次 selection.json 与 adoption.json 为准，不按本次覆盖增益事后挑选摘要。

{chr(10).join(details)}

## 3. 实际结果

| Commit | 修改可执行行覆盖（基线→策略） | 目标函数分支侧覆盖 | 最终 KLEE 秒 | 总计费秒（含 LLM/检查） | 真实回放去重输入 |
| --- | --- | --- | --- | --- | --- |
{chr(10).join(table)}

本次修改行覆盖增加 {improved} 例，总计费成本降低 {cheaper} 例。分支指标属于目标函数，不能称为整个 commit 的分支覆盖率；行覆盖 100% 不代表断言真假两侧或整个函数全覆盖。`unescape` 的目标是迁移新增的短包装函数，修改区域缺少覆盖提升空间，主要用于验证叶候选及回退机制。

是否具有局部探测降幅、是否摊薄生成与检查成本，必须分别读取本次数据。**候选数量、摘要采用数量、KTest 数量和摘要内部覆盖率都不是本课题的成功指标。** 当前有限重复主要用于检查决策链，需要更大评估集与多次重复才能评估方法有效性。

## 4. 可追溯证据与限制

证据根目录：`{OUT.as_posix()}`。`results.json` 为最终结果，`audit.json` 回读确认源码/模型原始回复/编译候选/相同驱动/真实回放/预算对应；每例 `selection.json`、`adoption.json`、`dependency-inventory.json` 记录逐项决策。`coverage/baseline`、`coverage/policy` 保存原始 profile、LLVM 导出、带次数源码、输入和 metrics；`commands.jsonl` 保留命令、退出码和耗时。

本次 {len(receipts)} 份新请求 receipt 记录 LLM 参与；草稿和未采用候选的生成费用均计入开销。每次模型回复中的原样代码另存为同目录 `summary.c`。本次命令与退出码见 commands.jsonl；历史工程排错记录在 notes，与当前重复分开。

布尔候选只在固定非空数字字符串域内检查；模型说明中的一般字面值行为不作为已验证保证。换成 `true/false` 等输入必须使当前候选失效并重新检查或回退。

局限：每例一次运行、有限输入域、人工冻结案例/目标/输入域、动态成本仅为驱动整体探测；数字案例仅采样核验；公共诊断模型与 KLEE-uclibc 仍有外部调用警告（见各 `*-klee.log.stderr`），未提供整库符号执行支持性证明；缓存清单尚非通用运行时缓存系统。覆盖统计只对应选定目标，不覆盖 commit 全部修改。当前数据不足以声称统计稳定加速或覆盖收益。

后续有效性实验应选择“基线在总预算内尚有未覆盖修改区域，且未修改内部依赖确实占据探索成本”的案例，再进行多次重复和阈值敏感性分析；不能把本轮零提升包装为覆盖率提高。

## 5. 复现

```text
# 项目根目录；已有成功运行证据时仅回读核验
python commit_policy_experiment.py record
# 所有完整运行/模型配置/Ubuntu 阶段命令见 README
```

完整阶段为 `fetch → build → prepare_cases → generate → refine → validate → evaluate → record`。编译和 KLEE 阶段在 Linux/WSL，模型和报告阶段在已安装 Python 依赖的环境运行。现有同名成功阶段按证据复用，不删除旧目录以强行重跑。
"""
    (OUT/'report.md').write_text(report,encoding='utf-8')
    print('Audit passed:',len(audit),'cases;',len(receipts),'fresh model requests',flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['fetch', 'build','prepare_cases','generate','refine','validate','evaluate','record'])
    stage = parser.parse_args().stage
    globals()[stage]()
