"""
Resend transactional email send.

Replaces the prior Postmark integration. The send() signature is
intentionally identical to the old crm.services.postmark.send so the
many call sites in views.py / drip.py don't need per-site rewrites
beyond the import-path and token-field renames.

Resend API: https://resend.com/docs/api-reference/emails/send-email
- Auth header: Authorization: Bearer <api_key>
- Endpoint:    POST https://api.resend.com/emails
- Returns 200 with {"id": "<uuid>"} on success; non-2xx responses carry a
  JSON body {"statusCode", "name", "message"} explaining the failure
  (unverified domain, invalid key, etc.) which we surface in the exception.

Field translations (Postmark → Resend):
  from_addr        → from (string)
  to (list)        → to (list of strings)
  reply_to         → reply_to (string)
  headers (dict)   → headers (dict, passed through as-is)
  custom_variables → tags (list of {"name", "value"}); used by the
                     open-tracking webhook to map an event back to a contact
  attachments      → attachments (list of {"filename", "content"}) where
                     content is already a base64-encoded string at the call site
"""
import re
import requests as _requests
from django.conf import settings

_API_URL = 'https://api.resend.com/emails'

# Resend tag names/values must match this charset (letters, digits, _ and -).
_TAG_SAFE = re.compile(r'[^A-Za-z0-9_-]')


def _addr_to_str(addr):
    """Postmark accepted dict, str, or 'Name <email>' — Resend wants a string."""
    if isinstance(addr, dict):
        name  = (addr.get('name')  or '').strip()
        email = (addr.get('email') or '').strip()
        if name and email:
            return f'{name} <{email}>'
        return email
    return (addr or '').strip()


def _sanitize_tag(value):
    """Resend rejects tag values containing characters outside [A-Za-z0-9_-]."""
    return _TAG_SAFE.sub('_', str(value))[:256]


def send(token, *, from_addr, to, subject, html=None, text=None,
         reply_to=None, headers=None, custom_variables=None, attachments=None):
    """
    Send a transactional email via Resend.

    Args mirror the prior crm.services.postmark.send so call sites are unchanged
    apart from the import path. Raises requests.HTTPError on transport failure
    or RuntimeError when Resend replies with a non-2xx status.
    """
    if not settings.OUTBOUND_EMAIL_ENABLED:
        raise RuntimeError('Email sending is disabled in this environment.')
    body = {
        'from':    _addr_to_str(from_addr),
        'to':      [_addr_to_str(r) for r in to],
        'subject': subject,
    }

    if html:
        body['html'] = html
    if text:
        body['text'] = text
    if reply_to:
        body['reply_to'] = _addr_to_str(reply_to)
    if headers:
        # Resend accepts a flat {name: value} dict of custom headers.
        body['headers'] = {k: str(v) for k, v in headers.items()}
    if custom_variables:
        # Postmark used Metadata; Resend's equivalent is tags, which flow into
        # webhook event payloads so resend_webhook() can resolve the contact.
        body['tags'] = [
            {'name': _sanitize_tag(k), 'value': _sanitize_tag(v)}
            for k, v in custom_variables.items()
        ]
    if attachments:
        body['attachments'] = [
            {'filename': a['filename'], 'content': a['content']}
            for a in attachments
        ]

    resp = _requests.post(
        _API_URL,
        json=body,
        headers={
            'Authorization': f'Bearer {token}',
            'Accept':        'application/json',
            'Content-Type':  'application/json',
        },
        timeout=15,
    )

    # Resend returns 4xx/5xx with a JSON body that names the exact problem
    # (missing_api_key, validation_error, etc.). raise_for_status alone hides
    # that body, so surface name + message in the exception.
    if not resp.ok:
        try:
            err = resp.json()
            raise RuntimeError(
                f"Resend HTTP {resp.status_code} "
                f"({err.get('name', 'error')}): {err.get('message', resp.text[:200])}"
            )
        except ValueError:
            resp.raise_for_status()

    return resp.json()
