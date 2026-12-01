"""Explicit stdio worker for a configured Python host (e.g. Windows loopback API)."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from examples.online_summary.structured_relations import _request_worker
from llm_integration.llm_client import LLMConfig


class Output:
    def send(self, value):
        sys.stdout.write(json.dumps(value))
        sys.stdout.flush()

    def close(self):
        pass


if __name__ == '__main__':
    # Credentials travel over stdin, never command-line arguments or files.
    payload = json.load(sys.stdin)
    _request_worker(Output(), LLMConfig(**payload['config']), payload['prompt'], payload.get('token_budget'))
