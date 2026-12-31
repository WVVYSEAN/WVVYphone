"""
Multi-step campaign sequences.

A campaign is a series of steps. Each step holds one email per A/B track, and a
contact walks the steps in order, staying on the track it was given at the start.

Public API
----------
variant_for(campaign, contact)      — the email that should go out next, or None
assign_track(campaign, contact)     — sticky track assignment, balanced across tracks
schedule_next(campaign, contact)    — set `sequence_next_at` from the next step's delay
record_step(campaign, contact, v)   — advance the contact after a successful send
due(workspace, limit)               — contacts whose next step is ready to send
run(workspace, limit)               — send every due step; returns a summary dict

Why the state lives on Contact
------------------------------
`sequence_step` could be derived by counting sends, but counting cannot tell "step 2
isn't due yet" apart from "step 2 failed and should be retried", and it silently
changes meaning the moment a send row is deleted. `sequence_track` has to be stored
because an A/B test where a contact receives track A and then track B measures
nothing.

Relationship to the rest of the app
-----------------------------------
Step 1 is sent by the hopper drain, which is what "Start Sequence" triggers; this
module only sends steps 2 and beyond. Both go through `_send_variant_outreach`, so
suppression, unsubscribe headers and tracking behave identically either way.

`drip_sequence_stopped` is the stop flag, reused rather than reinvented: replies,
opt-outs and complaints already set it, so a contact who answers stops receiving
the rest of the sequence without any of those paths needing to know this module
exists.
"""
import logging

from django.db.models import Count
from django.utils import timezone

logger = logging.getLogger(__name__)


def steps_for(campaign):
    """
    Ordered step numbers that have at least one active variant.

    @param campaign: crm.models.Campaign
    @returns: list[int]
    """
    return sorted(
        campaign.variants.filter(status='active')
        .values_list('step_number', flat=True)
        .distinct()
    )


def tracks_for(campaign, step):
    """
    The named tracks available at a step, ignoring untracked variants.

    @param campaign: crm.models.Campaign
    @param step: int
    @returns: list[str] Sorted; empty when the step is untracked.
    """
    return sorted(
        t for t in campaign.variants
        .filter(status='active', step_number=step)
        .values_list('track', flat=True)
        .distinct()
        if t
    )


def assign_track(campaign, contact):
    """
    Give the contact a track and keep it for the whole sequence.

    Balanced by how many contacts already hold each track rather than at random,
    because random assignment on a list this size can leave the arms meaningfully
    uneven and a skewed split weakens the comparison it exists to support.

    Returns the existing track unchanged if one is already set.

    @param campaign: crm.models.Campaign
    @param contact: crm.models.Contact
    @returns: str The assigned track, or '' when the campaign has none.
    """
    from .models import Contact

    if contact.sequence_track:
        return contact.sequence_track

    first_step = steps_for(campaign)
    if not first_step:
        return ''
    tracks = tracks_for(campaign, first_step[0])
    if not tracks:
        return ''

    counts = dict(
        Contact.objects
        .filter(workspace=campaign.workspace, assigned_campaign=campaign)
        .exclude(sequence_track='')
        .values_list('sequence_track')
        .annotate(n=Count('id'))
    )
    chosen = min(tracks, key=lambda t: (counts.get(t, 0), t))

    contact.sequence_track = chosen
    contact.save(update_fields=['sequence_track'])
    return chosen


def variant_for(campaign, contact):
    """
    The email that should go out next to this contact.

    Returns None when the sequence is finished, or when the step the contact is due
    has no active variant — a step whose emails are still paused should stall the
    contact there, not skip ahead to the next one out of order.

    @param campaign: crm.models.Campaign
    @param contact: crm.models.Contact
    @returns: crm.models.EmailVariant | None
    """
    steps = steps_for(campaign)
    if not steps:
        return None

    position = contact.sequence_step or 0
    later = [s for s in steps if s > position]
    if not later:
        return None
    target = later[0]

    candidates = campaign.variants.filter(status='active', step_number=target)

    track = contact.sequence_track or assign_track(campaign, contact)
    if track:
        tracked = candidates.filter(track=track)
        # Fall back to untracked variants at this step, so a sequence can mix a
        # split test early with a single shared email later.
        candidates = tracked if tracked.exists() else candidates.filter(track='')

    # Fewest sends first, matching the round-robin an untracked A/B test expects.
    return candidates.annotate(n=Count('sends')).order_by('n', 'created_at').first()


def schedule_next(campaign, contact):
    """
    Set `sequence_next_at` for the step after the contact's current position.

    Clears it when the sequence is finished, so a completed contact stops matching
    `due()` rather than being reconsidered every run.

    @param campaign: crm.models.Campaign
    @param contact: crm.models.Contact
    """
    steps = steps_for(campaign)
    later = [s for s in steps if s > (contact.sequence_step or 0)]
    if not later:
        contact.sequence_next_at = None
        contact.save(update_fields=['sequence_next_at'])
        return

    delay = (
        campaign.variants
        .filter(status='active', step_number=later[0])
        .values_list('delay_days', flat=True)
        .first()
    ) or 0

    contact.sequence_next_at = timezone.now() + timezone.timedelta(days=delay)
    contact.save(update_fields=['sequence_next_at'])


