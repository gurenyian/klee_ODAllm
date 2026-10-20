"""Reject summaries that would silently narrow the experiment or erase outputs."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

import workflow


class SummaryContractTests(unittest.TestCase):
    def setUp(self):
        self.context = {'function': 'git__strntol64', 'domain': copy.deepcopy(workflow.DOMAIN)}
        self.candidate = {
            'schema_version': 1, 'function': 'git__strntol64',
            'preconditions': copy.deepcopy(workflow.DOMAIN), 'return_value': 0,
            'writes': [
                {'parameter': 'result', 'condition': 'always',
                 'value': {'op': 'decimal_prefix', 'input': 'nptr', 'count': 10}},
                {'parameter': 'endptr', 'condition': 'nonnull',
                 'value': {'op': 'pointer_offset', 'input': 'nptr', 'bytes': 10}}],
            'unmodeled_effects': ['diagnostic_thread_local_state'],
            'unknowns': [], 'evidence': 'test fixture, not a validated model'}

    def test_missing_pointer_write_is_rejected(self):
        self.candidate['writes'].pop()
        with self.assertRaises(ValueError):
            workflow.lower(self.candidate, self.context)

    def test_narrower_precondition_cannot_remove_inputs(self):
        self.candidate['preconditions']['suffix_bytes'] = [71]
        with self.assertRaises(ValueError):
            workflow.lower(self.candidate, self.context)

    def test_unresolved_behavior_cannot_be_silently_assumed(self):
        self.candidate['unknowns'] = ['callee changes unknown global state']
        with self.assertRaises(ValueError):
            workflow.lower(self.candidate, self.context)

    def test_c_code_and_unconstrained_outputs_are_not_accepted(self):
        self.candidate['writes'][0]['value'] = {'op': 'raw_c', 'code': 'return expected;'}
        with self.assertRaises(ValueError):
            workflow.lower(self.candidate, self.context)

    def test_reads_past_the_input_domain_are_rejected(self):
        self.candidate['writes'][0]['value']['count'] = 12
        with self.assertRaises(ValueError):
            workflow.lower(self.candidate, self.context)

    def test_wrong_semantics_are_not_declared_valid_by_the_lowerer(self):
        # Structurally legal but semantically wrong: the KLEE check must catch it.
        self.candidate['writes'][1]['value']['bytes'] = 9
        code = workflow.lower(self.candidate, self.context)
        self.assertIn('nptr + 9', code)
        self.assertNotIn('klee_assume', code)

    def test_changed_driver_invalidates_the_context_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            context = copy.deepcopy(self.context)
            for filename, field in [('main.c', 'driver_sha256'),
                                    ('boundary_main.c', 'boundary_driver_sha256'),
                                    ('diagnostic_summary.c', 'diagnostic_stub_sha256')]:
                (out/filename).write_bytes(b'frozen')
                context[field] = workflow.digest(b'frozen')
            context['lowerer_sha256'] = workflow.digest(Path(workflow.__file__).read_bytes())
            workflow.write(out, 'summary-context.json', context)
            workflow.write(out, 'context-binding.json', {'context_sha256': workflow.digest(context)})
            workflow.check_binding(out)
            (out/'main.c').write_bytes(b'changed input domain')
            with self.assertRaises(ValueError):
                workflow.check_binding(out)


if __name__ == '__main__':
    unittest.main()
