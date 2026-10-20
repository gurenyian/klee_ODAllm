"""Generate this run's KLEE entry using the existing configured LLM client."""
import json
import argparse
from pathlib import Path
import pilot

root = Path(__file__).resolve().parent
out = root / 'evidence/fullflow-20261015'
out.mkdir(exist_ok=True, parents=True)
args = argparse.ArgumentParser()
args.add_argument('stage', choices=['main', 'error', 'parser', 'boundary'], default='main', nargs='?')
stage = args.parse_args().stage
pilot.ARTIFACTS = out
cfg = pilot.load_llm_config_from_env()
cfg.max_tokens = max(cfg.max_tokens, 4096)
cfg.timeout_s = 90
client = pilot.OpenAICompatLLM(cfg)
if stage == 'main':
    prompt = (root / 'artifacts/harness_main_symbolic_strings_v4_prompt.txt').read_text(encoding='utf-8')
    data = pilot.generate_once(client, 'generated_main', prompt)
    main = pilot.function_text(data['main_code'], 'main')
    assert 'klee_make_symbolic(input, sizeof(input), "input")' in main
    assert 'case_idx' not in main
    (out / 'main.c').write_text(main+'\n', encoding='utf-8')
    (out / 'generation.json').write_text(json.dumps({'model': cfg.model,
        'prompt': 'generated_main_prompt.txt', 'raw_response': 'generated_main_response.txt',
        'entry': 'main.c', 'domain': '[1-9][0-9]{9}[Gg] plus NUL',
        'source': 'new LLM request unless generated_main.json already exists'}, indent=2), encoding='utf-8')
elif stage == 'error':
    prompt = '''Generate only a complete C replacement for git_error_set for a bounded KLEE experiment.
Return STRICT JSON with function, strategy, reasoning, stub_code.
The target is git_config_parse_int64. Observations: return status and *out only on success.
The target and driver never read git_error_last or error text. We deliberately exclude diagnostic
thread-local state from the observation set. Preserve signature void git_error_set(int error_class,
const char *fmt, ...); use a No-op, no allocation, no new external calls. This is the diagnostic
abstraction boundary; do not generate stubs for strlen, ctype, compiler overflow intrinsics or parser.
Original diagnostic function:\n'''+(out/'fix-git_error_set.c').read_text(encoding='utf-8')
    pilot.generate_once(client, 'diagnostic_summary', prompt)
elif stage == 'parser':
    prompt = '''Generate a domain-specialized on-demand dependency summary for git__strntol64.
Return STRICT JSON with function, strategy, reasoning, preconditions, preserved_observations, stub_code.
Signature: int git__strntol64(int64_t *result, const char *nptr, size_t nptr_len,
const char **endptr, int base).
This experiment's generated symbolic driver and the exact target guarantee ALL of these:
base==0; nptr_len==11; bytes 0..9 are decimal ASCII digits; byte0 is 1..9;
byte10 is G or g; byte11 is NUL; result/endptr addresses are valid.
Thus the decimal prefix always fits int64_t, conversion succeeds, and endptr points to byte10.
Preserve exactly these observable relationships: return 0; *result equals the decimal number
in the first TEN input bytes; if endptr nonnull, *endptr==nptr+10. Do not include new assumptions,
new symbolic objects or unconstrained return/output values. Implement the decimal relation with
a fixed ten-step loop in uint64_t. Do not implement suffix scaling; that belongs to the target.
Do not claim this replacement supports inputs outside these preconditions. No unresolved calls.
Use strategy Semantic_Binding. The upstream real-parser baseline completed all four paths in
about 37 seconds under a 60-second budget; this is a comparative reduction experiment, not
evidence that an abstraction is necessary for feasibility. Original parser:\n'''+(out/'fix-git__strntol64.c').read_text(encoding='utf-8')
    pilot.generate_once(client, 'parser_summary', prompt)
else:
    prompt = '''Generate a second KLEE-compatible int main(void), STRICT JSON field main_code.
Use the SAME symbolic object and input assumptions as the supplied main, 12 bytes named input.
Do not add input assumptions or concrete strings. This driver must retain the entire same domain.
Accumulate the ten digit prefix in uint64_t, calculate suffix-scaled product using unsigned __int128,
call git_config_parse_int64. Add explicit branch goals after the call based on the mathematical
limit = (uint64_t)INT64_MAX / (UINT64_C(1024)*1024*1024):
if val==limit, assert ret==0 and out==(int64_t)wide;
else if val==limit+1, assert ret!=0;
else use the original overflow/success oracle.
This makes KLEE solve for the largest valid and smallest overflowing prefixes using arithmetic
branch conditions, without selecting preexisting test inputs. Never observe out when ret!=0.
Keep constraints bitwise & and |. No case_idx, no concrete input array.
Original LLM main:\n'''+(out/'main.c').read_text(encoding='utf-8')
    data = pilot.generate_once(client, 'boundary_main', prompt)
    main = pilot.function_text(data['main_code'], 'main')
    assert 'case_idx' not in main
    (out/'boundary_main.c').write_text(main+'\n', encoding='utf-8')
print('Generated', stage, 'saved to', out)
