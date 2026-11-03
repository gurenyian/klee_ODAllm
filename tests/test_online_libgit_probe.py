"""Tests for the pinned libgit2 reach-trigger probe."""
import unittest

from examples.online_summary.libgit_online_probe import SIGNATURE, instrument


class LibgitProbeTests(unittest.TestCase):
    def test_instruments_original_parser_without_replacing_body(self):
        source = SIGNATURE + "\n{\n    return -1;\n}\n"
        result = instrument(source)
        self.assertIn("oda_online_stub_state(0u, 0u)", result)
        self.assertIn("oda_online_typed_stub_eval", result)
        self.assertIn("oda_online_stub_used(0u)", result)
        self.assertIn("    return -1;", result)
        self.assertEqual(result.count(SIGNATURE), 1)

    def test_rejects_missing_or_duplicate_definition(self):
        source = SIGNATURE + "\n{\n    return -1;\n}\n"
        with self.assertRaises(ValueError):
            instrument(source + source)
        with self.assertRaises(ValueError):
            instrument("int other(void) { return 0; }")

    def test_bound_context_uses_typed_input_and_selected_variant(self):
        source = SIGNATURE + "\n{\n    return -1;\n}\n"
        result = instrument(source, bound_context=True)
        self.assertIn("oda_online_typed_stub_state(0u, nptr, nptr_len, base)", result)
        self.assertIn("oda_online_typed_stub_eval(oda_slot - 1,", result)
        self.assertIn("    return -1;", result)

    def test_compiled_c_dispatches_same_signature_and_falls_back(self):
        source = SIGNATURE + "\n{\n    return -1;\n}\n"
        result = instrument(source, bound_context=True, compiled_c=True)
        self.assertIn("oda_online_compiled_stub(oda_slot - 1, result, nptr,", result)
        self.assertIn("if (oda_valid)", result)
        self.assertIn("    return -1;", result)


if __name__ == "__main__":
    unittest.main()
