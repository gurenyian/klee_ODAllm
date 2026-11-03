"""Probe live, provisional typed-stub adoption on the pinned libgit2 parser."""

import argparse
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
from examples.online_summary.typed_stub import compile_typed_stub
from oda_commit import read_ktest


SIGNATURE = ("int git__strntol64(int64_t *result, const char *nptr, "
             "size_t nptr_len, const char **endptr, int base)")
PINNED_SOURCE_SHA256 = "a2720d4b7d6761c267f15fb97fe8465f7945136e5247a1948a00f30dbe5c019a"
PINNED_NATIVE_SHA256 = "dadfa5f8d79c31a313dfd09f7fb74cf63afc6e0ba157baaf6c5f13c684cad444"
CHANGED_LINES = [1434, 1435, 1440, 1441, 1446, 1447]


def instrument(source, bound_context=False, compiled_c=False):
    marker = SIGNATURE + "\n{"
    if source.count(marker) != 1:
        raise ValueError("Pinned parser definition not found exactly once")
    trigger = ("oda_online_typed_stub_state(0u, nptr, nptr_len, base)"
               if bound_context else "oda_online_stub_state(0u, 0u)")
    prefix = ("    unsigned oda_slot = " + trigger + ";\n"
              "    if (oda_slot) {\n" if bound_context else
              "    if (" + trigger + ") {\n")
    slot = "oda_slot - 1" if bound_context else "0u"
    evaluator = ("oda_online_compiled_stub(" if compiled_c else
                 "oda_online_typed_stub_eval(")
    return source.replace(marker, marker + "\n#ifdef ODA_POLICY\n" + prefix +
                          "        int oda_valid = 0;\n"
                          "        int oda_return = " + evaluator + slot + ", result, nptr, nptr_len, "
                          "endptr, base, &oda_valid);\n"
                          "        if (oda_valid) {\n"
                          "            oda_online_stub_used(0u);\n"
                          "            return oda_return;\n"
                          "        }\n"
                          "    }\n#endif", 1)


def command(arguments, **kwargs):
    result = subprocess.run([str(argument) for argument in arguments], text=True,
                            capture_output=True, **kwargs)
    if result.returncode:
        raise RuntimeError('Exit ' + str(result.returncode) + ': ' + result.stderr[-2000:])
    return result


def check_bounded_effects(original, candidate, source_tree, build_tree):
    start = original.index(SIGNATURE)
    end = original.index("\nint git_config_parse_int64", start)
    prefix = original[:start]
    original_parser = original[start:end].replace('git__strntol64(', 'oda_original_parser(', 1)
    candidate_parser = candidate.replace('git__strntol64(', 'oda_candidate_parser(', 1)
    samples = ['1K', '9G', '123M', '9876543210K', '9223372036854775807G',
               '9223372036854775808G', '9999999999999999999M']
    sample_literals = ', '.join('"' + value + '"' for value in samples)
    driver = '''static const char *samples[] = {''' + sample_literals + '''};
int main(void)
{
    for (unsigned index = 0; index < sizeof(samples) / sizeof(samples[0]); ++index) {
        const char *input = samples[index];
        for (int64_t initial = 0; initial <= 123; initial += 123) {
            int64_t actual = initial, proposed = initial;
            const char *actual_end = 0, *proposed_end = 0;
            int actual_return = oda_original_parser(&actual, input, strlen(input), &actual_end, 0);
            int proposed_return = oda_candidate_parser(&proposed, input, strlen(input), &proposed_end, 0);
            if (actual_return != proposed_return || actual != proposed ||
                (actual_end ? actual_end - input : -1) !=
                (proposed_end ? proposed_end - input : -1)) {
                fprintf(stderr, "mismatch input=%s initial=%lld\\n", input, (long long)initial);
                return 2;
            }
        }
    }
    return 0;
}
'''
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        source = directory / 'check.c'
        binary = directory / 'check'
        source.write_text(prefix + original_parser + '\n' + candidate_parser + '\n' + driver,
                          encoding='utf-8')
        klee_root = Path(os.environ.get('ODA_KLEE_ROOT', '/snap/klee/current/usr/local'))
        command([os.environ.get('ODA_CLANG', 'clang-13'), '-std=c11', '-O1',
                 '-I' + str(klee_root / 'include'),
                 '-I' + str(source_tree / 'include'),
                 '-I' + str(source_tree / 'src/libgit2'),
                 '-I' + str(source_tree / 'src/util'),
                 '-I' + str(build_tree / 'gen_headers'), source, '-o', binary], timeout=10)
        command([binary], timeout=3)
    return len(samples) * 2


