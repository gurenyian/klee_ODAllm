"""No-network end-to-end repair fixture using real LLVM, KLEE and native replay."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from examples.online_summary.run_dynamic import experiment

KLEE = os.environ.get('ODA_CHECKPOINT_KLEE_BIN')
RUNTIME = os.environ.get('ODA_KLEE_ROOT')


@unittest.skipUnless(KLEE and RUNTIME, 'installed checkpoint KLEE and runtime required')
class OfflineCheckpointPipelineTest(unittest.TestCase):
    def test_link_feedback_repair_resume_and_real_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'repo'
            source.mkdir()
            target = source / 'target.c'
            target.write_text('''extern int dependency(int *, int);
int process(int value) {
    int output = 7;
    if (dependency(&output, value) != 0) return -1;
    return output == 8;
}
''')
            (source / 'dependency.c').write_text('''int nested(int *out, int value) {
    *out += value;
    return 0;
}
int dependency(int *out, int value) { return nested(out, value); }
''')
            (source / 'harness.c').write_text('''#include "oda_harness.h"
int process(int);
int main(void) {
    int value;
    klee_make_symbolic(&value, sizeof(value), "value");
    klee_assume(value >= 1);
    klee_assume(value <= 3);
#ifndef ODA_NATIVE
    klee_print_expr("ODA_PREFIX", value);
#endif
    oda_harness_measure_begin();
    int result = process(value);
    oda_observe(&result, sizeof(result));
    return 0;
}
''')
            def git(*arguments):
                subprocess.run(['git', '-C', str(source), *arguments], check=True,
                               capture_output=True)
            git('init', '-q')
            git('config', 'user.name', 'ODA fixture')
            git('config', 'user.email', 'oda@example.invalid')
            git('add', '.')
            git('commit', '-qm', 'original')
            target.write_text(target.read_text().replace('output == 8', 'output == 9'))
            git('add', 'target.c')
            git('commit', '-qm', 'changed target')
            bodies = iter(['{ int *bad = 0; *bad = value; return 0; }',
                           '{ *out += value; return 0; }'])
            prompts = []

            class Model:
                def generate(self, prompt, **kwargs):
                    # The main KLEE process must already be waiting at the real entry.
                    control = root / 'result/klee/checkpoint-control/ready-1.txt'
                    assert control.is_file()
                    assert 'entry_paused=1' in control.read_text()
                    assert not (root / 'result/klee/checkpoint-control/resume-2.txt').exists() or prompts
                    prompts.append(prompt)
                    return json.dumps(dict(body=next(bodies)))

            module = 'examples.online_summary.direct_link.'
            with patch(module + 'load_llm_config_from_env', return_value=SimpleNamespace(
                    retries=0, timeout_s=10, max_tokens=6000)), \
                 patch(module + 'OpenAICompatLLM', return_value=Model()):
                report = experiment(root / 'result', 30, repo=str(source), commit='HEAD',
                    names=['target.c', 'dependency.c', 'harness.c'],
                    target_file='target.c', target='process', typed=True, compiled_c=True,
                    state_aware_klee=KLEE, outermost_only=True, offline_rounds=2,
                    direct_link_offline=True, checkpoint_entry=True,
                    live_entry_summary=True,
                    focus_candidate='dependency.c::dependency')
            result = root / 'result'
            rounds = report['offline_direct_link']['iterations']
            self.assertEqual(len(rounds), 2, json.dumps(report['offline_direct_link'], indent=2))
            self.assertTrue(rounds[0]['klee']['errors'])
            self.assertEqual(rounds[1]['klee']['errors'], [])
            self.assertEqual(rounds[1]['klee']['checkpoint_round'], 3)
            self.assertEqual(len(prompts), 2)
            self.assertIn('OBSERVED ORIGINAL FUNCTION-ENTRY STATES', prompts[0])
            self.assertIn('"formal": "out"', prompts[0])
            entry = report['offline_direct_link']['entry_contract_collection']
            self.assertEqual(entry['status'], 'captured')
            self.assertFalse(entry['all_calls_covered'])
            self.assertGreater(entry['seconds'], 0)
            self.assertIn('test000001.ptr.err', prompts[1])
            self.assertIn('constraints', prompts[1])
            self.assertIn('ODA_PREFIX', (result / 'klee/direct-policy-0.stderr').read_text())
            self.assertNotIn('ODA_PREFIX', (result / 'klee/direct-policy-1.stderr').read_text())
            self.assertNotIn('ODA_PREFIX', (result / 'klee/direct-policy-2.stderr').read_text())
            self.assertTrue(entry['prefix']['entry_paused'])
            self.assertEqual(entry['process_id'], rounds[0]['klee']['process_id'])
            self.assertEqual(entry['process_id'], rounds[1]['klee']['process_id'])
            for row in rounds:
                self.assertGreaterEqual(row['events'][0]['generation_started'], entry['prefix']['finished'])
                self.assertEqual(row['events'][0]['live_entry_process_id'], entry['process_id'])
            self.assertEqual(entry['prefix']['tests'], 0)
            self.assertTrue(entry['records'][0]['checkpoint_origin'])
            self.assertFalse((result / 'build/dynamic_hook.so').exists())
            for group in ('baseline', 'policy'):
                self.assertGreater(report['groups'][group]['real_replays'], 0)
                self.assertEqual(report['groups'][group]['invalid_replays'], 0)
                self.assertGreater(report['groups'][group]['coverage']['changed_lines_hit'], 0)
            self.assertEqual(report['offline_direct_link']['effective_summary_keys'],
                             ['dependency.c::dependency'])


if __name__ == '__main__':
    unittest.main()
