"""Real KLEE/native integration tests. Fixture responses are NOT LLM evidence."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oda_commit import ROOT, Runner, digest, load, save
from examples.simple_commit.create_demo import create


@unittest.skipUnless(Path('/snap/bin/klee').exists() and shutil.which('clang-13'), 'WSL KLEE/LLVM required')
class GenericPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Snap KLEE has a private /tmp; the checkout's evidence directory is
        # visible to both compiler and executor.
        (ROOT / 'evidence').mkdir(exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(prefix='oda-generic-test-', dir=ROOT / 'evidence')
        root = Path(cls.temp.name)
        manifest = create(root / 'project', 60)
        config = load(manifest)
        harness = root / 'harness.c'
        harness.write_text((ROOT / 'examples/simple_commit/harness.c').read_text().replace('input < 4096', 'input < 16'))
        config.update(harness=str(harness), max_candidates=0, input_contract='unsigned input in [0,15]; observe process return')
        save(manifest, config)
        cls.runner = Runner(root / 'run')
        cls.runner.prepare(manifest, {})
        cls.runner.summarize()
        cls.success = cls.runner.finish()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def fixture(self, body):
        runner = self.runner
        directory = runner.out / 'llm' / 'test-fixture'
        scope = dict(commit=runner.state['commit'], harness_sha256=runner.state['harness_sha256'],
                     input_contract=runner.config['input_contract'], cflags=runner.config['cflags'])
        candidate = dict(function='classify', applicability=scope, body=body,
                         preserved_behaviors=[], unmodeled_effects=[], unknowns=[])
        raw, prompt = json.dumps(candidate), 'TEST FIXTURE, not a real LLM request'
        save(directory / 'candidate.json', candidate)
        save(directory / 'context.json', dict(input_scope=scope))
        (directory / 'response.txt').write_text(raw)
        (directory / 'prompt.txt').write_text(prompt)
        save(directory / 'receipt.json', dict(fresh_request=False, test_fixture=True, failure=None,
             prompt_sha256=digest(prompt), response_sha256=digest(raw)))
        return dict(key='dependency.c::classify', model_directory='llm/test-fixture')

    def test_complete_real_replay_without_model_candidates(self):
        self.assertTrue(self.success)
        result = load(self.runner.out / 'summary.json')
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['adopted_summaries'], [])
        for row in result['groups'].values():
            self.assertTrue(row['coverage']['all_dependencies_real'])
            self.assertGreater(row['coverage']['changed_lines_total'], 0)
            self.assertLess(row['total_charged_seconds'], 60)

    def test_wrong_summary_is_rejected_by_real_observations(self):
        decision = self.fixture('{ return 12; }')
        with self.assertRaisesRegex(ValueError, 'differs from real'):
            self.runner.validate_candidate(decision, {}, 'wrong')

    def test_escaped_body_is_rejected(self):
        decision = self.fixture('{return 0;} int injected(void){return 1;} int trailing(void){return 0;}')
        with self.assertRaisesRegex(ValueError, 'inventory'):
            self.runner.validate_candidate(decision, {}, 'escaped')

    def test_tampered_candidate_is_rejected(self):
        decision = self.fixture('{ return 0; }')
        path = self.runner.out / decision['model_directory'] / 'candidate.json'
        candidate = load(path)
        candidate['body'] = '{ return 12; }'
        save(path, candidate)
        with self.assertRaisesRegex(ValueError, 'provenance'):
            self.runner.validate_candidate(decision, {}, 'tampered')

    def test_changed_harness_is_rejected(self):
        path = self.runner.out / 'harness.c'
        original = path.read_bytes()
        try:
            path.write_bytes(original + b'\n/* changed */\n')
            with self.assertRaisesRegex(ValueError, 'Harness changed'):
                self.runner.verify_inputs()
        finally:
            path.write_bytes(original)


if __name__ == '__main__':
    unittest.main()