def record_step(campaign, contact, variant):
    """
    Advance the contact after a step was sent, and schedule the one after it.

    @param campaign: crm.models.Campaign
    @param contact: crm.models.Contact
    @param variant: crm.models.EmailVariant The variant just sent.
    """
    contact.sequence_step = variant.step_number
    if not contact.sequence_track and variant.track:
        contact.sequence_track = variant.track
    contact.save(update_fields=['sequence_step', 'sequence_track'])
    schedule_next(campaign, contact)


def due(workspace, limit=None):
    """
    Contacts with a sequence step ready to send.

    Only contacts already past step 1, because step 1 is the hopper's job and
    pulling it in here would start sequences for leads nobody released.

    @param workspace: crm.models.Workspace
    @param limit: int | None Maximum contacts to return.
    @returns: list[crm.models.Contact]
    """
    from .models import Contact

    qs = (
        Contact.objects
        .filter(
            workspace=workspace,
            sequence_started=True,
            sequence_step__gte=1,
            sequence_next_at__isnull=False,
            sequence_next_at__lte=timezone.now(),
            drip_sequence_stopped=False,
            drip_paused=False,
            unsubscribed=False,
            complained=False,
            email_bounced=False,
        )
        .exclude(email='')
        .select_related('assigned_campaign', 'campaign')
        .order_by('sequence_next_at')
    )
    return list(qs[:limit] if limit else qs)


def run(workspace, limit=None):
    """
    Send every due sequence step for a workspace.

    `limit` defaults to the workspace's daily cap, which the cap already means for
    the hopper — the two paths share the same budget because the recipient's
    mailbox and our sending reputation do not care which of the two sent an email.
    That cap comes from the warming plan while one is running; see crm.warming.

    @param workspace: crm.models.Workspace
    @param limit: int | None
    @returns: dict Summary with sent/failed/finished counts and a reason when idle.
    """
    from .services.locks import OUTREACH, exclusive

    result = {'sent': 0, 'failed': 0, 'finished': 0, 'skipped': 0, 'reason': None}

    with exclusive(OUTREACH) as acquired:
        if not acquired:
            # Another sender holds the queue; a second pass over the same due
            # contacts would send each of them their next step twice.
            result['reason'] = 'already_running'
            return result
        return _run(workspace, limit, result)


def _run(workspace, limit, result):
    """The body of `run`, executed with the outreach lock held."""
    from . import warming
    from .models import HeatSettings
    from .unsubscribe import suppressed_reason
    from .views import _send_variant_outreach

    cfg = HeatSettings.get_for_workspace(workspace)
    cap = warming.daily_cap(workspace) if limit is None else limit
    if cap <= 0:
        result['reason'] = 'daily_cap_is_zero'
        return result
    if not cfg.resend_api_key:
        result['reason'] = 'no_resend_api_key'
        return result

    contacts = due(workspace)
    if not contacts:
        result['reason'] = 'nothing_due'
        return result

    sender = workspace.owner

    for contact in contacts:
        if result['sent'] >= cap:
            break
        campaign = contact.assigned_campaign or contact.campaign
        if campaign is None:
            # Nothing to advance through; clearing the date stops it being
            # reconsidered on every run.
            contact.sequence_next_at = None
            contact.save(update_fields=['sequence_next_at'])
            result['skipped'] += 1
            continue

        blocked = suppressed_reason(contact)
        if blocked:
            result['skipped'] += 1
            continue

        variant = variant_for(campaign, contact)
        if variant is None:
            # Either finished, or stalled on a step whose emails are paused. Both
            # are resolved by schedule_next, which clears the date when there is
            # genuinely nothing left.
            schedule_next(campaign, contact)
            if contact.sequence_next_at is None:
                result['finished'] += 1
            else:
                result['skipped'] += 1
            continue

        try:
            ok, reason = _send_variant_outreach(
                contact, workspace, sender, cfg, campaign, variant=variant,
            )
        except Exception as exc:
            logger.exception('Sequence send failed for contact %s: %s', contact.pk, exc)
            ok, reason = False, str(exc)

        if ok:
            record_step(campaign, contact, variant)
            result['sent'] += 1
            continue

        if reason in ('campaign_daily_limit', 'campaign_not_active'):
            result['skipped'] += 1
            continue
        result['failed'] += 1
        # Push the retry out a day rather than hammering a failing address on
        # every run, and never silently advance the step — the contact has not
        # received this email.
        contact.sequence_next_at = timezone.now() + timezone.timedelta(days=1)
        contact.save(update_fields=['sequence_next_at'])
        logger.warning('Sequence step %s not sent to contact %s: %s',
                       variant.step_number, contact.pk, reason)

    return result