def request(output, parser_source):
    started = time.time()
    context = Path(os.environ["ODA_ONLINE_CONTEXT"]).read_text(encoding="utf-8")
    bound_context = os.environ.get('ODA_ONLINE_BOUND_CONTEXT') == '1'
    compiled_c = os.environ.get('ODA_ONLINE_BITCODE') == '1'
    variant = int(os.environ['ODA_ONLINE_VARIANT']) if bound_context else 0
    event = dict(trigger_time=started, parent_pid=os.getppid(),
                 context=context, variant=variant, adopted=False, compiler_checked=False,
                 vm_compiled=False)
    try:
        event["parent_argv"] = [os.fsdecode(part) for part in
                                Path(f'/proc/{event["parent_pid"]}/cmdline').read_bytes().split(b"\0")
                                if part]
    except OSError:
        event["parent_argv"] = []
    try:
        if "constraints (KQuery):" not in context or "arguments:" not in context:
            raise ValueError("Patched KLEE did not provide live path constraints")
        if bound_context and ('input_binding: complete_object' not in context or
                              'input_byte[0]:' not in context):
            raise ValueError('Patched KLEE did not provide typed input bytes')
        original = parser_source.read_text(encoding="utf-8")
        start = original.index(SIGNATURE)
        end = original.index("\nint git_config_parse_int64", start)
        dependency = original[start:end].strip()
        target = original[end:original.index("\n#define RAW_N", end)].strip()
        config = load_llm_config_from_env()
        config.retries = 0
        config.timeout_s = min(config.timeout_s, 35)
        config.max_tokens = 2400
        harness = original[original.index("#define RAW_N", end):]
        body_rules = ("Use ordinary C control flow, local variables and arithmetic, including for loops "
                      "and ++ if useful. Do not call other functions or use globals; the generated "
                      "function must be self-contained. " if compiled_c else
                      "Allowed body: initialized int/size_t/uint64_t locals, assignments, "
                      "if/else, while, nptr[index] reads, *result and *endptr writes, and return. "
                      "For endptr use exactly *endptr = nptr + index. For loops use index = index + 1. "
                      "Do not use calls, helpers, for loops, ++, --, break, goto, macros, or ternary expressions. ")
        prompt = ("Produce a simplified C definition of git__strntol64 with exactly its original "
                  "signature. Preserve the parser's return, conditional *result write and conditional "
                  "*endptr write for inputs reachable under the supplied harness constraints. "
                  "The harness constructs only decimal digits starting with 1-9 followed by K/M/G; "
                  "avoid the original whitespace/sign/base-detection branches but retain int64 overflow "
                  "behavior. The actual base argument is 0; the original chooses decimal base 10 "
                  "because the first character is 1-9. Do not use base in the stub body. "
                  "Stop the digit loop BEFORE the K/M/G suffix, so *endptr points at that suffix. "
                  + body_rules +
                  "Use numeric 9223372036854775807ULL for the upper bound. "
                  "Do not replace the target function. Return only C source. This is a candidate, "
                  "not a proof of equivalence.\nDependency:\n" + dependency +
                  "\nChanged target:\n" + target + "\nInput harness:\n" + harness +
                  "\nLive KLEE state:\n" + context)
        event.update(model=config.model, prompt=prompt,
                     source_sha256=hashlib.sha256(dependency.encode()).hexdigest())
        source_tree = Path(os.environ["ODA_LIBGIT_SOURCE_TREE"])
        build_tree = Path(os.environ["ODA_LIBGIT_BUILD_TREE"])
        event['attempts'] = []
        for attempt in range(2):
            response = OpenAICompatLLM(config).generate(prompt, system="Return only C source.")
            event["response"] = response
            output.mkdir(parents=True, exist_ok=True)
            candidate_name = (f'candidate-{variant}-{attempt + 1}.c' if bound_context else
                              f'candidate-{attempt + 1}.c')
            (output / candidate_name).write_text(response, encoding="utf-8")
            (output / "candidate.c").write_text(response, encoding="utf-8")
            candidate = response.strip()
            if candidate.startswith("```"):
                candidate = candidate.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            try:
                if candidate.count(SIGNATURE) != 1 or "git_config_parse_int64" in candidate:
                    raise ValueError("Candidate does not contain exactly the required parser definition")
                command([os.environ.get("ODA_CLANG", "clang-13"), "-std=c11", "-O1",
                         "-Werror=uninitialized", "-x", "c",
                         "-I" + str(source_tree / "include"),
                         "-I" + str(source_tree / "src/libgit2"),
                         "-I" + str(source_tree / "src/util"),
                         "-I" + str(build_tree / "gen_headers"),
                         "-fsyntax-only", "-"], input="#include \"util.h\"\n"
                         + candidate, timeout=10)
                event["compiler_checked"] = True
                if not compiled_c:
                    program = compile_typed_stub(candidate, 'git__strntol64',
                                                 ('result', 'nptr', 'nptr_len', 'endptr', 'base'))
                event['bounded_checks'] = check_bounded_effects(original, candidate,
                                                                source_tree, build_tree)
                if compiled_c:
                    bitcode = output / f'stub-{variant}.bc'
                    command([os.environ.get('ODA_CLANG', 'clang-13'), '-std=c11', '-O1',
                             '-emit-llvm', '-x', 'c',
                             f'-Dgit__strntol64=oda_online_generated_{variant}',
                             '-c', '-', '-o', bitcode],
                            input='#include <stdint.h>\n#include <stddef.h>\n' + candidate,
                            timeout=10)
                event['attempts'].append(dict(number=attempt + 1, accepted=True))
                break
            except Exception as exc:
                event['attempts'].append(dict(number=attempt + 1, accepted=False,
                                              reason=str(exc)[-1000:]))
                if attempt == 1:
                    raise
                prompt += ('\nPrevious candidate failed checking: ' + str(exc)[-1000:] +
                           '\nFix the candidate while respecting the stated body rules.\n')
                event['repair_prompt'] = prompt
        if compiled_c:
            event.update(bitcode_compiled=True, adopted=True)
        else:
            (output / f"stub-{variant}.txt").write_text(str(len(program)) + "\n" +
                                               "\n".join(map(str, program)) + "\n", encoding="ascii")
            event.update(vm_compiled=True, adopted=True, program_words=len(program))
    except Exception as exc:
        event.update(failure=type(exc).__name__, failure_detail=str(exc))
    event["seconds"] = time.time() - started
    output.mkdir(parents=True, exist_ok=True)
    name = f'request-{variant}.json' if bound_context else 'request.json'
    (output / name).write_text(json.dumps(event, indent=2) + "\n", encoding="utf-8")
    return int(event["adopted"])


