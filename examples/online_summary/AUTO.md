# Commit-bound automatic online setup

For new experiments use the root `run_offline.py` entrypoint and
[offline workflow](../../docs/offline-workflow.md). It defaults to direct linking,
up to three rounds and a fresh KLEE process per round. Online CLI options and
live checkpoints are rejected by the public entrypoints. This file also documents
legacy online modes; their ABI filters do not apply to offline direct linking.

The legacy commands below are historical documentation, not approved experiment
commands. Confirm the mode/version before any new run; see the root AGENTS.md.

`run_auto.py` connects the existing validated LLM harness generator to the
online compiled-C stub runner. It is not tied to a function name or commit SHA.
The automatic policy considers only repository functions called directly by
the changed target as summary sites. It still inspects deeper reachable calls
for effect evidence, but does not count or instrument them as summary sites.
An outer function with unbound transitive state or external effects is
rejected before the LLM request; returning the right value while dropping
those effects is not a complete outer summary. Reports record
`dependency_scope`, the direct selection audit, and
`transitive_context_dependencies` separately.

## Same-signature offline direct link

`--offline-direct-link --offline-rounds 2` selects direct repository callees
without the online loader's generic ABI filter. The model returns JSON containing
a C compound `body` or `body:null` with a reason.
The tool keeps the original function declaration and replaces
its body in an isolated policy source copy. The policy bitcode is rebuilt before
KLEE. This supports ordinary C signatures such as pointer returns and varargs
at the compiler level. The original source remains in baseline bitcode and
native replay. Each policy round saves KLEE call-entry expressions, per-test
KQuery files, and errors. It also logs solver queries taking at least 100 ms,
including timed-out queries. Later rounds regenerate only candidates named in
an error stack or implicated by measured budget-exhaustion costs, retaining other
bodies. A budget-only stop without an implicated candidate does not trigger
speculative regeneration. If feedback produces no changed
body, iteration stops and retains the prior KLEE result instead of rerunning it.

The first body is generated before policy KLEE has measured any solver cost.
When no measured call must be removed, the model may return the exact original
body; the report counts it as executed but not as an effective summary.
Direct-link responses reserve 4,000 to 6,000 output tokens for the C body. Bounded transitive
source context (32,000 characters, whole functions) and the dependency graph are
provided without adding deeper summary sites. Omitted sources are listed.

After a solver timeout, callees observed above the candidate on the timeout
stack become mandatory replacements. After a whole-run budget stop, KLEE's
`run.istats` call-edge query time identifies costly calls in the candidate's
reachable subtree: each must account for at least 1 second and 10% of the run's total
query time. These are observed costs for this run, not a general function
ranking. The generated source
cannot reference those helpers; a linked LLVM symbol-reference check also rejects
wrappers and statically visible aliases that reach them. Opaque indirect targets
are not proven by this check. Retained measured costly calls
reject the candidate; `body:null` is an explicit generation failure. If all required
bodies cannot be generated/compiled, status is `no_acceptable_summary`, with no
policy KLEE run. A previously failed body is not silently reused. Each policy
round saves `measured-cost.json` with cumulative KLEE `run.stats` query and
solver times, query counts, call-edge query time, KLEE wall time, logged query durations above the
100 ms threshold, and timeout stacks; the linked-call audit is
`measured-call-audit.json`. Individual logged query durations have no state ID;
`run.istats` attributes cumulative query time to observed call edges.
On a validation rejection, the next round receives that site's rejected body,
the named violating calls, the previous measured KLEE evidence, and source-backed TLS error-state
obligations when those effects are present. Compilation diagnostics are returned
with the same candidate-specific feedback. A final-round rejection has no retry.

Feedback includes the previous body, the failing test's path constraints and
the last two failed solver queries. Whole formulas are passed up to 24,000
characters each; larger formulas are explicitly omitted with a path and hash.
Per-test constraints are not the failed branch expression. The standard query
logger has no state ID, so failed queries are labeled as run-level evidence,
not asserted to match a particular error state. Call-entry expressions are not
complete pointee snapshots. The prompt asks for simplification of the measured costly
relation, preserving effects; any path-specific optimization needs an entry
guard and a correct fallback that also avoids measured mandatory calls. Query timings
and removal of calls do not prove that a newly written algorithm is
equivalent or faster; original replay and measured KLEE results remain necessary.

