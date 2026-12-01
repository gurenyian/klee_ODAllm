"""Exercise a complete 24-candidate, two-round budget allocation without model calls."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from examples.online_summary.direct_link import run_direct


class SeparateBudgetTests(unittest.TestCase):
    def test_slow_failed_requests_get_budget_and_fallback_stays_400(self):
        caps=[]
        executions=[]
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/'harness.c').write_text('int main(void);')
            candidates=[dict(id=i,key=f'unit.c::f{i}',name=f'f{i}',
                signature=f'int f{i}(int x)',original_body='{ return x; }') for i in range(24)]
            def generate(*args,**kwargs):
                caps.append(kwargs['verification']['budget'])
                return None,110,'Simulated 110-second model timeout'
            def execute(output,build,group,budget,*args,**kwargs):
                executions.append((group,budget))
                (output/'klee'/group).mkdir(parents=True)
                (output/'klee'/(group+'.stderr')).write_text('')
                return dict(seconds=budget,errors=[],exit_code=0,tests=0,budget_exhausted=True)
            module='examples.online_summary.direct_link.'
            with ExitStack() as stack:
                replacements=dict(generate=generate,execute_klee=execute,
                    collect_entry_contracts=lambda *a,**k:dict(seconds=25,status='captured'),
                    load_llm_config_from_env=lambda:SimpleNamespace(retries=0,timeout_s=120,max_tokens=2000))
                for name,value in replacements.items():
                    stack.enter_context(patch(module+name,side_effect=value))
                stack.enter_context(patch(module+'OpenAICompatLLM'))
                runner=stack.enter_context(patch(module+'Runner'))
                runner.return_value.tests.return_value=[]
                stack.enter_context(patch('examples.online_summary.run_dynamic.compare_coverage',return_value={}))
                report=run_direct(root,root,root,candidates,[],'harness.c','target',{'key':'target'},
                    [],'commit',12000,2,'klee','clang',root,[],{},{},[],
                    main_klee_budget=400,postcheck_budget=300)
        self.assertEqual(len(caps), 48)
        # Candidate allocations are dynamic; 110 seconds is the simulated
        # request cost, not the current per-candidate allocation cap.
        self.assertTrue(all(110 <= cap <= 3600 for cap in caps))
        self.assertEqual(executions,[('baseline',400),('direct-policy-3',400)])
        self.assertEqual(report['offline_direct_link']['model_seconds'],5280)
        self.assertEqual(report['budget_configuration']['main_klee_seconds'],400)


if __name__=='__main__':
    unittest.main()