def replay_probe(output, source_tree, native_binary):
    if hashlib.sha256(native_binary.read_bytes()).hexdigest() != PINNED_NATIVE_SHA256:
        raise ValueError('Native replay binary differs from the pinned original libgit2 pilot')
    report_path = output / 'report.json'
    report = json.loads(report_path.read_text(encoding='utf-8'))
    for label in ('baseline', 'policy'):
        directory = output / 'replay' / label
        directory.mkdir(parents=True, exist_ok=True)
        unique = {}
        for test in sorted((output / label).glob('*.ktest')):
            objects = read_ktest(test)
            raw = [value for name, value in objects if name == 'raw']
            if len(raw) != 1 or len(raw[0]) != 42:
                raise ValueError('Unexpected KTest input contract: ' + str(test))
            unique.setdefault(raw[0], test)
        valid_profiles = []
        replay_seconds = 0.0
        rows = []
        for index, (raw, test) in enumerate(unique.items()):
            profile = directory / (str(index) + '.profraw')
            environment = dict(os.environ, LLVM_PROFILE_FILE=str(profile))
            started = time.time()
            try:
                result = subprocess.run([str(native_binary)], input=raw + '\n',
                                        env=environment, text=True, capture_output=True, timeout=3)
                valid = result.returncode == 0 and bool(re.fullmatch(r'-?\d+ -?\d+',
                                                                      result.stdout.strip())) and profile.is_file()
                failure = result.stderr[-300:] if not valid else None
            except subprocess.TimeoutExpired:
                valid, failure = False, 'native replay timeout'
            replay_seconds += time.time() - started
            rows.append(dict(test=str(test), valid=valid, failure=failure))
            if valid:
                valid_profiles.append(profile)
        (directory / 'replays.json').write_text(json.dumps(rows, indent=2) + '\n', encoding='utf-8')
        group = report['groups'][label]
        group.update(unique_inputs=len(unique), valid_real_replays=len(valid_profiles),
                     invalid_real_replays=len(unique) - len(valid_profiles),
                     replay_seconds=replay_seconds,
                     total_charged_seconds=group['seconds'] + replay_seconds)
        if valid_profiles:
            merged = directory / 'merged.profdata'
            command(['llvm-profdata-13', 'merge', '-sparse', *valid_profiles, '-o', merged])
            source = source_tree / 'src/libgit2/config.c'
            shown = command(['llvm-cov-13', 'show', native_binary,
                             '-instr-profile=' + str(merged),
                             '-name=git_config_parse_int64', source]).stdout
            (directory / 'coverage-lines.txt').write_text(shown, encoding='utf-8')
            hits = []
            executable = []
            for line in shown.splitlines():
                match = re.match(r'^\s*(\d+)\|\s*([^|]*)\|', line)
                if match and int(match[1]) in CHANGED_LINES and match[2].strip() != '-':
                    executable.append(int(match[1]))
                    if float(match[2].strip().rstrip('kMGT')) > 0:
                        hits.append(int(match[1]))
            group['real_changed_coverage'] = dict(executable_lines=sorted(executable),
                                                  covered_lines=sorted(hits),
                                                  hit=len(hits), total=len(executable))
    report['native_replay_sha256'] = PINNED_NATIVE_SHA256
    report_path.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return report


