"""
The hopper — where imported leads wait until a human starts their sequence.

Every Apify import lands at stage='hopper' with sequence_started=False, and
nothing in here will email a contact in that state. Pressing "Start Sequence"
on the Hopper page calls `start()` to flag the waiting leads and then `drain()`
for the first batch; the daily cron calls `drain()` on its own to keep sending
at the workspace's cap. A workspace that never presses the button never sends.

`drain()` promotes each contact it handles to cold_lead whether or not the send
worked, so a permanently broken contact can't block the queue behind it. The
exception is a run where sending is broken outright — an unverified domain, a
rejected API key — which would otherwise march through the queue at the daily
cap and quietly spend the whole hopper on failures. If the first few attempts
all fail and nothing has sent, the run stops and leaves those leads where they
are.
"""
import logging

from django.utils import timezone

logger = logging.getLogger(__name__)

# Consecutive failures with no successful send that mean "sending is broken",
# not "these particular contacts are broken".
_SYSTEMIC_FAILURE_LIMIT = 3

# Failures that are true of one contact and say nothing about the run. Opt-outs,
# bounces and complaints all belong here: a batch that happens to open with three
# suppressed leads would otherwise look like broken sending and abort the run.
_PER_CONTACT_REASONS = {
    'no_email_on_contact', 'unsubscribed', 'email_bounced', 'spam_complaint',
}


def counts(workspace):
    """How many leads are waiting in the hopper vs. already started."""
    from crm.models import Contact

    in_hopper = Contact.objects.filter(workspace=workspace, stage='hopper')
    started   = in_hopper.filter(sequence_started=True).count()
    total     = in_hopper.count()
    return {'total': total, 'started': started, 'waiting': total - started}


def start(workspace):
    """Flag every un-started lead in the hopper. Returns how many were flagged."""
    from crm.models import Contact

    return (
        Contact.objects
        .filter(workspace=workspace, stage='hopper', sequence_started=False)
        .update(sequence_started=True, sequence_started_at=timezone.now())
    )


def drain(workspace, limit=None):
    """
    Send first-touch outreach to started hopper leads and promote them.

    `limit` defaults to the workspace's daily cap, which comes from the warming
    plan when one is running and from HeatSettings otherwise. A cap of 0 means
    paused — the setting doubles as the off switch for automated sending.
    """
    from crm.services.locks import OUTREACH, exclusive

    result = {'promoted': 0, 'sent': 0, 'failed': 0, 'reason': None}

    with exclusive(OUTREACH) as acquired:
        if not acquired:
            # Another sender is working through the same queue. Sending anyway
            # would email the head of it twice.
            result['reason'] = 'already_running'
            return result
        return _drain(workspace, limit, result)


def _drain(workspace, limit, result):
    """The body of `drain`, run with the outreach lock held."""
    from crm import warming
    from crm.models import Campaign, Contact, ContactLogEntry, HeatSettings
    from crm.views import _maybe_send_outreach, _send_variant_outreach

    cfg = HeatSettings.get_for_workspace(workspace)
    cap = warming.daily_cap(workspace) if limit is None else limit
    if cap <= 0:
        result['reason'] = 'daily_cap_is_zero'
        return result
    if not cfg.resend_api_key:
        result['reason'] = 'no_resend_api_key'
        return result

    # FIFO within a priority — oldest leads leave the hopper first, except for
    # anything deliberately pushed up the line. The cap still applies above it,
    # so jumping the queue changes who goes today, never how many.
    contacts = list(
        Contact.objects
        .filter(workspace=workspace, stage='hopper', sequence_started=True)
        .order_by('-queue_priority', 'created_at')
    )
    if not contacts:
        result['reason'] = 'nothing_started'
        return result

    # The workspace owner is the sender, matching the Apify import convention.
    sender = workspace.owner
    default_campaign = (
        Campaign.objects
        .filter(workspace=workspace, status='active', is_default=True)
        .first()
    )

    def promote(contact, failure=None):
        contact.stage = 'cold_lead'
        contact.save(update_fields=['stage'])
        result['promoted'] += 1

        if failure is None:
            result['sent'] += 1
            return

        # A successful send already wrote an EmailThread; failures need a log
        # entry of their own so the contact's timeline explains the promotion.
        result['failed'] += 1
        try:
            ContactLogEntry.objects.create(
                workspace   = workspace,
                contact     = contact,
                created_by  = sender if getattr(sender, 'pk', None) else None,
                entry_type  = 'email',
                occurred_at = timezone.now(),
                summary     = (
                    f'Hopper — outreach not sent ({failure}). '
                    f'Contact promoted to Cold Lead.'
                )[:1000],
            )
        except Exception:
            logger.exception('Hopper: failed to write ContactLogEntry for contact %s', contact.pk)

    # Failures held back while we don't yet know whether sending works at all.
    held = []

    for contact in contacts:
        if result['promoted'] + len(held) >= cap:
            break
        campaign = contact.assigned_campaign
        if campaign is None and not contact.skip_default_campaign:
            campaign = default_campaign

        ok      = False
        reason  = None
        exc_msg = None
        try:
            if not contact.email:
                reason = 'no_email_on_contact'
            elif campaign:
                ok, reason = _send_variant_outreach(contact, workspace, sender, cfg, campaign)
            else:
                ok, reason = _maybe_send_outreach(contact, workspace, sender, cfg)
        except Exception as exc:
            logger.exception('Hopper send failed for contact %s: %s', contact.pk, exc)
            exc_msg = str(exc)[:500]

        if reason in ('campaign_daily_limit', 'campaign_not_active'):
            continue

        if ok:
            promote(contact)
            for held_contact, held_failure in held:
                promote(held_contact, held_failure)
            held = []
            continue

        failure = exc_msg or reason or 'unknown'

        # Once something has sent, or the failure is about this contact alone,
        # promote it as usual — the queue must not stall behind one bad lead.
        if result['sent'] or reason in _PER_CONTACT_REASONS:
            promote(contact, failure)
            continue

        held.append((contact, failure))
        if len(held) >= _SYSTEMIC_FAILURE_LIMIT:
            logger.error('Hopper: stopping drain for %s — %s consecutive failures (%s)',
                         workspace, len(held), failure)
            result['reason'] = 'sends_failing'
            result['error']  = failure
            return result

    # A whole batch that failed without a single send looks systemic too, even
    # if it was shorter than the limit.
    if held and not result['sent']:
        result['reason'] = 'sends_failing'
        result['error']  = held[-1][1]
        return result

    for held_contact, held_failure in held:
        promote(held_contact, held_failure)

    return result
