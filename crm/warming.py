"""
Domain warming: a gated ramp that owns the daily send cap.

Sending reputation belongs to the domain in the From address, not to a campaign.
Every campaign in a workspace sends from the same address — `UserProfile.from_email`
falling back to `HeatSettings.from_email` — so eight campaigns do not have eight
reputations to warm. They share one, and they draw down one budget. Hence one plan
per workspace, with campaigns visible only as contributors to it.

Public API
----------
plan_for(workspace)                    — the plan, or None if the workspace has no ramp
daily_cap(workspace)                   — the authoritative cap for today
sent_today(workspace)                  — everything already emailed today, every path
remaining_today(workspace)             — cap minus that, floored at zero
sending_days(workspace, since)         — days that actually sent, since a date
stage_metrics(workspace, since, ...)   — sends and deliverability over a window
verdict(metrics)                       — 'advance' | 'hold' | 'back', with a reason
evaluate(workspace, today)             — move the ramp if it is due to move
contribution(workspace, since)         — sends per campaign, for the UI tabs

Why the cap is taken from here and not from HeatSettings
--------------------------------------------------------
`HeatSettings.cold_lead_emails_per_day` used to be read directly by every sender.
While a plan is enabled this module answers instead and that field is ignored, so a
ramp cannot be quietly overridden by someone typing a bigger number into settings.
Disabling the plan hands control straight back to it, which is the escape hatch.

Why decisions are derived from the send log
-------------------------------------------
Days at a stage are counted from actual sends rather than incremented once per run.
A day the cron failed is not evidence that the current volume is safe, and a stored
counter cannot tell the difference — it would advance the ramp on the strength of
five days of silence. That failure mode is not hypothetical here; the sender spent a
week running a web server instead of sending anything.

The minimum-sample rule
-----------------------
Rates are meaningless at low volume. One complaint out of 200 sends is 0.5%, six
times the level Gmail will tolerate, and would freeze the ramp permanently on the
strength of one person's bad morning. So below `WARMING_MIN_SAMPLE` sends a rate
decides nothing and only absolute counts apply. This is the one place where being
less trigger-happy is the safer choice: the alternative is a ramp that never moves,
which ends with someone disabling the whole thing and sending 500 a day by hand.
"""
import logging

from django.utils import timezone

from .models import (
    WARMING_ABSOLUTE_HOLDS,
    WARMING_DAYS_PER_STAGE,
    WARMING_GATES,
    WARMING_MIN_SAMPLE,
    WarmingEvent,
    WarmingPlan,
)

logger = logging.getLogger(__name__)

# Display names and the metric keys each gate reads, kept together so a reason
# string and the threshold it came from cannot drift apart.
_GATE_META = {
    'bounce':      ('Hard bounce rate', 'bounce_rate', 'bounced'),
    'complaint':   ('Complaint rate', 'complaint_rate', 'complained'),
    'unsubscribe': ('Unsubscribe rate', 'unsubscribe_rate', 'unsubscribed'),
}

# Order matters: the worst signal should name the reason. A bounce problem is an
# address-quality problem and shows up first; a complaint problem is a content or
# targeting problem and is the one that actually gets a domain blocked.
_GATE_ORDER = ('complaint', 'bounce', 'unsubscribe')


def plan_for(workspace):
    """
    The workspace's warming plan, or None.

    Deliberately does not create one. `evaluate` and `daily_cap` run for every
    workspace on every outreach cycle, and creating a row as a side effect of
    reading would opt every workspace into a ramp nobody asked for.

    @param workspace: crm.models.Workspace
    @returns: crm.models.WarmingPlan | None
    """
    return WarmingPlan.objects.filter(workspace=workspace).first()


def daily_cap(workspace):
    """
    How many emails this workspace may send today.

    The single answer for every sender. While a plan is enabled it wins outright
    over `HeatSettings.cold_lead_emails_per_day`; otherwise that field governs, so
    a workspace that never turns warming on behaves exactly as it did before.

    @param workspace: crm.models.Workspace
    @returns: int
    """
    from .models import HeatSettings

    plan = plan_for(workspace)
    if plan is not None and plan.enabled:
        return plan.current_cap()
    return HeatSettings.get_for_workspace(workspace).cold_lead_emails_per_day