def probe(output, parser_source, source_tree, build_tree, budget, klee, native_binary=None,
          bound_context=False, compiled_c=False):
    if compiled_c and not bound_context:
        raise ValueError('Compiled C mode requires live typed input binding')
    if output.exists():
        raise ValueError("Use a new output directory")
    output.mkdir(parents=True)
    original = parser_source.read_text(encoding="utf-8")
    if hashlib.sha256(parser_source.read_bytes()).hexdigest() != PINNED_SOURCE_SHA256:
        raise ValueError("Parser source differs from the pinned libgit2 pilot")
    policy_source = output / "policy.c"
    policy_source.write_text('#include "typed_stub_runtime.h"\n' +
                             instrument(original, bound_context, compiled_c), encoding="utf-8")
    klee_root = Path(os.environ.get("ODA_KLEE_ROOT", "/snap/klee/current/usr/local"))
    includes = ["-I" + str(klee_root / "include"), "-I" + str(EXAMPLE),
                "-I" + str(source_tree / "include"),
                "-I" + str(source_tree / "src/libgit2"),
                "-I" + str(source_tree / "src/util"),
                "-I" + str(build_tree / "gen_headers")]
    for label, source in (("baseline", parser_source), ("policy", policy_source)):
        command(["clang-13", "-std=c11", "-O0", "-g", "-emit-llvm", "-Xclang",
                 "-disable-O0-optnone", *includes, *(["-DODA_POLICY"] if label == "policy" else []),
                 "-c", source, "-o", output / (label + ".bc")], timeout=30)
    command(["clang-13", "-O2", "-shared", "-fPIC", EXAMPLE / "dynamic_hook.c",
             "-o", output / "dynamic_hook.so"], timeout=30)
    environment = dict(os.environ)
    environment.pop("LD_PRELOAD", None)
    library_dir = klee_root.parent / "lib/x86_64-linux-gnu"
    if library_dir.is_dir():
        environment["LD_LIBRARY_PATH"] = str(library_dir) + ":" + environment.get("LD_LIBRARY_PATH", "")
    groups = {}
    for label in ("baseline", "policy"):
        group_env = dict(environment)
        if label == "policy":
            group_env.update(LD_PRELOAD=str(output / "dynamic_hook.so"),
                             ODA_ONLINE_CONTEXT=str(output / "live-context.txt"),
                             ODA_ONLINE_CONTEXT_TRACE=str(output / "live-context-trace.txt"),
                             ODA_ONLINE_TRACE=str(output / "selection-trace.jsonl"),
                             ODA_ONLINE_REQUEST=str(Path(__file__).resolve()),
                             ODA_ONLINE_PYTHON=sys.executable,
                             ODA_ONLINE_EVENT_DIR=str(output / ("events" if bound_context else "event")),
                             ODA_ONLINE_SITE_COUNT="1", ODA_ONLINE_MAX_REQUESTS="2" if bound_context else "1",
                             ODA_ONLINE_TIMEOUT_MS=str(min(60000, budget * 1000)),
                             ODA_LIBGIT_SOURCE=str(parser_source),
                             ODA_LIBGIT_SOURCE_TREE=str(source_tree),
                             ODA_LIBGIT_BUILD_TREE=str(build_tree))
            if bound_context:
                group_env['ODA_ONLINE_BOUND_CONTEXT'] = '1'
            if compiled_c:
                group_env.update(ODA_ONLINE_BITCODE='1',
                                 ODA_ONLINE_BITCODE_DIR=str(output / 'events'))
        started = time.time()
        result = subprocess.run([str(klee), "--libc=klee", "--external-calls=concrete",
                                 "--external-call-warnings=all", "--max-time=" + str(budget) + "s",
                                 "--max-memory=2000", "--max-solver-time=10s", "--max-tests=64",
                                 "--output-dir=" + str(output / label), str(output / (label + ".bc"))],
                                env=group_env, text=True, capture_output=True, timeout=budget + 10)
        (output / (label + ".stderr")).write_text(result.stderr, encoding="utf-8")
        finished = time.time()
        groups[label] = dict(started=started, finished=finished, seconds=finished - started,
                             exit_code=result.returncode,
                             tests=len(list((output / label).glob("*.ktest"))),
                             errors=[path.name for path in (output / label).glob("*.err")])
    trace_path = output / "selection-trace.jsonl"
    trace = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    event_paths = (sorted((output / 'events').glob('request-*.json')) if bound_context else
                   [output / 'event/request.json'])
    events = [json.loads(path.read_text(encoding='utf-8')) for path in event_paths if path.exists()]
    adopted = any(row["decision"] == "adopted" for row in trace)
    used = sum(row["decision"] == "stub_used" for row in trace)
    hook = 'oda_online_typed_stub_state' if bound_context else 'oda_online_stub_state'
    if not events or not any(row["decision"] == "request" for row in trace) or not (
            groups["policy"]["exit_code"] == 0 and
            all(groups["policy"]["started"] <= event["trigger_time"] <= groups["policy"]["finished"]
                and str(output / "policy.bc") in event["parent_argv"] for event in events) and
            "calling external: " + hook + "(" in (output / "policy.stderr").read_text() and
            adopted == any(event["adopted"] for event in events)):
        raise RuntimeError("Real libgit2 live-trigger evidence is incomplete")
    report = dict(commit="1e9bbdc068642beb7cecd780d4c58e9571a0d787",
                  dependency="git__strntol64", budget_seconds=budget, groups=groups,
                  parser_source_sha256=hashlib.sha256(original.encode()).hexdigest(),
                  request_in_klee_process=True,
                  live_input_binding=bound_context,
                  compiled_c=compiled_c,
                  requests=len(events),
                  candidate_compiler_checked=any(event.get("compiler_checked", False) for event in events),
                  candidate_adopted=adopted, candidate_used_events=used,
                  candidate_equivalence_proven=False,
                  coverage_gain_claimed=False)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return replay_probe(output, source_tree, native_binary) if native_binary else report


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "0" and os.environ.get("ODA_LIBGIT_SOURCE"):
        print(request(Path(os.environ["ODA_ONLINE_EVENT_DIR"]),
                      Path(os.environ["ODA_LIBGIT_SOURCE"])))
        raise SystemExit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--source-tree", type=Path)
    parser.add_argument("--build-tree", type=Path)
    parser.add_argument("--budget", type=int, default=60)
    parser.add_argument("--klee", type=Path, default=Path("/tmp/oda-klee-build/bin/klee"))
    parser.add_argument("--native-replay", type=Path)
    parser.add_argument("--replay-only", action="store_true")
    parser.add_argument("--bound-context", action="store_true")
    parser.add_argument("--compiled-c", action="store_true")
    args = parser.parse_args()
    if args.replay_only:
        if not args.source_tree or not args.native_replay:
            parser.error('--replay-only needs --source-tree and --native-replay')
        print(json.dumps(replay_probe(args.output.resolve(), args.source_tree.resolve(),
                                      args.native_replay.resolve()), indent=2))
        raise SystemExit(0)
    if not args.source or not args.source_tree or not args.build_tree or args.budget < 5:
        parser.error("--source, --source-tree, --build-tree and a budget of at least 5 seconds are required")
    print(json.dumps(probe(args.output.resolve(), args.source.resolve(), args.source_tree.resolve(),
                           args.build_tree.resolve(), args.budget,
                           args.klee.resolve(), args.native_replay.resolve() if args.native_replay else None,
                           args.bound_context, args.compiled_c),
                     indent=2))
