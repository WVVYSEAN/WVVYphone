"""Bounded OpenAI Responses calls for read-only CRM analysis."""
import json
import os

from openai import OpenAI, APIError, AuthenticationError, PermissionDeniedError, RateLimitError


class AIServiceError(Exception):
    pass


def generate_json(instructions, payload, schema, *, timeout=25, max_tokens=1200):
    key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not key:
        raise AIServiceError('OpenAI is not configured. An administrator needs to set OPENAI_API_KEY.')
    try:
        response = OpenAI(api_key=key, timeout=timeout, max_retries=0).responses.create(
            model=os.environ.get('OPENAI_CRM_MODEL', 'gpt-6.3-astra'),
            reasoning={'effort': os.environ.get('OPENAI_CRM_REASONING_EFFORT', 'low')}, instructions=instructions,
            input=json.dumps(payload), max_output_tokens=max_tokens, store=False,
            text={'format': {'type': 'json_schema', 'name': 'crm_result', 'strict': True, 'schema': schema}})
        if response.status != 'completed' or not response.output_text:
            raise AIServiceError('OpenAI could not complete this request. Please try again.')
        return json.loads(response.output_text)
    except AuthenticationError as error:
        raise AIServiceError('The OpenAI API key is invalid. An administrator needs to update OPENAI_API_KEY.') from error
    except PermissionDeniedError as error:
        raise AIServiceError('The OpenAI connection does not have permission to use this model.') from error
    except RateLimitError as error:
        body = error.body if isinstance(error.body, dict) else {}
        detail = body.get('error', body)
        if isinstance(detail, dict) and detail.get('code') == 'insufficient_quota':
            raise AIServiceError('OpenAI API credits or spending quota are exhausted. An administrator needs to check OpenAI billing.') from error
        raise AIServiceError('OpenAI is busy or rate limited. Please try again shortly.') from error
    except (APIError, ValueError, TypeError, AttributeError) as error:
        raise AIServiceError('OpenAI is temporarily unavailable. Please try again shortly.') from error