```bash
python3 examples/online_summary/run_auto.py \
  --repo /path/to/pinned/repo --commit FULL_SHA \
  --compile-commands /path/to/build/compile_commands.json \
  --target-file src/target.c --target changed_function \
  --output /path/to/new-run --budget 180 \
  --offline-direct-link --offline-rounds 2
```

The report separates a function body that executed from one that actually
changed. Copying the original body has no summary benefit. Direct linking
removes the custom ABI admission limit, but does not prove that a changed
body preserves ownership, TLS, or other hidden effects. KQuery files are
solver/test evidence, not a saved interpreter state; original-code replay is
the coverage measurement.

### Resume from a function-entry checkpoint

For **one selected non-variadic dependency**, add `--offline-checkpoint-entry`.
This keeps one KLEE process alive across repair rounds. KLEE saves an in-memory
copy of each reached `ExecutionState` immediately before that dependency call.
After a round, the Python runner compiles the revised body, and KLEE starts it
from those saved entries. States that have not called the dependency remain
active; states that ran the old body are discarded at the round boundary.
This reuses the symbolic prefix, its memory and constraints. The snapshots do
not survive a KLEE process exit, and the loader rejects replacements whose
LLVM signature or required globals cannot be safely mapped. The final round
still needs original-code native replay and effect checks. Effects performed
by concrete external code outside KLEE's `ExecutionState` are not rolled back.

Build KLEE 3.2 with these patches, in this order:

```bash
git -C /path/to/klee-v3.2 apply /path/to/klee-v3.2-online-c-complete.patch
git -C /path/to/klee-v3.2 apply /path/to/klee-v3.2-entry-checkpoint.patch
git -C /path/to/klee-v3.2 apply /path/to/klee-v3.2-relational-summary.patch
cmake -S /path/to/klee-v3.2 -B /path/to/klee-build \
  -DLLVM_CONFIG_BINARY=/usr/bin/llvm-config-13 -DENABLE_SOLVER_Z3=ON
cmake --build /path/to/klee-build --target klee -j 4
```

The relational patch maps structurally identical identified types when loading
a same-signature replacement, registers newly introduced KLEE intrinsics, and
continues with the original function if replacement loading fails. Generated
`klee_assume` constraints must bind fresh summary outputs to source-backed
input and memory predicates. The native effect probe cannot validate fresh
symbolic witnesses; original-code replay of generated tests is bounded
evidence, not a proof of relation equivalence or input completeness.

Run the pinned experiment with the checkpointed binary and one candidate:

```bash
python3 examples/online_summary/run_auto.py \
  --repo /path/to/pinned/repo --commit FULL_SHA \
  --compile-commands /path/to/build/compile_commands.json \
  --target-file src/target.c --target changed_function \
  --focus-candidate src/target.c::dependency \
  --output /path/to/new-run --budget 180 --klee /path/to/klee-build/bin/klee \
  --offline-direct-link --offline-rounds 2 --offline-checkpoint-entry
```

The report records `checkpoint_count`, retained prefix states, each resumed
round, and the saved `checkpoint-live` run directory. `run.stats` remains
cumulative within the one process; feedback computes per-round deltas from
successive snapshots. A checkpoint resumes the interpreter but does not prove
a speedup or summary equivalence.

Run inside Linux/WSL with Clang 13, the patched KLEE binary, a configured LLM,
and a compile database generated from the **same checked-out commit**:

```bash
python3 examples/online_summary/run_auto.py \
  --repo /path/to/pinned/repo --commit FULL_SHA \
  --compile-commands /path/to/build/compile_commands.json \
  --sources src/target.c src/dependency.c \
  --target-file src/target.c --target changed_function \
  --output evidence/new-online-run --budget 180
```

If exactly one changed function exists among the compile-database translation
units, `--target-file` and `--target` may be omitted. Otherwise the command
rejects ambiguity and lists the candidates. If `--sources` is omitted, the
tool uses built object-file symbols to locate definitions, then compiles with
the recorded flags and follows LLVM references reachable from the target to
infer an internal source closure. Unused functions in the same translation
unit do not pull in their dependencies; reachable global initializers and
function-pointer targets remain included. This requires an exported target
symbol and **all** compile-database object files to exist and not
predate their sources; missing, stale or ambiguous objects fail closed. External libraries are not inferred:
linker flags may be passed with repeated `--ldflag` options.

