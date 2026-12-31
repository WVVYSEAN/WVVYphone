"""
ZeroBounce email validation.

Used to filter out invalid/risky email addresses before importing leads
so we don't damage sender reputation by emailing dead mailboxes,
spamtraps, or known abuse addresses.

Policy: only addresses with status='valid' pass through. Everything
else (invalid, catch-all, unknown, spamtrap, abuse, do_not_mail,
disposable) is rejected.

Failure mode: fail-CLOSED. If the API key is missing, the request
times out, or ZeroBounce returns an error, the email is rejected.
Keeping invalid email volume near zero is the priority — better to
lose a transient batch than to email a bad address.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

_API_URL         = 'https://api.zerobounce.net/v2/validate'
_CREDITS_URL     = 'https://api.zerobounce.net/v2/getcredits'
_TIMEOUT = 10  # seconds — ZeroBounce typically responds in <1s

_ACCEPTABLE_STATUSES = {'valid'}

# Below this, a run is likely to exhaust the account partway through.
LOW_CREDIT_THRESHOLD = 1000


def credit_balance():
    """
    Remaining ZeroBounce credits, or None if that can't be determined.

    An exhausted account does not error — it answers every validation with
    `unknown`, which fails closed and silently discards a whole import. This
    is what lets callers check before spending anything.
    """
    api_key = getattr(settings, 'ZERO_BOUNCE_API_KEY', '')
    if not api_key:
        return 0

    try:
        resp = requests.get(_CREDITS_URL, params={'api_key': api_key}, timeout=_TIMEOUT)
        resp.raise_for_status()
        credits = int(resp.json().get('Credits', -1))
    except Exception as exc:
        logger.warning('ZeroBounce credit lookup failed: %s', exc)
        return None

    # The API reports -1 for an invalid key.
    return max(credits, 0) if credits >= 0 else 0


def usable(minimum=1):
    """
    Whether validation can be relied on right now.

    Returns (ok: bool, reason: str). A lookup failure counts as usable so a
    blip at ZeroBounce doesn't block an import that would otherwise succeed —
    the per-email guard in the import still catches a real outage.
    """
    if not getattr(settings, 'ZERO_BOUNCE_API_KEY', ''):
        return False, 'ZeroBounce is not configured (no API key set).'

    credits = credit_balance()
    if credits is None:
        return True, 'unknown'
    if credits < minimum:
        return False, (
            f'ZeroBounce has {credits} credits left. Every email would come back '
            f'unverified and be discarded, so the import was stopped. Top up at '
            f'zerobounce.net and re-import — the scraped leads are still saved.'
        )
    return True, f'{credits} credits'


def is_email_deliverable(email):
    """
    Returns (is_deliverable: bool, status: str).
    `status` is the ZeroBounce status string (or 'no_key' / 'error' / 'empty').
    """
    if not email:
        return False, 'empty'

    api_key = getattr(settings, 'ZERO_BOUNCE_API_KEY', '')
    if not api_key:
        logger.warning('ZeroBounce: ZERO_BOUNCE_API_KEY not set — rejecting email')
        return False, 'no_key'  # fail-closed when not configured

    try:
        resp = requests.get(
            _API_URL,
            params={'api_key': api_key, 'email': email},
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        status = data.get('status', 'unknown')
        return status in _ACCEPTABLE_STATUSES, status
    except Exception as exc:
        logger.warning('ZeroBounce validation failed for %s: %s', email, exc)
        return False, 'error'  # fail-closed on transport errors