def sent_today(workspace, today=None):
    """
    Every email this workspace has already put on the wire today.

    Counted from outbound `EmailThread` rows rather than `VariantSend`, because
    campaign sends are not the only thing that spends reputation: AI follow-ups and
    drip emails leave the same domain and land in the same inboxes, and both write
    an EmailThread. Counting only campaign sends would let those two quietly double
    the day's volume while the ramp reported it was behaving.

    @param workspace: crm.models.Workspace
    @param today: datetime.date | None
    @returns: int
    """
    from .models import EmailThread

    today = today or timezone.localdate()
    return EmailThread.objects.filter(
        contact__workspace=workspace,
        direction='outbound',
        sent_at__date=today,
    ).count()


def remaining_today(workspace, today=None):
    """
    Budget left for today, floored at zero.

    @param workspace: crm.models.Workspace
    @param today: datetime.date | None
    @returns: int
    """
    return max(0, daily_cap(workspace) - sent_today(workspace, today=today))


def budget_remaining(workspace, today=None):
    """
    Budget left today for the paths that only defer to the cap while warming is on.

    Returns None to mean "not governed". AI follow-ups and drip emails have never
    consulted the daily cap, and a cap of 0 is extremely common — it is the off
    switch for campaign outreach. Making those two paths respect it unconditionally
    would silently stop drip for every workspace that has campaign sending paused,
    which is a change nobody asked for. Once a ramp is running the calculus flips:
    the plan is only truthful if it accounts for every email leaving the domain.

    @param workspace: crm.models.Workspace
    @param today: datetime.date | None
    @returns: int | None
    """
    plan = plan_for(workspace)
    if plan is None or not plan.enabled:
        return None
    return remaining_today(workspace, today=today)


def sending_days(workspace, since):
    """
    Distinct days that actually sent something, from `since` onwards inclusive.

    @param workspace: crm.models.Workspace
    @param since: datetime.date
    @returns: int
    """
    from .models import VariantSend

    if since is None:
        return 0
    dates = (
        VariantSend.objects
        .filter(workspace=workspace, sent_at__date__gte=since)
        .values_list('sent_at__date', flat=True)
    )
    return len(set(dates))


def stage_metrics(workspace, since, campaign=None):
    """
    Sends and deliverability outcomes over a window.

    Outcomes are counted through the sends that reached each contact rather than
    off `Contact` directly. That is what makes the same function work for one
    campaign and for the whole workspace: a contact row has no campaign, a send
    does. It also means bounces are counted per person rather than per message, so
    one dead address that received two steps is one bounce.

    Bounces come from `Contact.email_bounced`, which the webhook only sets for
    permanent failures. `VariantSend.bounced` is set for soft bounces too, and a
    full mailbox is not a reputation problem.

    Unsubscribes exclude anyone who complained, because `_handle_complaint` sets
    both and counting them twice would make the ramp step back over one event.

    @param workspace: crm.models.Workspace
    @param since: datetime.date | None
    @param campaign: crm.models.Campaign | None Restrict to one campaign's sends.
    @returns: dict
    """
    from .models import VariantSend

    sends = VariantSend.objects.filter(workspace=workspace)
    if since is not None:
        sends = sends.filter(sent_at__date__gte=since)
    if campaign is not None:
        sends = sends.filter(variant__campaign=campaign)

    total = sends.count()

    def people(field, **criteria):
        """
        Distinct contacts among these sends whose outcome landed in the window.

        The timestamp is filtered as well as the flag, so a contact who bounced
        two stages ago is not counted against the current one.
        """
        if since is not None:
            criteria[f'contact__{field}__date__gte'] = since
        return sends.filter(**criteria).values('contact_id').distinct().count()

    bounced = people('email_bounced_at', contact__email_bounced=True)
    complained = people('complained_at', contact__complained=True)
    unsubscribed = people(
        'unsubscribed_at', contact__unsubscribed=True, contact__complained=False,
    )

    def rate(n):
        return (n / total) if total else 0.0

    return {
        'sends':            total,
        'bounced':          bounced,
        'complained':       complained,
        'unsubscribed':     unsubscribed,
        'bounce_rate':      rate(bounced),
        'complaint_rate':   rate(complained),
        'unsubscribe_rate': rate(unsubscribed),
        # Whether a rate from this window is allowed to decide anything.
        'judgeable':        total >= WARMING_MIN_SAMPLE,
        'min_sample':       WARMING_MIN_SAMPLE,
    }


