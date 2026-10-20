"""One-commit libgit2 ODA pilot: source slice -> LLM summaries/main -> KLEE C.

The C harness and dependency implementations are LLM outputs. This adapter only
extracts unchanged upstream target functions and assembles generated sections.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / "artifacts"
sys.path.insert(0, str(ROOT))

from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env


TARGET = "git_config_parse_int64"
FIX_SHA = "1e9bbdc068642beb7cecd780d4c58e9571a0d787"
PARENT_SHA = "95ff8c2baceb270469657663ded9934d5faf5627"


def function_text(source: str, name: str) -> str:
    match = re.search(r"(?m)^\s*(?:int|void|size_t)\s+" + re.escape(name) + r"\s*\(", source)
    if not match:
        raise ValueError(f"function not found: {name}")
    opening = source.find("{", match.end())
    if opening < 0:
        raise ValueError(f"function has no body: {name}")
    depth = 0
    for pos in range(opening, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[match.start() : pos + 1].strip()
    raise ValueError(f"unclosed function: {name}")


def direct_calls(func: str) -> list[str]:
    body = func[func.index("{") + 1 :]
    body = re.sub(r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\])*\"", " ", body, flags=re.S)
    excluded = {"if", "for", "while", "switch", "sizeof", "return"}
    return sorted({n for n in re.findall(r"\b([A-Za-z_]\w*)\s*\(", body) if n not in excluded})


def slice_lines(path: Path, first: int, last: int) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(f"{n}: {lines[n-1]}" for n in range(first, min(last, len(lines)) + 1))


def parse_json_reply(raw: str) -> dict:
    cleaned = raw.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def dependency_name(label: str) -> str:
    match = re.search(r"\b([A-Za-z_]\w*)\s*\(", label)
    return match.group(1) if match else label.strip()


def generate_once(client: OpenAICompatLLM, stem: str, prompt: str) -> dict:
    prompt_path = ARTIFACTS / f"{stem}_prompt.txt"
    raw_path = ARTIFACTS / f"{stem}_response.txt"
    json_path = ARTIFACTS / f"{stem}.json"
    prompt_path.write_text(prompt, encoding="utf-8")
    if json_path.exists():
        return json.loads(json_path.read_text(encoding="utf-8"))
    raw = client.generate(prompt, request_tag=f"libgit2_{stem}")
    raw_path.write_text(raw, encoding="utf-8")
    data = parse_json_reply(raw)
    json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def main() -> None:
    fixed = function_text((ARTIFACTS / "fix/src/libgit2/config.c").read_text(encoding="utf-8"), TARGET)
    parent = function_text((ARTIFACTS / "parent/src/libgit2/config.c").read_text(encoding="utf-8"), TARGET)
    deps = direct_calls(fixed)
    expected = {"git__strntol64", "git__multiply_int64_overflow", "git_error_set", "strlen"}
    if set(deps) != expected:
        raise ValueError(f"unexpected direct dependency set: {deps}")

    util = ARTIFACTS / "fix/src/util/util.c"
    integer = ARTIFACTS / "fix/src/util/integer.h"
    errors = ARTIFACTS / "fix/src/util/errors.c"
    test = function_text((ARTIFACTS / "fix/tests/libgit2/config/read.c").read_text(encoding="utf-8"), "test_config_read__number_suffix_overflow")

    context = (
        "Upstream target at fix SHA:\n" + fixed +
        "\n\nUpstream implementation of git__strntol64:\n" + slice_lines(util, 34, 136) +
        "\n\nUpstream overflow helper (compiler intrinsic and fallback):\n" + slice_lines(integer, 75, 90) +
        "\n" + slice_lines(integer, 168, 210) +
        "\n\nUpstream error reporting implementation:\n" + slice_lines(errors, 160, 195) +
        "\n\nUpstream regression test:\n" + test
    )

    spec_prompt = f"""You are adapting this exact libgit2 C function for bounded KLEE execution.
Use on-demand abstraction: inspect only its direct external calls and the supplied source slices.
Return STRICT JSON with target_function and dependencies. Each dependency has function,
strategy, reasoning, stub_code. Strategies: Semantic_Binding, Bounded_Concrete,
Symbolic_Output, No-op. Every stub_code must be a complete C function definition.

Required names and signatures:
- int git__strntol64(int64_t *result, const char *nptr, size_t nptr_len, const char **endptr, int base)
- int git__multiply_int64_overflow(int64_t *out, int64_t one, int64_t two)
- void git_error_set(int error_class, const char *fmt, ...)
- size_t strlen(const char *s)

