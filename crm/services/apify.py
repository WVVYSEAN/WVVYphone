"""
Service layer for Apify Advanced Search integration.

- trigger_apify_run(search, user, triggered_by, workspace) — POSTs to Apify actor
- is_lead_record / matches_industry — row filters used while importing

Importing itself lives in crm/tasks.py (run_apify_import), which the webhook
runs in a thread. There is deliberately only one importer: this module used to
carry a second, unreachable copy that quietly missed every fix made to the
real one.
"""
import base64
import json
import logging

import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

ACTOR_ID = 'T1XDXWc1L92AfIJtd'


def _normalize_filters(filters):
    """Bring a stored search in line with the actor's current input schema."""
    from .apify_legacy import migrate_filters

    return migrate_filters(filters)


# Filters kept on the search but applied by us, not by the actor. The actor
# still advertises an `industry` input, but as of 2026-08 it ignores the value
# and pushes a notice row into the dataset telling you to use SIC codes instead,
# so sending it just returns unrelated leads at full price.
_APP_SIDE_FIELDS = ('industry',)


def _actor_input(filters):
    """Drop filters the actor cannot honour before sending the run."""
    return {k: v for k, v in filters.items() if k not in _APP_SIDE_FIELDS}


def _industry_values(item):
    """Every industry label a scraped record carries, lowercased."""
    values = []
    for key in ('organizationIndustry', 'organizationIndustries'):
        raw = item.get(key)
        if isinstance(raw, list):
            values.extend(str(v) for v in raw)
        elif raw:
            values.extend(str(raw).split(','))
    return [v.strip().lower() for v in values if v and v.strip()]


def matches_industry(item, wanted):
    """
    Whether a scraped record belongs to one of the requested industries.

    The actor labels companies with its own taxonomy, which overlaps but doesn't
    match the picker's list exactly ("Real Estate" vs "Real Estate Agents and
    Brokers"), so a partial match either way counts as a hit.
    """
    if not wanted:
        return True
    found = _industry_values(item)
    return any(w in f or f in w for w in wanted for f in found)


def is_lead_record(item):
    """
    Whether a dataset row is a person rather than one of the actor's notices.

    The actor injects service messages into the dataset as pseudo-records
    carrying nothing but a fullName, e.g. "Industry filter is not currently
    working. Use SIC Codes as replacement". A real lead always has at least one
    identifying field.
    """
    return any((
        (item.get('email') or '').strip(),
        (item.get('organizationName') or item.get('companyName') or '').strip(),
        item.get('phone_numbers'),
        item.get('linkedinUrl'),
        item.get('title'),
        item.get('position'),
    ))


def wanted_industries(search):
    """The industry selection on a search, lowercased for matching."""
    filters = (getattr(search, 'filters', None) or {}) if search else {}
    return [str(v).strip().lower() for v in (filters.get('industry') or []) if str(v).strip()]


def _encode_webhooks(webhooks):
    return base64.b64encode(json.dumps(webhooks).encode()).decode()


def trigger_apify_run(search, user, triggered_by, workspace, campaign=None, contact_list=None):
    if contact_list is None:
        contact_list = search.contact_list
    import uuid
    from crm.models import ApifyRun

    token          = getattr(settings, 'APIFY_API_TOKEN', '')
    webhook_secret = getattr(settings, 'APIFY_WEBHOOK_SECRET', '')
    site_url       = getattr(settings, 'SITE_URL', '').rstrip('/')

    webhook_url = f"{site_url}/apify/webhook/"
    if webhook_secret:
        webhook_url += f"?secret={webhook_secret}"

    ad_hoc_webhooks = [
        {
            "eventTypes": [
                "ACTOR.RUN.SUCCEEDED",
                "ACTOR.RUN.FAILED",
                "ACTOR.RUN.ABORTED",
            ],
            "requestUrl": webhook_url,
        }
    ]

    try:
        resp = requests.post(
            f'https://api.apify.com/v2/acts/{ACTOR_ID}/runs',
            json=_actor_input(_normalize_filters(search.filters)),
            headers={
                'Authorization': f'Bearer {token}',
                'Content-Type': 'application/json',
            },
            params={'webhooks': _encode_webhooks(ad_hoc_webhooks)},
            timeout=30,
        )
        if not resp.ok:
            raise Exception(f"Apify {resp.status_code}: {resp.text[:500]}")
        data = resp.json().get('data', {})
        run_obj = ApifyRun.objects.create(
            search=search,
            user=user,
            workspace=workspace,
            apify_run_id=data['id'],
            status='RUNNING',
            triggered_by=triggered_by,
            campaign=campaign,
            contact_list=contact_list,
        )
    except Exception as exc:
        run_obj = ApifyRun.objects.create(
            search=search,
            user=user,
            workspace=workspace,
            apify_run_id=f'failed-{uuid.uuid4().hex[:12]}',
            status='FAILED',
            triggered_by=triggered_by,
            error_message=str(exc),
            completed_at=timezone.now(),
            campaign=campaign,
            contact_list=contact_list,
        )
        raise

    return run_obj
