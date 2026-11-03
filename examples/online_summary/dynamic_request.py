"""Obtain and check a reached dependency's bounded candidate during KLEE."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from examples.online_summary.request import SENTINEL, validate_outputs
from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env


def request_site(site, response=None):
    inventory_path = Path(os.environ['ODA_ONLINE_INVENTORY'])
    reference_path = Path(os.environ['ODA_ONLINE_REFERENCE'])
    event_dir = Path(os.environ['ODA_ONLINE_EVENT_DIR'])
    candidates = json.loads(inventory_path.read_text(encoding='utf-8'))
    candidate = candidates[site]
    if candidate['id'] != site:
        raise ValueError('Candidate index mismatch')
    started = time.time()
    record = dict(site=site, key=candidate['key'], trigger_time=started,
                  source_sha256=hashlib.sha256(candidate['source'].encode()).hexdigest(),
                  reference_sha256=hashlib.sha256(reference_path.read_bytes()).hexdigest(),
                  fresh_model_request=response is None, validated=False, parent_pid=os.getppid())
    context_path = os.environ.get('ODA_ONLINE_CONTEXT')
    context = Path(context_path).read_text(encoding='utf-8') if context_path and Path(context_path).exists() else ''
    if context_path:
        record['klee_context'] = context
        record['target_predicate'] = candidate['target_predicate']
    try:
        record['parent_argv'] = [os.fsdecode(argument) for argument in
                                 Path(f'/proc/{record["parent_pid"]}/cmdline').read_bytes().split(b'\0') if argument]
    except OSError:
        record['parent_argv'] = []
    mask = SENTINEL
    try:
        if context_path and 'constraints (KQuery):' not in context:
            raise ValueError('Missing live KLEE state constraints')
        values = [int(value) for value in subprocess.check_output(
            [str(reference_path), str(site)], text=True, timeout=5).splitlines()]
        if len(values) != 16:
            raise ValueError('Reference did not return sixteen values')
        if response is None:
            config = load_llm_config_from_env()
            config.retries = 0
            config.max_tokens = 500
            config.timeout_s = min(config.timeout_s, 40)
            prompt = ('Evaluate ONLY this dependency function, not its caller or target:\n'
                      + candidate['source']
                      + '\nIts contract is int(unsigned int), with no memory side effects. '
                      'Return JSON with exactly one outputs array of sixteen integers: '
                      'the dependency return for unsigned arguments 0 through 15 in order. '
                      'Do not output the target function result (such as 100). '
                      'The table is shared across states, so evaluate all sixteen inputs even '
                      'when some are infeasible on this path.\n'
                      + 'The following context explains why the call was reached; it does not '
                      'alter the dependency semantics. In KQuery, the final false is the query '
                      'expression, not a function output.\n'
                      + 'New-commit target predicate:\n' + candidate.get('target_predicate', '')
                      + '\nTarget implementation:\n' + candidate.get('target_source', '')
                      + '\nCurrent KLEE state:\n' + context)
            record['model'] = config.model
            record['prompt'] = prompt
            record['prompt_sha256'] = hashlib.sha256(prompt.encode()).hexdigest()
            response = OpenAICompatLLM(config).generate(
                prompt, system='You model a bounded pure C function.')
        record['response_sha256'] = hashlib.sha256(response.encode()).hexdigest()
        record['response'] = response
        mask = validate_outputs(response, values)
        if mask == SENTINEL:
            raise ValueError('Summary collides with the fallback sentinel')
        record['validated'] = True
    except Exception as exc:
        record['failure'] = type(exc).__name__
        record['failure_detail'] = str(exc)
    record['seconds'] = time.time() - started
    event_dir.mkdir(parents=True, exist_ok=True)
    (event_dir / f'site-{site}.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return mask


if __name__ == '__main__':
    print(request_site(int(sys.argv[1])))