The tool extracts per-translation-unit include paths, macros, forced includes,
and language-standard flags from compile commands and remaps repository paths
to each isolated checkout. Existing CMake-generated header directories remain
at the pinned build tree instead; missing generated paths fail closed.
Unsupported compiler options are rejected rather than silently discarded.
It asks the model for a harness grounded in real source, callers and tests;
the prompt prioritizes the changed target, implementations of direct predicate
dependencies, directly relevant tests, and startup order before unrelated
headers and translation units. The context budget counts the compressed text
actually sent to the model. The LLM prompt includes reachable function bodies, nearby
constructors, caller bodies and fixture companion sizes instead of entire
unrelated translation units or repeated compiler flags. The full source closure still participates in compilation;
context-budget omissions are recorded rather than silently treated as known
object invariants. External library flags still need `--ldflag` (for example,
`--ldflag=-lz` when the pinned build links zlib). A target requiring a real
file-backed object or constructor fixture may remain unsupported when no
source-backed setup is available; a compilable invented object is not sufficient.
The automatic source closure also retains constructors in the direct dependency
source family and their transitive definitions when that speculative expansion
does not more than double the target's source closure. Harnesses that allocate a
flexible-array object directly are rejected before KLEE; the constructor must
initialize it. The generated harness is compiled as GNU C11 even when a project source uses
C90, without changing the project's per-file compilation standard.
When libgit2 allocator and error modules are both linked, the inferred closure
also includes their runtime initialization dependencies. A build with pthread
TLS may still produce KLEE external-call pointer errors; for single-threaded
targets, libgit2's supported `-DUSE_THREADS=OFF` CMake build provides source
implementations of TLS. The generator reads the compiled build's
`git2_features.h` to tell the model which TLS implementation is active.
Baseline and policy must use the same build configuration.
`harness_auto.py` validates one measured target call, any source-backed concrete
seed call, symbolic input flow,
observations, KLEE probe and native replay. Only a validated harness reaches
the online runner. Generation time is charged as shared setup to both groups.
The generator may define a source-signature-matched `static oda_harness_...`
callback helper with no KLEE calls or extra target call. This lets callback
targets exercise a real non-NULL callback when the repository tests establish
its signature and payload. When a supplied test explicitly calls the target
twice to establish state, an optional concrete `seed_code` may make the first
call before symbolic input. Online summaries stay disabled until the measured
call, and native profile counters reset immediately before it. The final
changed-line result therefore excludes the seed call. The seeded setup and
measured call still share the same KLEE budget in both groups. A seed requires
an exact target-call quote from a supplied test and the usual KLEE/native
replay validation.
Related test lookup normalizes separators in source and test file stems, so
`commit_graph.c` can find `commitgraph.c` even without a direct target call.
For chunked input formats, the model must derive mandatory section lengths,
source-defined IDs, ordered offsets and exact buffer size from the parser's
downstream checks. Its input mapping should include a valid route to any
changed switch arm instead of only constructing a plausible header.
The short probe does not require complete changed-line coverage; the full run
measures that on original-code replay. Use
`--harness-required-line N` (repeatable) when a specific executable changed
target line must be reached during harness validation. If source evidence
establishes that return value zero means success, add
`--harness-require-zero-return` to require at least one valid original-code
replay with a zero return. The latter requires the captured target return to
be the first observation. These optional checks reject a shallow or failing
harness before online KLEE starts; a covered line in a short-circuit expression
alone does not prove its callees executed. Reusing a harness also checks these
requested validation conditions. In batch JSON, use `harness_required_lines`
and `harness_require_zero_return` for each case.
For several independent targets, use
`run_auto_batch.py --cases cases.json --output-root fresh-output --klee /path/to/klee`.
`cases.json` is a JSON array of objects with `name`, `repo`, `commit`,
`compile_commands`, `target_file`, and `target`; optional fields include
`sources`, `ldflag`, `budget`, and `max_requests`. Each case uses a fresh output
 directory. A rejected harness is recorded in `summary.json` and the next case
 still runs. Rejected cases have no coverage result; their generated inputs are
 never counted as successful experiments. The batch command returns success only
 when every case completes; partial success remains visible in `summary.json`.