def verdict(metrics):
    """
    What the ramp should do about these numbers.

    Step-backs are looked for before holds so the worse signal names the reason,
    and both are looked for before concluding all is well.

    @param metrics: dict From `stage_metrics`.
    @returns: tuple[str, str] One of 'advance' / 'hold' / 'back', and a reason.
    """
    if not metrics['judgeable']:
        # Too few sends for a percentage to mean anything. Absolute counts still
        # catch a genuine disaster; anything subtler is indistinguishable from
        # noise at this volume and must not be allowed to stall the ramp.
        for key in _GATE_ORDER:
            limit = WARMING_ABSOLUTE_HOLDS.get(key)
            if limit is None:
                continue
            count = metrics[_GATE_META[key][2]]
            if count >= limit:
                return 'hold', (
                    f'{count} {key}{"s" if count != 1 else ""} in only '
                    f'{metrics["sends"]} sends — too few to judge by rate, '
                    f'holding until the picture is clearer'
                )
        return 'advance', ''

    for level, call in (('back', 'back'), ('hold', 'hold')):
        for key in _GATE_ORDER:
            threshold = WARMING_GATES[key].get(level)
            if threshold is None:
                continue
            label, rate_key, _ = _GATE_META[key]
            rate = metrics[rate_key]
            if rate >= threshold:
                verb = 'stepping back' if call == 'back' else 'holding'
                return call, (
                    f'{label} {rate * 100:.2f}% is at or above the '
                    f'{threshold * 100:.2f}% limit — {verb}'
                )

    return 'advance', ''


def contribution(workspace, since):
    """
    Sends per campaign over a window, newest-largest first.

    @param workspace: crm.models.Workspace
    @param since: datetime.date | None
    @returns: list[dict] Each with campaign id, name and send count.
    """
    from django.db.models import Count

    from .models import VariantSend

    sends = VariantSend.objects.filter(workspace=workspace)
    if since is not None:
        sends = sends.filter(sent_at__date__gte=since)

    rows = (
        sends
        .values('variant__campaign_id', 'variant__campaign__name')
        .annotate(sends=Count('id'))
        .order_by('-sends')
    )
    return [
        {
            'id':    row['variant__campaign_id'],
            'name':  row['variant__campaign__name'] or 'Untitled',
            'sends': row['sends'],
        }
        for row in rows
        if row['variant__campaign_id']
    ]


