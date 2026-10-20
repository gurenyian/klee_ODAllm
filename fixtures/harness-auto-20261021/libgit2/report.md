# Generic commit experiment

Status: **passed**

Commit: `7bf87ab6987cf6b9e166e23d2d9dbdcd2511fb32`; target: `src/buf_text.c::git_buf_text_unescape`

| Group | Status | Real changed lines | Target branch sides | Charged seconds |
| --- | --- | --- | --- | --- |
| baseline | passed | 3/3 | 0/0 | 40.183 |
| policy | passed | 3/3 | 0/0 | 46.734 |

Adopted summaries: none

Each group charges its final KLEE + real replay. Policy additionally charges AST/diff analysis, real and prefix probes, model requests, validation and policy builds/audit. Common Git checkout and initial real builds, coverage export and report are excluded. Automatic harness context/model/validation cost is shared and charged in full to BOTH groups.

## Limits

- offline, bounded harness only; sampled behavior checking is not equivalence proof
- prefix-stop profiling measures whole-driver effects, not exclusive per-function time
- local variable taint and syntactic writes; complex alias/control dependence is incomplete

Real replay coverage is within the supplied harness; it does not prove application-entry reachability.
Coverage gains are not guaranteed; rejected summaries retain real implementations.
