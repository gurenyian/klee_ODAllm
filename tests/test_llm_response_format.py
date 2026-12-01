from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from llm_integration.llm_client import OpenAICompatLLM, LLMConfig


class ResponseFormatTests(unittest.TestCase):
    def test_responses_json_uses_text_format(self):
        model=object.__new__(OpenAICompatLLM)
        model._cfg=LLMConfig(api_key='test',model='test')
        model._client=SimpleNamespace(responses=SimpleNamespace(create=Mock(return_value={'output_text':'unused',
            'output':[{'content':[{'text':'{"ok":true}'}]}]})))
        self.assertEqual(model._request_responses('JSON','system',True),'{"ok":true}')
        kwargs=model._client.responses.create.call_args.kwargs
        self.assertEqual(kwargs['text'],{'format':{'type':'json_object'}})
        self.assertNotIn('response_format',kwargs)
