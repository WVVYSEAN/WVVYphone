"""Persist provider headers, separating search requests from enrichment records.

The row lock serializes requests sharing a key across app workers. A snapshot
is never reset to a full daily allowance: Prospeo uses a rolling window.
"""
import hashlib
from contextlib import contextmanager
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from crm.models import ProspeoAllowance


def key_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def snapshot(token, category='enrich'):
    row = ProspeoAllowance.objects.filter(key_digest=key_digest(token), category=category).first()
    if not row:
        return {'remaining': None, 'daily_limit': None, 'resets_at': None, 'observed_at': None}
    remaining = row.remaining
    if row.resets_at and row.resets_at <= timezone.now():
        remaining = None
    return {
        'remaining': remaining, 'daily_limit': row.daily_limit,
        'resets_at': row.resets_at.isoformat() if row.resets_at else None,
        'observed_at': row.observed_at.isoformat() if row.observed_at else None,
    }


@contextmanager
def request_slot(token, path, payload):
    from .prospeo import ProspeoError
    category = 'enrich' if 'enrich' in path else 'search' if path in ('search-person', 'search-company') else None
    if not category:
        yield None
        return
    units = len(payload.get('data', [])) if path.startswith('bulk-') else 1
    digest = key_digest(token)
    ProspeoAllowance.objects.get_or_create(key_digest=digest, category=category)
    error = None
    with transaction.atomic():
        row = ProspeoAllowance.objects.select_for_update().get(key_digest=digest, category=category)
        if row.resets_at and row.resets_at <= timezone.now():
            row.remaining = None
        if row.remaining is not None and units > row.remaining:
            raise ProspeoError(
                f'Prospeo has {row.remaining:,} {category} requests remaining in the daily allowance. '
                'Use Max or wait for allowance to become available.', 'DAILY_LIMIT')
        # Reserve before the network request. Even an ambiguous timeout keeps
        # its reservation; confirmed response headers reconcile the snapshot.
        if row.remaining is not None:
            row.remaining -= units
        row.save(update_fields=['remaining'])
        try:
            yield row
        except Exception as exc:
            error = exc
    if error:
        raise error


def observe(row, info):
    if row is None:
        return
    if 'x-daily-request-left' in info:
        row.remaining = max(0, info['x-daily-request-left'])
    if 'x-daily-rate-limit' in info:
        row.daily_limit = max(0, info['x-daily-rate-limit'])
    if 'x-daily-reset-seconds' in info:
        row.resets_at = timezone.now() + timedelta(seconds=max(1, info['x-daily-reset-seconds']))
    row.observed_at = timezone.now()
    row.save(update_fields=['remaining', 'daily_limit', 'resets_at', 'observed_at'])
