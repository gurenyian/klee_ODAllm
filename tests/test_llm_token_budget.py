import json
from pathlib import Path
import tempfile
import unittest

import httpx
from openai import OpenAI

from llm_integration.token_budget import TokenLedger, TokenBudgetExceeded, install_budget_hooks


class TokenBudgetTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/'ledger.json'
        self.config = dict(ledger=str(self.path), limit=2500, context_window=1000, model='test-model')

    def state(self):
        return json.loads(self.path.read_text())

    def test_usage_settles_reservation_without_double_counting_reasoning(self):
        ledger = TokenLedger(self.config)
        identifier = ledger.reserve('test-model', 'completions')
        ledger.settle(identifier, 200, dict(usage=dict(prompt_tokens=20, completion_tokens=80,
            total_tokens=100, completion_tokens_details=dict(reasoning_tokens=70))))
        self.assertEqual(self.state()['actual_reported_tokens'], 100)
        self.assertEqual(self.state()['unresolved_reserved_tokens'], 0)
        self.assertEqual(self.state()['available_tokens'], 2400)

    def test_interrupted_attempt_survives_worker_restart_and_blocks_overspend(self):
        TokenLedger(self.config).reserve('test-model', 'completions')
        TokenLedger(self.config).reserve('test-model', 'completions')
        with self.assertRaises(TokenBudgetExceeded):
            TokenLedger(self.config).reserve('test-model', 'completions')
        self.assertEqual(self.state()['unresolved_reserved_tokens'], 2000)
        self.assertEqual(len(self.state()['attempts']), 2)

    def test_unmetered_errors_are_not_claimed_as_zero_cost(self):
        ledger = TokenLedger(self.config)
        identifier = ledger.reserve('test-model', 'completions')
        ledger.settle(identifier, 503, {'error': {'message': 'unavailable'}})
        self.assertEqual(self.state()['actual_reported_tokens'], 0)
        self.assertEqual(self.state()['unresolved_reserved_tokens'], 1000)

    def test_model_and_budget_cannot_silently_change(self):
        ledger = TokenLedger(self.config)
        with self.assertRaises(ValueError):
            ledger.reserve('other-model', 'completions')
        ledger.reserve('test-model', 'completions')
        with self.assertRaises(ValueError):
            TokenLedger(dict(self.config, limit=3000)).reserve('test-model', 'completions')

    def test_service_bound_violation_stops_further_requests(self):
        ledger = TokenLedger(self.config)
        identifier = ledger.reserve('test-model', 'completions')
        ledger.settle(identifier, 200, {'usage': {'input_tokens': 500, 'output_tokens': 800}})
        with self.assertRaises(TokenBudgetExceeded):
            ledger.reserve('test-model', 'completions')
        self.assertEqual(self.state()['actual_reported_tokens'], 1300)

    def test_http_hooks_cover_sdk_retries_and_empty_responses(self):
        seen = []
        def respond(request):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(503, json={'error': {'message': 'retry'}})
            return httpx.Response(200, json=dict(id='test', object='chat.completion', created=1,
                model='test-model', choices=[dict(index=0, finish_reason='length',
                message=dict(role='assistant', content='', reasoning_content='PRIVATE'))],
                usage=dict(prompt_tokens=30, completion_tokens=100, total_tokens=130)))
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            install_budget_hooks(http, self.config)
            client = OpenAI(api_key='SECRET', base_url='https://unit.test/v1', http_client=http, max_retries=1)
            response = client.chat.completions.create(model='test-model',
                messages=[{'role': 'user', 'content': 'PRIVATE PROMPT'}], max_tokens=100)
            self.assertEqual(response.choices[0].message.content, '')
        state = self.state()
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(state['attempts']), 2)
        self.assertEqual(state['actual_reported_tokens'], 130)
        self.assertEqual(state['unresolved_reserved_tokens'], 1000)
        self.assertNotIn('SECRET', self.path.read_text())
        self.assertNotIn('PRIVATE', self.path.read_text())

    def test_budget_denial_never_reaches_transport_even_with_sdk_retries(self):
        seen = []
        ledger = TokenLedger(self.config)
        for _ in range(2):
            ledger.reserve('test-model', 'completions')
        with httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(r))) as http:
            install_budget_hooks(http, self.config)
            client = OpenAI(api_key='SECRET', base_url='https://unit.test/v1', http_client=http, max_retries=1)
            with self.assertRaises(Exception):
                client.chat.completions.create(model='test-model', messages=[{'role':'user','content':'test'}])
        self.assertEqual(seen, [])
        self.assertEqual(len(self.state()['attempts']), 2)


if __name__ == '__main__':
    unittest.main()
