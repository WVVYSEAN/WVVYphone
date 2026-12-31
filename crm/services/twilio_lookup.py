"""Twilio Basic Lookup only. Does not establish ownership or reachability."""
import os
import time
from urllib.parse import quote

import requests
from django.utils import timezone


class LookupConfigurationError(Exception):
    pass


def credentials():
    sid = os.environ.get('TWILIO_API_KEY_SID', '')
    secret = os.environ.get('TWILIO_API_KEY_SECRET', '')
    if not sid or not secret:
        raise LookupConfigurationError('Configure TWILIO_API_KEY_SID and TWILIO_API_KEY_SECRET.')
    return sid, secret


def lookup(phone, country=''):
    result = {'input': phone, 'country_hint': country, 'provider': 'twilio_basic',
              'checked_at': timezone.now().isoformat()}
    # Never let Twilio silently interpret an ambiguous national number as US.
    number = phone.strip()
    if not number.startswith('+') and not country:
        return dict(result, status='needs_country')
    auth = credentials()
    params = {'CountryCode': country} if country else {}
    for attempt in range(3):
        try:
            response = requests.get(
                'https://lookups.twilio.com/v2/PhoneNumbers/' + quote(number, safe=''),
                auth=auth, params=params, timeout=(5, 20))
        except requests.RequestException:
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            return dict(result, status='error', error='network')
        if response.status_code in (401, 403):
            raise LookupConfigurationError('Twilio rejected the credentials or Lookup access.')
        if response.status_code == 429 or response.status_code >= 500:
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
        if response.status_code != 200:
            return dict(result, status='error', error='http_' + str(response.status_code))
        try:
            data = response.json()
        except ValueError:
            return dict(result, status='error', error='malformed_response')
        if not isinstance(data, dict) or type(data.get('valid')) is not bool:
            return dict(result, status='error', error='malformed_response')
        return dict(result, status='valid' if data['valid'] else 'invalid',
                    e164=data.get('phone_number') or '', country=data.get('country_code') or '',
                    validation_errors=data.get('validation_errors') or [])
    return dict(result, status='error', error='retry_exhausted')
