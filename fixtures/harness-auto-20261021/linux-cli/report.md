# Generic commit experiment

Status: **passed**

Commit: `268daf175e76e88b9dfa7fabf0fc114b501f1bbb`; target: `target.c::process`

| Group | Status | Real changed lines | Target branch sides | Charged seconds |
| --- | --- | --- | --- | --- |
| baseline | passed | 1/2 | 3/4 | 28.447 |
| policy | passed | 1/2 | 3/4 | 29.869 |

Adopted summaries: none

Each group charges its final KLEE + real replay. Policy additionally charges AST/diff analysis, real and prefix probes, model requests, validation and policy builds/audit. Common Git checkout and initial real builds, coverage export and report are excluded. Automatic harness context/model/validation cost is shared and charged in full to BOTH groups.

## Limits

- offline, bounded harness only; sampled behavior checking is not equivalence proof
- prefix-stop profiling measures whole-driver effects, not exclusive per-function time
- local variable taint and syntactic writes; complex alias/control dependence is incomplete
- automatic harness checks are bounded evidence, not proof of object invariants, complete observations or application-entry reachability

Real replay coverage is within the supplied harness; it does not prove application-entry reachability.
Coverage gains are not guaranteed; rejected summaries retain real implementations.
