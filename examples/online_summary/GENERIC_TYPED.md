# Commit-driven online typed-stub mode

`run_dynamic.py --typed-stub` is the commit-driven entry point. It does not
name a repository or dependency function in its implementation. Given a C
commit, a compilable source set, a symbolic harness and a changed target, it:

1. Extracts Clang AST call/data-flow facts and changed lines. A reachable,
   relevant, unchanged repository-internal dependency with an internal callee
   is considered only if its ABI fits the typed adapter. Rejections are saved
   in `selection-audit.json`; no eligible site yields `no_candidate` rather
   than pretending that a summary ran.
2. Builds ordinary and instrumented bitcode from the same new-version source.
   At each reached eligible dependency entry (up to the request cap), the
   **running KLEE policy process** invokes `typed_request.py`. Patched KLEE
   exports the current KQuery and ABI-specific symbolic input binding.
   The parser ABI includes pointer/length/base expressions and symbolic input
   bytes; the scalar ABI exports the integer expression. The prompt binds
   these to actual formal names, together with the original dependency,
   internal callees, changed target and harness. In the default typed mode,
   a restricted Clang-AST compiler translates model-produced C into the
   prelinked symbolic VM. Each reach gets a separate program slot.
   Failed requests or VM execution fall back to the original function.
   `--max-requests` bounds model calls (four by default in typed mode).
   An export sequence must match the host callback, so a stale context file
   cannot be mistaken for the current path.
   Add `--compiled-c` to replace the restricted VM with a same-process
   LLVM-bitcode loader for ordinary C candidates. The same AST-derived
   candidate selection, per-state requests, native replay, and fallback remain.
   The loader checks the exact call signature, rejects globals and external
   or indirect calls, and accepts supported LLVM intrinsics and local stack
   allocations before symbolically executing the newly appended function
   with the current arguments. It does not compile inside KLEE: the request
   subprocess runs Clang while KLEE is paused at the hook, then KLEE loads
   the resulting bitcode before resuming that state.
   This mode additionally supports `int(unsigned int, unsigned int *)`
   dependencies when the output pointer is write-only in the selected
   function. Output reads or pointer escape are rejected because no old-value
   memory snapshot is provided to the model.
3. Replays both groups' KTests on the unmodified native new-version program.
   Timed-out or invalid replays are recorded but excluded from LLVM coverage.
   `report.json` contains changed executable lines, real covered lines,
   request/adoption/use counts and separately charged KLEE/replay times.

Example, from WSL with a patched state-aware KLEE:

```bash
python examples/online_summary/run_dynamic.py \
  --typed-stub --repo /path/to/repo --commit FULL_SHA \
  --sources src/target.c src/dependency.c harness.c \
  --harness harness.c --target-file src/target.c --target target_function \
  --state-aware-klee /path/to/patched/klee \
  --cflag=-I/path/to/project/include \
  --output /path/to/new/evidence --budget 90
```

For C-bitcode mode, add `--compiled-c` and use KLEE 3.2 patched with
`klee-v3.2-online-c-complete.patch` (not the older state-context patch).
The current patch also proves mutable-array element counts against the live
KLEE object bound, including symbolic lengths constrained by the current path.
Without that exported proof, memory-stub requests fail closed.
For the pinned KLEE source checkout, apply once and rebuild:

```bash
git -C /tmp/oda-klee-src apply "$(pwd)/examples/online_summary/klee-v3.2-online-c-complete.patch"
cmake --build /tmp/oda-klee-build --target klee -j 4
```

The `--sources` list must include every object needed to link the target and
the harness; project-specific headers, generated headers and libraries require
`--cflag`/`--ldflag`. The harness must give KLEE symbolic input and permit
deterministic native replay. Configure the model with `ODA_LLM_API_KEY`,
`ODA_LLM_MODEL` and optional `ODA_LLM_BASE_URL`. Evidence is under the fresh
output directory: `site-inventory.json`, `selection-audit.json`,
`selection-trace.jsonl`, `events/prompt-*-variant-*.txt`,
`events/site-*-variant-*.json`,
`replay/*/results.json`, `replay/*/coverage-lines.txt`, and `report.json`.

**Scope:** The VM adapter supports
`int(int64_t *, const char *, size_t, const char **, int)` with arbitrary
function/formal names and a restricted C body. Compiled-C mode also supports
`int`/`void` scalar-input plus write-only 32-bit output functions, and bounded
`int(T *, size_t)` byte/integer arrays; it permits more C syntax but rejects
unsupported LLVM IR. The scalar binding preserves a symbolic integer, while
the parser binding preserves byte expressions, 64-bit calculations and
conditional result/end-pointer writes.
It does **not** automatically summarize every C ABI, arbitrary memory effects,
indirect calls, C++, or all build systems. The generic entry can audit and
report `no_candidate` for a supplied compilable commit, not guarantee summary
adoption or coverage gain for every commit. Memory export requires a
concretely resolvable pointer and captures at most 64 bytes of its object;
an unresolved pointer or larger object fails closed to the original function.
This is a snapshot of symbolic expressions and constraints, **not** solved
concrete input or proof that the model inferred its semantics correctly. The
model also relies on the harness. Candidate compilation is **not** an equivalence
proof; only coverage reached by native original-code replay is claimed.
Matched total-cost ISSTA experiments still need multi-commit sampling and
budget accounting including shared preparation and invalid replay attempts.

The mock-model synthetic scalar experiment at
`evidence/online-scalar-compiled-c-20261028-01/evidence/report.json` selected
`complex_update` from its internal-callee graph, loaded one C stub in the
running KLEE process, and replayed 3/3 baseline versus 1/1 policy KTests on
the original new-version program. Both hit the single changed executable
line; charged time was 0.11s versus 0.85s. This verifies the new ABI path,
not a coverage gain or real upstream result.

Two fresh **live-model** repetitions on the multi-line synthetic commit are
saved at `evidence/online-scalar-complex-live-20261028-01/evidence` and `-02`.
Each used six state-triggered model requests, loaded six C variants, and
replayed every generated input on the original native new-version code (3/3
baseline, 5/5 policy). LLVM coverage of the 12 executable changed lines was
9/12 baseline versus 12/12 policy in both runs. The configured KLEE cap was
60s per group; charged KLEE-plus-replay wall time was 67.00/8.69s and
66.90/8.98s. The baseline was time-censored and exceeded its configured cap
by several seconds before stopping; these are **not** strict equal-wall-cost
measurements. Build preparation is shared and excluded. This is a positive
feasibility result for online LLM/compiled-C on a synthetic commit, not
evidence of gain on a real upstream project or all-input equivalence.
