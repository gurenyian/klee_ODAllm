"""A deliberately wrong pointer relation must fail the real-parser comparison."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import fullflow
import pilot
import workflow

out = ROOT/'evidence/workflow-review-20261015/wrong-endptr-check'
if out.exists():
    raise FileExistsError('Preserve previous negative-check evidence: '+str(out))
out.mkdir()
context = {'function': 'git__strntol64', 'domain': workflow.DOMAIN}
candidate = {
    'schema_version': 1, 'function': 'git__strntol64', 'preconditions': workflow.DOMAIN,
    'return_value': 0,
    'writes': [
        {'parameter': 'result', 'condition': 'always',
         'value': {'op': 'decimal_prefix', 'input': 'nptr', 'count': 10}},
        {'parameter': 'endptr', 'condition': 'nonnull',
         'value': {'op': 'pointer_offset', 'input': 'nptr', 'bytes': 9}}],
    'unmodeled_effects': ['diagnostic_thread_local_state'], 'unknowns': [],
    'evidence': 'intentional mutation fixture: wrong offset, not an LLM response'}
code = workflow.lower(candidate, context)
original = (workflow.HISTORY/'fix-git__strntol64.c').read_text().replace(
    'git__strntol64(', 'real_strntol64(', 1)
proof = pilot.function_text((workflow.HISTORY/'fix-equivalence.c').read_text(), 'main')
diagnostic = (workflow.HISTORY/'diagnostic_summary.c').read_text()
(out/'fix-equivalence.c').write_text('\n'.join([
    '#include "util.h"\n#include <klee/klee.h>', diagnostic, original, code, proof]))
fullflow.OUT = out
fullflow.compile_harness('fix', 'equivalence')
errors = list((out/'fix-equivalence-klee').glob('*.assert.err'))
if not errors or not any('ea == eb' in p.read_text() for p in errors):
    raise AssertionError('The checker did not reject the intentionally wrong endptr relation')
workflow.write(out, 'negative-check.json', {
    'fixture': 'intentional_endptr_offset_9_instead_of_10',
    'structural_lowering': 'accepted', 'semantic_check': 'rejected_as_expected',
    'error_files': [p.name for p in errors], 'not_an_llm_candidate': True})
print('Expected semantic mismatch detected: ea == eb')