An optional `validated_harness` directory reuses an earlier harness only after
its model receipt, code hash, context and original validation record are checked
against the same commit, target, source closure and build flags. The new budget
must be at least the original budget. Its
original generation cost and current verification time are charged to both
groups; the report marks the reuse explicitly.
The automatic entrypoint records concrete external-call warnings in the KLEE
probe rather than rejecting warning-only runs; KLEE error files, missing tests,
invalid or nondeterministic original-code replays still reject the harness.
The report records `automatic_harness.probe_changed_lines_hit` and
`probe_changed_lines_total`; a valid harness may still cover zero changed lines
in its short probe, so validity is not a changed-region coverage claim. It also
does not prove a structured input passes every parser stage; inspect the
uncovered lines and target return/early guards when reachability matters.
`workflow_diagnostics` gives a compact stage and next action. Its counts separate
repository dependencies scanned, eligible sites, reached sites, summary requests,
model attempts, model-accepted stubs, KLEE-loaded stubs, actual uses, valid native
replays, and changed lines hit. The batch console prints the main counts for
each case; `summary.json` preserves the reason when a harness or experiment
fails. A loaded or used stub is not a coverage gain: only original-code replay
can establish policy-only changed lines.
If KLEE writes an error file, diagnostics report `klee_error` and list those
files before suggesting a coverage interpretation; inspect the reported line
and input constraints first.

`run_auto.py` now defaults to `--abi-mode generic`. It derives a signature from
Clang types instead of requiring a predefined parameter tuple: integer and
`void` returns, integer arguments and single-level pointers to primitive integer,
void, or repository-defined aggregate types can appear in different orders and counts. Typedefs are resolved
using the source translation unit, not Python's host widths. The original
arguments and pointers are forwarded to a dynamically loaded, ABI-compatible
stub; aliases still reference the original KLEE object. Unchanged helpers in
the target translation unit are eligible, but changed functions and ancestors
of changed code remain protected. The online compiled-stub path permits
unchanged repository functions even if they include a changed header. Such
summaries remain provisional and are judged by original-code native replay.
This is a capability rule, not a cost model.

Use `--abi-config examples/online_summary/generic_abi_config.json` to configure
`max_parameters` (default 16, maximum 32), `max_pointer_bytes` (default 512,
maximum 4096), and `max_total_bytes` (default 2048, maximum 16384). These are
parameter/context budgets, not input-domain assumptions. Every nonnull direct
pointee must resolve uniquely and fit the byte budgets; otherwise a recorded
`generic_binding_failed` event retains original execution without a model call.
NULL pointers are preserved. Aliased ranges have the same object ID and their
own offsets; repeated captures count against the total budget. No pointee is
copied back from the model: stub loads/stores operate on the existing state.
Object bounds are not proofs of initialization or permitted accesses; ordinary
KLEE memory checks remain active during execution. Symbolic pointer resolution
that cannot be proved unique is not supported in v1.

The existing five-parameter parser adapter remains available for its nested
end-pointer ABI. `--abi-mode legacy` retains the old tuple-only selection for
comparisons; `--abi-config` is not accepted in legacy mode. `run_dynamic.py`
also accepts these options, but preserves its legacy default. Generic mode
checks the KLEE capability before invoking the model: rebuild with the updated
`klee-v3.2-online-c-complete.patch`. Its `--oda-online-generic-abi` switch enables
typed context/apply hooks, and the runner passes it automatically. Merely
updating Python while keeping the old binary fails explicitly.

For an offline, bounded iteration use the same compiled-C command with
`--offline-rounds 2` (allowed range 1..3). Direct `run_dynamic.py` use requires
`--typed-stub --compiled-c --state-aware-klee`; it works with generic or legacy
ABI selection. The automatic harness entry sets these modes internally and
also accepts `--offline-rounds 2`,
and batch cases may set `"offline_rounds": 2`.
Before the first policy KLEE run, `typed_request.py` uses source, call-chain,
predicate and harness context to generate and compile a seed stub for each
selected site. It explicitly tells the model that no live KLEE state exists yet.
If a seed cannot compile within the requested rounds, the policy run stops
instead of using the original dependency. The first policy run loads the seed
stubs and records each observed call's KQuery, arguments and bounded memory in
`offline/context-N.txt`. On a KLEE or loader failure, the next round receives
the failure reason and the last observed call state for that site in
`offline/iteration-N/call-state-S.txt`. Prompts, candidates, events and bitcode
are archived under `offline/iteration-N/`. `report.json.offline` records each
round; charged policy time includes all KLEE runs, model/compilation and native
replay. The policy KLEE time budget is divided across requested rounds. A new
round restarts from the harness. Query logs and call-state snapshots do not
persist KLEE's solver cache across processes or prove equivalence. Original-code
replay remains the coverage gate. ABI, alias and ownership limits remain in force.