def evaluate(workspace, today=None):
    """
    Move the ramp for today, if it is due to move.

    Called once at the start of the daily outreach run, before any of the budget is
    spent, so the cap the senders read is the one today's decision produced. Riding
    the existing cron rather than adding a schedule of its own is deliberate: a
    second Railway service is a second thing that can silently be misconfigured,
    and that has already cost this project a week of sending.

    Idempotent for a given day. A manual `run_outreach` alongside the scheduled one
    must not advance two stages in an afternoon.

    @param workspace: crm.models.Workspace
    @param today: datetime.date | None
    @returns: crm.models.WarmingPlan | None None when the workspace has no live plan.
    """
    plan = plan_for(workspace)
    if plan is None or not plan.enabled:
        return None

    today = today or timezone.localdate()

    if plan.stage_started_on is None:
        return _begin(plan, today)

    if plan.last_evaluated_on == today:
        return plan

    plan.last_evaluated_on = today
    plan.sending_days_at_stage = sending_days(workspace, plan.stage_started_on)

    metrics = stage_metrics(workspace, plan.stage_started_on)
    call, reason = verdict(metrics)
    detail = _describe(metrics)

    if call == 'back':
        # Checked before the days-at-stage requirement: a domain turning bad on
        # day two should not have to wait out the rest of the week at a volume
        # that is already hurting it.
        return _step_back(plan, today, reason, detail)

    elapsed_days = ((today - plan.stage_started_on).days if plan.calendar_days
                    else plan.sending_days_at_stage)
    if elapsed_days < plan.days_per_stage:
        # Still gathering the week of evidence. Not an event worth recording —
        # logging this daily would bury the decisions that matter.
        if call == 'advance':
            plan.hold_reason = ''
            plan.status = 'cruising' if plan.at_cruise() else 'ramping'
        else:
            plan.status = 'holding'
            plan.hold_reason = reason
        plan.save()
        return plan

    if call == 'hold':
        return _hold(plan, reason, detail)

    return _advance(plan, today, detail)


def _begin(plan, today):
    """Open the first window. Called once, when a plan is first enabled."""
    plan.stage_started_on = today
    plan.sending_days_at_stage = 0
    plan.last_evaluated_on = today
    plan.hold_reason = ''
    plan.status = 'cruising' if plan.at_cruise() else 'ramping'
    plan.save()
    _record(plan, 'started', plan.current_cap(), plan.current_cap(),
            f'Warming started at {plan.current_cap()} a day.')
    return plan


def _advance(plan, today, detail):
    """Clean week at this volume — move up one rung, or settle at the top."""
    if plan.at_cruise():
        if plan.status != 'cruising':
            plan.status = 'cruising'
            plan.hold_reason = ''
            plan.save()
            _record(plan, 'cruise', plan.current_cap(), plan.current_cap(),
                    f'Reached full volume at {plan.current_cap()} a day. {detail}')
        else:
            plan.save()
        return plan

    was = plan.current_cap()
    plan.stage += 1
    plan.stage_started_on = today
    plan.sending_days_at_stage = 0
    plan.status = 'cruising' if plan.at_cruise() else 'ramping'
    plan.hold_reason = ''
    plan.save()
    _record(plan, 'advanced', was, plan.current_cap(),
            f'Clean week at {was} a day. {detail}')
    return plan


def _hold(plan, reason, detail):
    """Stay at this volume. Logged only when the reason is new."""
    changed = plan.hold_reason != reason or plan.status != 'holding'
    plan.status = 'holding'
    plan.hold_reason = reason
    plan.save()
    if changed:
        _record(plan, 'held', plan.current_cap(), plan.current_cap(),
                f'{reason}. {detail}')
    return plan


def _step_back(plan, today, reason, detail):
    """
    Drop a rung and start the window again at the lower volume.

    At the bottom of the ladder there is nowhere to go, so the plan holds instead
    and says why. Dropping to zero would look like the ramp had finished rather
    than like something was wrong.
    """
    if plan.stage == 0:
        return _hold(plan, reason, detail)

    was = plan.current_cap()
    plan.stage -= 1
    plan.stage_started_on = today
    plan.sending_days_at_stage = 0
    plan.status = 'holding'
    plan.hold_reason = reason
    plan.save()
    _record(plan, 'stepped_back', was, plan.current_cap(), f'{reason}. {detail}')
    logger.warning('Warming stepped back for workspace %s: %s', plan.workspace_id, reason)
    return plan


def _describe(metrics):
    """The numbers a decision was made on, frozen into the event log."""
    return (
        f'{metrics["sends"]} sends, {metrics["bounced"]} hard bounces, '
        f'{metrics["complained"]} complaints, {metrics["unsubscribed"]} opt-outs.'
    )


def _record(plan, kind, from_cap, to_cap, detail):
    return WarmingEvent.objects.create(
        plan=plan, kind=kind, from_cap=from_cap, to_cap=to_cap, detail=detail,
    )
