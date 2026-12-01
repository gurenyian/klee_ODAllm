# Real libgit2 online typed-stub experiment

This is a pinned feasibility probe. For commit-driven AST selection without a
hardcoded dependency name, see `GENERIC_TYPED.md`. The generic adapter still
supports only one typed ABI, so it is not a universal libgit2 commit runner.

`libgit_online_probe.py` instruments the pinned libgit2 commit
`1e9bbdc068642beb7cecd780d4c58e9571a0d787` at the original
`git__strntol64` entry. The request occurs in the running KLEE policy process.
The model receives the parser, changed target, symbolic harness and current
KQuery state, and returns same-signature C. A restricted Clang-AST compiler
translates supported C into the already-linked symbolic VM. KLEE then reads
the symbolic string, computes 64-bit values, and conditionally writes
`*result` and `*endptr`. Unsupported candidates or VM execution fall back to
the original parser. This is not arbitrary C hot loading or a universal ABI.

With both `--bound-context --compiled-c`, the same live request instead
compiles ordinary, same-signature C to LLVM 13 bitcode. Patched KLEE loads the
candidate function **inside the running policy process**, checks the exact
call ABI and a conservative IR subset, and executes it with the current
symbolic arguments and memory. Missing/rejected bitcode falls back to the
original dependency. The complete KLEE 3.2 patch is
`klee-v3.2-online-c-complete.patch` (based on commit
`92ee8201a050184aacaaeef645ade491f5c93c41`). It includes the older
state-context functionality; that redundant partial patch has been removed.

Before provisional adoption, a candidate must pass C compilation, VM subset
compilation and a small native original-versus-candidate effect check. This
is **not an all-input equivalence proof**. The policy counts coverage only
after replaying KTests on the unmodified original libgit2 binary. Invalid or
timed-out replays do not count. The policy KLEE wall time includes model and
checking time; the report separately adds replay time. Both groups share the
same build preparation, which is excluded from the charged runtime.

Run on the existing WSL environment, using the separate pilot read-only:

```bash
cd /mnt/d/klee_ODAllm
/tmp/oda-online-venv/bin/python examples/online_summary/libgit_online_probe.py \
  --output /mnt/d/klee_ODAllm/evidence/libgit2-online-reach-new \
  --source /mnt/d/libgit2-klee-oda/evidence/multicommit-policy-20261019/int64/real.c \
  --source-tree /home/codexklee/libgit2-policy-20261019/int64/source \
  --build-tree /home/codexklee/libgit2-policy-20261019/int64/build \
  --native-replay /mnt/d/libgit2-klee-oda/evidence/multicommit-policy-20261019/int64/native-replay \
  --klee /tmp/oda-klee-build/bin/klee --budget 90
```

Add `--bound-context` to use the typed KLEE hook: it exports symbolic input
bytes before the host request, requests a separate stub for each of at most
two reached states, and preserves the original-parser fallback. This pinned
probe still uses a case-specific decimal/K/M/G prompt and 14 bounded effect
checks; it does not automatically construct prompts for arbitrary commits.

The fresh run at `evidence/libgit2-online-bound-20261028-03` recorded two
different states, 21 input-byte expressions per request, two different adopted
C stubs, and two `stub_used` events. All 18 KTests per group replayed on
unmodified libgit2. Both hit 6/6 changed lines; KLEE plus replay cost was
30.04s baseline versus 38.96s policy. This proves live binding and use on a
complex real parser, not a coverage or speedup gain. Earlier generic-prompt
runs `evidence/libgit2-online-bound-20261028-01` and `-02` failed restricted-C
compilation and fell back; generic reachable-input extraction remains open.

The compiled-C run at `evidence/libgit2-online-compiled-c-20261028-02`
recorded two live requests, two `online C stub loaded` messages, and two
`stub_used` events. Both groups produced 18 KTests; all 18 per group replayed
on the unmodified native libgit2 binary. Both hit 6/6 changed executable
lines. KLEE plus replay cost was 28.01s baseline versus 31.97s policy under
a 90s KLEE cap. This establishes feasible same-process C execution, not a
coverage improvement or equivalence proof. A preceding failed run (`-01`)
was retained; its O0 candidate/old statistics-array path timed out without
usable KTests. The fixed run uses O1 candidate bitcode and grows KLEE's
indexed statistics when it appends a function.

After adding exact LLVM parameter-type checks, the final rerun at
`evidence/libgit2-online-compiled-c-20261028-03` again loaded both variants,
replayed 18/18 KTests in each group, and covered 6/6 changed lines in each
group. Charged KLEE-plus-replay times were 27.55s baseline and 31.24s policy.

Inspect `selection-trace.jsonl` for `request`, `adopted`, and `stub_used`;
`event/request.json` (or `events/request-*.json` with `--bound-context`) for
attempted candidates and bounded checks;
`policy.stderr` for KLEE completion; and `replay/*/coverage-lines.txt` and
`report.json` for real new-version changed-line coverage. The input domain is
the pilot harness's decimal string with K/M/G suffix. Without
`--bound-context`, the historical hook still contains dummy arguments `0 0`,
not a typed memory snapshot. With the flag, the case-specific prompt also
receives the live byte expressions.
The VM and compiled-C modes currently share this parser ABI and a bounded
input snapshot, not all repository-internal dependency signatures. This commit already reaches all
six changed lines with ordinary KLEE, so it tests online adoption but not
changed-region coverage improvement.