Legacy adapters support the parser ABI, `int`/`void` signed/unsigned 32-bit
scalar-output functions, and bounded mutable byte buffers/integer arrays.
Linked bitcode is pruned to functions reachable from
`main` before KLEE loads large translation units, and native links discard
unused sections. A generated memory stub executes in the same KLEE state;
its writes affect subsequent symbolic branches. The original dependency stays
available when generation or loading fails. Compiled candidates are preflighted
for external calls, global state, and unsupported LLVM intrinsics; local stack
variables and tested overflow intrinsics are permitted when their compiled code
does not contain loader-incompatible bulk-memory intrinsics. A rejected bulk
initializer is returned to the model with repair feedback before KLEE loading.
For compiled C, `adopted_sites` requires KLEE's actual loader message;
`loader_rejected_sites` records candidates accepted by compilation but not loaded.
When several sites are eligible, the typed online runner limits one site to
half of the total request budget (rounded up). This leaves requests for a
different site reached later. `runtime_selection.per_site_request_cap` and
`site_budget_skip` trace entries show the limit; a single eligible site keeps
the full budget. The policy still falls back to the original dependency when
a request or stub fails.
For generic byte pointers, preflight rejects literal array indexes beyond the
current object's remaining bytes, including simple local aliases. This is a
limited guard, not a proof of bounds for symbolic indexes or pointer arithmetic;
runtime KLEE errors and original-code replay remain essential.
For legacy memory adapters only a complete, concretely resolved symbolic object
of at most 64 bytes is exported. The length argument counts elements; generated memory
accesses are not independently proved in bounds or equivalent to the original.
For legacy memory summaries, the patched KLEE proves under the current path constraints
that the live element count fits the object's remaining bytes. Both concrete
and symbolic counts can pass; a failed/timed-out proof falls back to the original
function before any model request. This check found and rejected a
byte-count-versus-element-count harness error in testing. Use the current
`klee-v3.2-online-c-complete.patch`; older patched binaries lack this proof and
will fail closed for memory summaries.
Aggregate pointers are checked against the compiled C layout, including nested
structure fields; the stub executes reads and writes against the original KLEE
object. The prompt receives the project header and local type declarations.
An aggregate-pointer candidate is rejected when it directly allocates/frees or
passes writable or nonliteral state to a callee whose subtree allocates/frees.
A callee reached only with literal error-reporting arguments may remain eligible;
its unbound effects are still recorded as speculative. Generic v1 cannot create
ownership-compatible storage for a buffer-growth summary: claiming successful
growth without allocating can make later cleanup free static data. Candidate
request preflight also supplies source-local record definitions needed to compile
the selected function, alongside its included headers.
The online request includes a compact Clang-AST effect inventory: formal-memory
write expressions and their source lines, nonlocal/external references, and
possible allocator calls. This is syntactic evidence, not a complete alias or
ownership proof. The original function, internal callees, caller bindings,
changed-region goals, harness, and live pointer bindings follow in the same
request. Active enum constants come from the preprocessed Clang AST rather than
raw `#ifdef` text in headers, so the model is told which variants exist in the
compiled revision. C `bool` is normalized to `_Bool`; this does not bypass the
allocator ownership guard on functions such as `git_str_try_grow`.
At a reached call, the KLEE context also scans LLVM-visible pointer fields
inside a direct aggregate (including embedded structures and small arrays).
For each uniquely resolved pointer it records the pointee object ID, offset,
bounds, read-only flag and bounded byte expressions; this exposes direct-to-nested
aliases. Unresolved pointers, oversized pointees and scan limits are marked as
incomplete rather than filled with guessed contents. This is one pointer hop,
not a recursive model of all reachable objects. `nested_pointer_capture_complete`
only describes this bounded scan, not initialized bytes, zlib state or stub
equivalence.
Aggregate values, floating-point/vector types, pointer returns, arbitrary
nested pointers, non-default calling conventions, general dynamic allocations,
recursive object graphs, general global-state binding and external-library link
discovery are **not** implemented by the generic v1 interface. On SysV x86_64,
`va_list` and variadic entries can forward the real cursor when KLEE resolves
its writable 24-byte tag and both nested argument-area pointers. The stub may
use `va_arg` and `va_copy`; format-dependent types and unrelated effects remain
subject to the normal source and state checks. A source-matched `git_str_init`
adapter binds its two sentinel objects and permits calls only through wrappers
that execute the program's real `git__realloc` / `git__free` allocator path.
This adapter is an exploration candidate, not a general heap-ownership proof.
Unsupported
signatures are recorded with specific reasons, not treated as equivalent
replacements. Other generic model output cannot depend on C functions or globals;
supported compiler-generated intrinsics and local stack variables are allowed.
Native replay remains the coverage authority.
Candidate selection uses the existing changed-target relevance heuristic and
supported ABI; it is not an exact predicate slice. Nonlocal references, global
writes and external calls in the internal-callee subtree no longer reject a
typed candidate outright. They are recorded as `speculative_unbound_state` in
`selection-audit.json`, the site inventory and online events. The prompt
explicitly states that these values and effects are not bound. The generated
request includes referenced nonlocal symbol names, types and available source
declarations, but an initializer is not treated as the current runtime value.
One source-matched exception binds libgit2's no-thread `git_tlsdata_set`
fallback: the static value array and count are passed as extra live pointer
arguments to both KLEE context export and the generated stub. The request
requires writable object bindings at offset zero; unsupported states run the
original function. This is not pthread/FLS TLS support. A guarded leaf such as
`git_str_clear` can also be summarized only while its pointer is nonnull;
the global fallback branch remains original. Speculative ancestors with no
direct formal-memory writes are skipped when they would hide a bound-state
site. `--focus-candidate file::function` evaluates one eligible site without
the outer candidates.
The online request also carries AST-derived `target_goals`: changed lines
guarded by an `if` condition influenced by the candidate, the required branch
outcome, and simple literal comparisons of its return or parameter-visible
outputs. These are syntactic coverage goals, not current KLEE path constraints,
complete path conditions, or permission to force a stub result. Unsupported
conditions remain as source text; an empty goal list is not evidence that no
predicate exists.
The extractor also records target-to-dependency call chains, actual/formal
argument bindings and intermediate implementations in `caller_context`. Chains
are capped at 16 paths and 12 functions per path; `truncated` flags incomplete
enumeration. A wrapper comparison is tagged `caller_return`, not rewritten as
a comparison of the dependency's own return value. Wrapper-side output checks
and return remapping may cause failure even when the dependency succeeds.
For sequential `if` branches that necessarily return, later changed statements
receive the complementary guard (`avoid_early_return`). Their `path_conditions`
combine recorded guards with `all_of`, including guards unrelated to the
candidate. These refer to values at each recorded source location, not one
shared variable snapshot. Targets with jumps disable sequential early-return
inference; partial returns, loops and switch exits are not solved. Intermediate
implementations supply context, not an exact interprocedural inverse relation.

