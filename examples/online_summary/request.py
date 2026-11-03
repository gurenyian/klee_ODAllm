"""Request a bounded dependency summary only when KLEE reaches the call site."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SENTINEL = (1 << 64) - 1


def validate_outputs(raw, reference):
    candidate = json.loads(raw)
    if set(candidate) != {'outputs'} or not isinstance(candidate['outputs'], list):
        raise ValueError('Expected exactly one outputs array')
    values = candidate['outputs']
    if len(values) != 16 or any(type(value) is not int or not 0 <= value <= 15 for value in values):
        raise ValueError('Expected sixteen 4-bit integer outputs')
    if values != reference:
        raise ValueError('Summary differs from real dependency in the bounded domain')
    return sum(value << (4 * index) for index, value in enumerate(values))


def request_once(model_response=None):
    reference_path = Path(os.environ['ODA_ONLINE_REFERENCE'])
    source_path = Path(os.environ['ODA_ONLINE_DEPENDENCY'])
    event_path = Path(os.environ['ODA_ONLINE_EVENT'])
    started = time.time()
    record = {'trigger_time': started, 'source_sha256': hashlib.sha256(source_path.read_bytes()).hexdigest(),
              'reference_sha256': hashlib.sha256(reference_path.read_bytes()).hexdigest(),
              'fresh_model_request': model_response is None, 'validated': False}
    record['parent_pid'] = os.getppid()
    try:
        record['parent_argv'] = [os.fsdecode(argument) for argument in
                                 Path(f'/proc/{record["parent_pid"]}/cmdline').read_bytes().split(b'\0') if argument]
    except OSError:
        record['parent_argv'] = []
    mask = SENTINEL
    try:
        reference = [int(value) for value in subprocess.check_output(
            [str(reference_path)], text=True, timeout=5).splitlines()]
        if len(reference) != 16:
            raise ValueError('Reference did not return sixteen values')
        if model_response is None:
            from llm_integration.llm_client import OpenAICompatLLM, load_llm_config_from_env
            config = load_llm_config_from_env()
            config.retries = 0
            config.max_tokens = 500
            config.timeout_s = min(config.timeout_s, 40)
            prompt = ('Summarize the C function classify for unsigned inputs 0 through 15 only. '
                      'Return JSON with exactly one key, outputs, containing the sixteen '
                      'integer return values in input order. Do not guess beyond the supplied source.\n'
                      + source_path.read_text(encoding='utf-8'))
            record['model'] = config.model
            record['prompt_sha256'] = hashlib.sha256(prompt.encode()).hexdigest()
            model_response = OpenAICompatLLM(config).generate(prompt, system='You model bounded C function behavior.')
        record['response_sha256'] = hashlib.sha256(model_response.encode()).hexdigest()
        record['response'] = model_response
        mask = validate_outputs(model_response, reference)
        record['validated'] = True
    except Exception as exc:
        record['failure'] = type(exc).__name__
    record['seconds'] = time.time() - started
    event_path.parent.mkdir(parents=True, exist_ok=True)
    event_path.write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return mask


if __name__ == '__main__':
    print(request_once())
