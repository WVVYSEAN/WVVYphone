from unittest.mock import patch
from types import SimpleNamespace
from django.test import SimpleTestCase
from openai import AuthenticationError, RateLimitError
import httpx
from crm.services.openai_json import generate_json, AIServiceError

class OpenAIJSONTests(SimpleTestCase):
 @patch.dict('os.environ', {'OPENAI_API_KEY':'test-key'})
 @patch('crm.services.openai_json.OpenAI')
 def test_structured_responses_request_and_no_storage(self, client):
  client.return_value.responses.create.return_value=SimpleNamespace(status='completed',output_text='{"ok":true}')
  self.assertEqual(generate_json('Return JSON',{'request':'Texas'},{'type':'object'}), {'ok':True})
  kwargs=client.return_value.responses.create.call_args.kwargs
  self.assertFalse(kwargs['store'])
  self.assertEqual(kwargs['model'],'gpt-6.3-astra')
  self.assertEqual(kwargs['reasoning'],{'effort':'low'})
  self.assertEqual(kwargs['text']['format']['type'],'json_schema')
  client.return_value.responses.create.return_value.status='incomplete'
  with self.assertRaises(AIServiceError):generate_json('Return JSON',{}, {})

 @patch.dict('os.environ', {'OPENAI_API_KEY':'test-key'})
 @patch('crm.services.openai_json.OpenAI')
 def test_authentication_and_credit_errors_are_distinct(self, client):
  response=httpx.Response(401,request=httpx.Request('POST','https://api.openai.com/v1/responses'))
  client.return_value.responses.create.side_effect=AuthenticationError('invalid',response=response,body={})
  with self.assertRaisesMessage(AIServiceError,'API key is invalid'):generate_json('JSON',{}, {})
  response=httpx.Response(429,request=response.request)
  client.return_value.responses.create.side_effect=RateLimitError('quota',response=response,body={'code':'insufficient_quota'})
  with self.assertRaisesMessage(AIServiceError,'credits or spending quota'):generate_json('JSON',{}, {})

 @patch.dict('os.environ', {'OPENAI_API_KEY':''})
 def test_missing_key_explains_required_variable(self):
  with self.assertRaisesMessage(AIServiceError,'OPENAI_API_KEY'):generate_json('JSON',{}, {})