The offline direct-C request now receives `predicate_outcome_cases` for each
changed `if`: true and false outcomes have separate short-circuit alternatives,
each with candidate output requirements, other caller conditions, and unresolved
bindings. `path_predicate_cases` records the conditions needed to reach changed
statements, including supported `switch` cases. These are caller-side necessary
conditions; the LLM must derive an executable candidate-input guard and matching
return/writes from the call-site bindings and source. An unresolved case is never
treated as a proved input/output relation or as permission to assume a branch.

`backward_predicate_context` combines each supported target output requirement
with its required branch outcome, caller argument mappings, intermediate `if`
predicates, candidate `if`/ternary/`switch` predicates and formal inputs. The online
prompt asks the LLM to reason from the target output condition back through
those source relationships to candidate inputs, then account for live KLEE
constraints without forcing an output value. This is source-guided inversion,
not an SMT proof. An empty goal list is marked
`no_supported_changed_region_output_goal`; it cannot be interpreted as a
solved input condition. Branches not extracted from the supported AST forms
remain in the supplied source and must not be assumed absent.

Indirect calls are recorded as `<indirect>` rather than rejecting the entire
target before KLEE runs; an unresolved call on an executed path can still
produce a KLEE error and censor that group's coverage comparison.
The generated
stub cannot model unrelated global effects; such candidates are exploration
hints, not equivalent replacements. The original dependency remains available
to KLEE. Unsupported ABIs and unsafe output-pointer usage are still rejected.
Coverage comes only from generated inputs replayed on original code; candidate
compilation and replay do not prove stub equivalence or a coverage gain.
`report.json` separates stub-use counts from `coverage_comparison`, which lists
policy-only and baseline-only changed lines observed by original-code replay,
the covered-line count difference, and charged runtime difference. When either
group has no valid replay, coverage differences are `null`, not zero. Censored
runs retain observed coverage but cannot establish a complete comparison.
Aggregate coverage does not attribute a line to a particular stub; compilation
and shared harness preparation are not included in charged runtime here.

