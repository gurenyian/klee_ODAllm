"""Failure, unreachable-entry and process-cleanup checks with real KLEE."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from examples.online_summary.run_dynamic import experiment

KLEE=os.environ.get('ODA_CHECKPOINT_KLEE_BIN')
RUNTIME=os.environ.get('ODA_KLEE_ROOT')


def make_repo(root, unreachable=False):
    source=root/'repo';source.mkdir()
    (source/'dependency.c').write_text('''int dependency(int *out, int value) {
    int sum = 0;
    for (int i=0; i<value; ++i) sum += i;
    *out = sum;
    return 0;
}
''')
    target=source/'target.c'
    target.write_text('extern int dependency(int *, int);\nint process(int value) {\n'
        +('if (value != 99) return 0;\n' if unreachable else '')
        +'int out=7; if (dependency(&out,value)) return -1; return out == 6;\n}\n')
    (source/'harness.c').write_text('''#include "oda_harness.h"
int process(int);
int main(void) {
    int value;
    klee_make_symbolic(&value,sizeof(value),"value");
    klee_assume(value>=1); klee_assume(value<=8);
#ifndef ODA_NATIVE
    klee_print_expr("LIVE_PREFIX",value);
#endif
    oda_harness_measure_begin();
    int result=process(value); oda_observe(&result,sizeof(result)); return 0;
}
''')
    def git(*args):
        subprocess.run(['git','-C',str(source),*args],check=True,capture_output=True)
    git('init','-q');git('config','user.name','ODA fixture');git('config','user.email','oda@example.invalid')
    git('add','.');git('commit','-qm','original')
    target.write_text(target.read_text().replace('out == 6','out == 10'))
    git('add','.');git('commit','-qm','changed target')
    return source


def execute(root,source,rounds=1,budget=30,live_entry_summary=True):
    return experiment(root/'result',budget,repo=str(source),commit='HEAD',
        names=['target.c','dependency.c','harness.c'],target_file='target.c',target='process',
        typed=True,compiled_c=True,state_aware_klee=KLEE,outermost_only=True,
        offline_rounds=rounds,direct_link_offline=True,checkpoint_entry=True,
        live_entry_summary=live_entry_summary,
        focus_candidate='dependency.c::dependency')


@unittest.skipUnless(KLEE and RUNTIME,'actual patched KLEE required')
class LiveEntryPipelineTest(unittest.TestCase):
    def test_default_generates_offline_before_main_klee(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=make_repo(root);prompts=[]
            class Model:
                def generate(self,prompt,**kwargs):
                    assert not (root/'result/klee/checkpoint-control').exists()
                    assert (root/'result/entry-contracts/report.json').is_file()
                    prompts.append(prompt)
                    return json.dumps(dict(body='{ int sum=0; if(value>=1 && value<=8) sum=value*(value-1)/2; else for(int i=0;i<value;++i) sum+=i; *out=sum; return 0; }'))
            module='examples.online_summary.direct_link.'
            with patch(module+'load_llm_config_from_env',return_value=SimpleNamespace(retries=0,timeout_s=10,max_tokens=4000)), \
                 patch(module+'OpenAICompatLLM',return_value=Model()):
                report=experiment(root/'result',30,repo=str(source),commit='HEAD',
                    names=['target.c','dependency.c','harness.c'],target_file='target.c',target='process',
                    typed=True,compiled_c=True,state_aware_klee=KLEE,outermost_only=True,
                    offline_rounds=1,direct_link_offline=True,checkpoint_entry=True,
                    focus_candidate='dependency.c::dependency')
            self.assertEqual(len(prompts),1)
            self.assertIn('OBSERVED ORIGINAL FUNCTION-ENTRY STATES',prompts[0])
            mode=report['offline_direct_link']
            self.assertFalse(mode['live_entry_summary'])
            self.assertEqual(mode['entry_contract_collection']['scope'],'observed original-prefix states only')
            policy=report['groups']['policy']
            self.assertNotIn('--oda-checkpoint-pause-at-entry',policy['klee']['command'])
            self.assertEqual(policy['klee']['checkpoint_round'],1)
            self.assertGreater(policy['real_replays'],0)
            self.assertEqual(policy['invalid_replays'],0)
            self.assertFalse((root/'result/klee/direct-policy-0').exists())

    def test_rejected_generation_resumes_original_in_same_process(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=make_repo(root);prompts=[]
            class Model:
                def generate(self,prompt,**kwargs):
                    assert 'entry_paused=1' in (root/'result/klee/checkpoint-control/ready-1.txt').read_text()
                    prompts.append(prompt)
                    return json.dumps(dict(body=None,reason='fixture: no relation proposed'))
            module='examples.online_summary.direct_link.'
            with patch(module+'load_llm_config_from_env',return_value=SimpleNamespace(retries=0,timeout_s=10,max_tokens=4000)), \
                 patch(module+'OpenAICompatLLM',return_value=Model()):
                report=execute(root,source)
            policy=report['groups']['policy']
            self.assertEqual(len(prompts),1)
            self.assertTrue(policy['klee']['original_fallback'])
            self.assertEqual(policy['klee']['process_id'],report['offline_direct_link']['entry_contract_collection']['process_id'])
            self.assertEqual(report['offline_direct_link']['effective_summary_keys'],[])
            self.assertGreater(policy['real_replays'],0)
            self.assertEqual(policy['invalid_replays'],0)
            self.assertNotIn('LIVE_PREFIX',(root/'result/klee/direct-policy-2.stderr').read_text())

    def test_unreached_candidate_does_not_call_model(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=make_repo(root,unreachable=True)
            module='examples.online_summary.direct_link.'
            with patch(module+'load_llm_config_from_env',return_value=SimpleNamespace(retries=0,timeout_s=10,max_tokens=4000)), \
                 patch(module+'OpenAICompatLLM') as model:
                report=execute(root,source)
            model.return_value.generate.assert_not_called()
            self.assertEqual(report['offline_direct_link']['entry_contract_collection']['status'],'no_live_entry')
            self.assertEqual(report['offline_direct_link']['iterations'],[])
            self.assertGreater(report['groups']['policy']['real_replays'],0)

    def test_unexpected_validation_exception_closes_waiting_process(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=make_repo(root)
            module='examples.online_summary.direct_link.'
            with patch(module+'load_llm_config_from_env',return_value=SimpleNamespace(retries=0,timeout_s=10,max_tokens=4000)), \
                 patch(module+'OpenAICompatLLM') as model, \
                 patch(module+'validate_effects',side_effect=RuntimeError('fixture validator crashed')):
                model.return_value.generate.return_value=json.dumps(dict(body='{ *out=value*(value-1)/2; return 0; }'))
                with self.assertRaisesRegex(RuntimeError,'fixture validator crashed'):
                    execute(root,source)
            pid=json.loads((root/'result/entry-contracts/report.json').read_text())['process_id']
            with self.assertRaises(ProcessLookupError):os.kill(pid,0)


if __name__=='__main__':unittest.main()
