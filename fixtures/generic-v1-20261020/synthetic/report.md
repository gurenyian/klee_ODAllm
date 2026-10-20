# Generic commit experiment

Status: **passed**

Commit: `67f3c54b70084dc32ed3cbdc33e61074a28f5431`; target: `target.c::process`

| Group | Status | Real changed lines | Target branch sides | Charged seconds |
| --- | --- | --- | --- | --- |
| baseline | passed | 2/2 | 4/4 | 28.494 |
| policy | passed | 2/2 | 4/4 | 14.828 |

Adopted summaries: dependency.c::classify

Each group charges its final KLEE + real replay. Policy additionally charges AST/diff analysis, real and prefix probes, model requests, validation and policy builds/audit. Common Git checkout and initial real builds, coverage export and report are excluded.

## Limits

- offline, bounded harness only; sampled behavior checking is not equivalence proof
- prefix-stop profiling measures whole-driver effects, not exclusive per-function time
- local variable taint and syntactic writes; complex alias/control dependence is incomplete

Real replay coverage is within the supplied harness; it does not prove application-entry reachability.
Coverage gains are not guaranteed; rejected summaries retain real implementations.