## Real libgit2 check

On libgit2 commit `8fe2c189e5549ef2c9d92b2eb8382802bc8c0bc0`, the automatic
runner identified `git_config_parse_bool` and generated its harness without
target, source-list or stub overrides. With a 150-second budget and the patched
KLEE binary, the first reached online site was `git_config_parse_int32` with
`int *` and `const char *` parameters. A C stub was generated and loaded in
the running policy KLEE process. Original-code native replay accepted 20/20
baseline and 23/23 policy tests. Both groups covered 1/1 changed lines,
10/10 target lines and 5/6 target branch directions. This confirms live
summary integration for the mixed-pointer signature, but shows no measured
coverage improvement on this commit. Both groups exhausted their time budget,
so the observed runtime difference is not a speedup result. The run report is
`/home/codexklee/libgit2-generic-abi-20261101-01/report.json` in the WSL
environment; it includes the candidate inventory, online event and replays.

On real libgit2 commit `5254f5dc4947e2590968294c07ee12653e541e0d`, the
automatic runner selected `git_zstream_get_output` and requested a stub for its
reached `git_zstream_get_output_chunk(void *, size_t *, git_zstream *)` dependency.
The policy KLEE process loaded and used generated C stubs twice. Under a
180-second budget, original-code replay accepted 13/13 baseline and 14/14
policy tests; both covered 4/4 changed lines, 21 target lines and 13 target
branch directions. Thus this run validates live aggregate-pointer integration,
not a coverage gain. The report is
`/home/codexklee/libgit2-zstream-struct-online-20261102-05/report.json`.
The direct `git_zstream` object is bound, but zlib's external internal state
and arbitrary object graphs are not; stub behavior is an exploration hint,
and only replay on the original code counts toward coverage.

With one-hop pointer-field capture, another automatic run on the same pinned
commit recorded a resolved `git_zstream.in` pointee and explicitly marked
unresolved zlib fields. The compiler-derived signature filter also rejected
`git_error_vset` because `va_list` cannot be treated as an ordinary structure
pointer. Its policy KLEE process used a generated zstream stub once; original
replay accepted 2/2 tests in each group, with 0/4 changed lines in both groups.
This run demonstrates the new context binding and fail-closed ABI selection,
not an improvement in changed-line coverage. LLM-generated harnesses differed
between runs, so coverage from this run must not be compared against the
earlier run as an A/B result. See
`/home/codexklee/libgit2-zstream-nested-online-20261102-07/report.json`.

The automatic harness prompt now highlights executable changed lines separately
from comments and asks for source-backed construction of structured inputs,
without overwriting private state to force a branch. On the same pinned commit,
run `libgit2-zstream-focused-online-20261102-09` used a harness with initialized
zstream APIs, not a direct `zerr` override. Original replay accepted 4/4 tests
in both groups; both covered 4/4 changed lines, while policy KLEE used online
stubs twice. This is a valid within-run coverage tie, not proof that the prompt
caused the difference from earlier runs. The report is
`/home/codexklee/libgit2-zstream-focused-online-20261102-09/report.json`.

Offline direct-C single-witness generation now runs the independent original
baseline first. Native original-code coverage identifies a uniquely located
uncovered target branch as a goal. The model may propose one complete mutation
of an existing harness KTest object and one expected dependency output. An
original-code replay must then show the candidate's complete call entry/exit
and that output; reaching the target branch is NOT a prerequisite. A failed
or incomplete replay stops stub generation for that candidate. For a confirmed
witness, the tool wraps the model's guarded fast body and appends the unchanged
original body as fallback. Main policy KLEE still runs offline, followed by
original/summary KTest path comparison and original-code coverage replay. The
report distinguishes function entry from actual fast-path execution. This is
single-call evidence, not a proof for every state admitted by a model guard.
