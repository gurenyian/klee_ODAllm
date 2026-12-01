import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from llm_integration.llm_client import LLMConfig, OpenAICompatLLM


class BadRequest(Exception):
    status_code=400


class TokenParameterTests(unittest.TestCase):
    def test_confirmed_parameter_survives_worker_serialization_without_rejection(self):
        from dataclasses import asdict
        client,create=self.client(['{"ok":true}'])
        config=LLMConfig(api_key='test-only',model='test-model',max_tokens=128000,
                         temperature=1,chat_token_parameter='max_completion_tokens')
        client._cfg=LLMConfig(**asdict(config))
        client._request_chat('original prompt','system',True)
        self.assertEqual(create.call_count,1)
        self.assertEqual(create.call_args.kwargs['max_completion_tokens'],128000)
        self.assertNotIn('max_tokens',create.call_args.kwargs)
        self.assertEqual(client._chat_actual_parameters['token_parameter'],'max_completion_tokens')

    def test_invalid_token_parameter_is_rejected_locally(self):
        with self.assertRaises(ValueError):
            LLMConfig(api_key='test-only',model='test-model',chat_token_parameter='other')

    def client(self, responses):
        client=OpenAICompatLLM.__new__(OpenAICompatLLM)
        client._cfg=LLMConfig(api_key='test-only',model='test-model',max_tokens=1234)
        create=Mock(side_effect=responses)
        client._client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        return client,create

    def test_explicit_alias_preserves_prompt_limit_and_json(self):
        client,create=self.client([BadRequest("Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."),
                                   '{"ok":true}','{"ok":true}'])
        client._request_chat('original prompt','system',True)
        first,second=[call.kwargs for call in create.call_args_list]
        self.assertEqual(first['messages'],second['messages'])
        self.assertEqual(first['max_tokens'],second['max_completion_tokens'])
        self.assertNotIn('max_tokens',second)
        self.assertEqual(second['response_format'],{'type':'json_object'})
        client._request_chat('next prompt','system',True)
        self.assertIn('max_completion_tokens',create.call_args.kwargs)

    def test_other_rejections_do_not_retry(self):
        for error in [BadRequest('content flagged for cybersecurity risk'),
                      BadRequest('invalid max_tokens value'),RuntimeError('connection error')]:
            client,create=self.client([error])
            with self.assertRaises(type(error)):
                client._request_chat('prompt','system',True)
            self.assertEqual(create.call_count,1)

    def test_server_required_temperature_is_recorded(self):
        client,create=self.client([
            BadRequest("Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."),
            BadRequest("Unsupported value: 'temperature'. Only the default (1) value is supported."),
            '{"ok":true}'])
        client._request_chat('unchanged prompt','system',True)
        self.assertNotIn('temperature',create.call_args.kwargs)
        self.assertEqual(client._cfg.temperature,0.2)
        self.assertEqual(client._chat_actual_parameters['temperature'],1)
        self.assertEqual(create.call_args.kwargs['messages'][1]['content'],'unchanged prompt')

    def test_empty_content_reports_finish_and_token_counts_without_private_text(self):
        response=SimpleNamespace(choices=[SimpleNamespace(finish_reason='length',
            message=SimpleNamespace(content='',reasoning_content='private reasoning'))],
            usage=SimpleNamespace(prompt_tokens=900,completion_tokens=2000,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=2000)))
        client,create=self.client([response])
        with self.assertRaises(ValueError) as raised:
            client._request_chat('private prompt','system',True)
        message=str(raised.exception)
        self.assertIn('"finish_reason": "length"',message)
        self.assertIn('"completion_tokens": 2000',message)
        self.assertNotIn('private',message)
        self.assertEqual(create.call_count,1)


if __name__=='__main__':unittest.main()