For git__strntol64 preserve parse success/failure, parsed signed value, and endptr
position. Support base 0 with decimal/octal/hex prefixes, optional sign and bounded
input length 32. Reject overflow. Do not invent unconstrained independent return or
output values. For multiplication preserve the exact signed int64 overflow condition
and only write out on success. A diagnostic-only error setter may be No-op because
this pilot checks return code and out value, not the thread-local error text.
For strlen return the actual bounded length; do not make its return symbolic.
No stub may call another unresolved non-libc libgit2 function. Avoid pruning feasible
paths with assumptions. Do not reproduce the target function as a stub.

{context}
"""

    cfg = load_llm_config_from_env()
    cfg.max_tokens = max(cfg.max_tokens, 4096)
    client = OpenAICompatLLM(cfg)
    spec = generate_once(client, "oda_spec", spec_prompt)
    items = spec.get("dependencies", [])
    if {dependency_name(item.get("function", "")) for item in items} != expected or len(items) != len(expected):
        raise ValueError("LLM omitted or duplicated a required dependency")
    if any(not item.get("stub_code") for item in items):
        raise ValueError("LLM returned an empty dependency implementation")

    main_prompt = f"""Generate only a KLEE-compatible C int main(void) function for the
unchanged upstream git_config_parse_int64 shown below. Return STRICT JSON with
one field main_code. Do not provide dependency implementations or target code.

The test input must be a genuinely symbolic string, not a symbolic index or a
selection from the upstream regression cases. Declare char input[12]. Call
klee_make_symbolic(input, sizeof(input), "input") so KLEE controls the contents
of the complete string object. Constrain input[0] to ASCII digits '1'..'9',
input[1] through input[9] individually to '0'..'9' using one non-short-circuit
bitwise '&' expression per byte, input[10] to either 'G' or 'g' using bitwise '|',
and input[11] to '\\0'. The nonzero first digit ensures base-0 parsing is decimal.
Do not use '&&' or '||' inside any klee_assume call, because
short-circuit evaluation can invoke klee_assume(false) on an infeasible path. This
defines a 10-digit decimal value followed by a gigabyte suffix, while leaving all
10 digits and the suffix case for KLEE to solve. Do not add any concrete sample
input, index variable, or constraints that select a particular numeric value.

Build a reference result from the symbolic digit bytes: accumulate the decimal
number in uint64_t, then compute its product by 1024*1024*1024 in unsigned
__int128. The 10-digit decimal prefix itself always fits in int64_t. Call
git_config_parse_int64(&out, input). If the wide product is greater than
INT64_MAX, assert that ret != 0. Otherwise assert ret == 0 and that out equals
the wide product converted to int64_t. Use klee_assert for all checks. Initialize
out before the call and never inspect out after a failed parse. Keep the code
valid in both KLEE and native replay builds using libkleeRuntest.

Target signature: int git_config_parse_int64(int64_t *out, const char *value)
Upstream regression test for semantic context only (do not reuse its concrete
strings as test inputs):\n{test}
"""
    generated_main = generate_once(client, "harness_main_symbolic_strings_v4", main_prompt).get("main_code", "")
    if "int main(" not in generated_main:
        raise ValueError("LLM did not return int main")
    generated_main = function_text(generated_main, "main")

    prelude = """/* Assembled by pilot.py from exact upstream source and LLM outputs. */
#include <klee/klee.h>
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <limits.h>
#include <assert.h>
#include <string.h>
#define GIT_ERROR_CONFIG 0
void git_error_set(int error_class, const char *fmt, ...);
"""
    stub_code = "\n\n".join(str(item["stub_code"]) for item in items)
    for label, body in (("fix", fixed), ("parent", parent)):
        harness = "\n\n".join((prelude, stub_code, body, generated_main)) + "\n"
        (ARTIFACTS / f"harness_{label}.c").write_text(harness, encoding="utf-8")

    native_prelude = "#include <stdint.h>\n#include <assert.h>\n#include <klee/klee.h>\n#include <git2.h>\n"
    (ARTIFACTS / "native_main.c").write_text(
        native_prelude + "\n" + generated_main + "\n", encoding="utf-8"
    )

    metadata = {
        "target": TARGET,
        "fix_sha": FIX_SHA,
        "parent_sha": PARENT_SHA,
        "direct_dependencies": deps,
        "strategies": {dependency_name(item["function"]): item.get("strategy") for item in items},
        "llm_model": cfg.model,
        "source": "exact upstream function bodies from tarball snapshots",
        "main": "LLM-generated symbolic string harness: 10 decimal digits plus G/g suffix",
    }
    (ARTIFACTS / "generation_metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
