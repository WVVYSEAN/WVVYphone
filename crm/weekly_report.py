"""
The weekly sending report mailed to every member of each workspace.

Public API
----------
build(workspace, today)   — the week's numbers and next week's ramp outlook
render(report)            — (subject, plain-text body)
recipients(workspace)     — every member with an address, any role
should_send(report)       — whether a workspace has anything worth reporting

Why the outlook is a forecast, not a decision
---------------------------------------------
The ramp moves inside `warming.evaluate`, at the start of the daily outreach run,
and nowhere else. This module asks the same questions with the same functions —
`sending_days`, `stage_metrics`, `verdict` — but never writes, so a report can be
re-run or previewed without nudging the plan. The cost is that the forecast can be
overtaken: a complaint arriving over the weekend still changes Monday's decision.
The body says so rather than promising an outcome.

Why the rates come from the week, the outlook from the stage
------------------------------------------------------------
Admins asked how *this week* went, so the headline rates cover the last seven days.
The ramp judges the whole window since the current volume began, which may straddle
two weeks or cover only two days. Reporting the week's rates beside the stage's
verdict without saying which is which would let a clean week sit next to a "holding"
it does not explain, so the outlook carries the stage's own numbers.
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from . import warming
from .models import (
    WARMING_DAYS_PER_STAGE,
    EmailThread,
    VariantSend,
)

# The week ends on the report day, inclusive. Seven days rather than "since Monday"
# so a report sent on any day still covers a full week.
WINDOW_DAYS = 7

ADVANCING = 'advancing'
HOLDING = 'holding'
STEPPING_BACK = 'stepping_back'
FULL_VOLUME = 'full_volume'
NOT_WARMING = 'not_warming'


def build(workspace, today=None):
    """
    Everything the report says about one workspace, as plain data.

    @param workspace: crm.models.Workspace
    @param today: datetime.date | None The last day of the reported week.
    @returns: dict
    """
    today = today or timezone.localdate()
    since = today - timedelta(days=WINDOW_DAYS - 1)

    week = warming.stage_metrics(workspace, since)
    # stage_metrics has only a lower bound, which is right for "since the stage
    # began" and right here too as long as the report is for the current week.
    # Opens are not a warming signal so it does not count them.
    opened = VariantSend.objects.filter(
        workspace=workspace, sent_at__date__gte=since, opened=True,
    ).count()

    # Every path that sends writes an outbound EmailThread, so this is the
    # domain's real volume. Campaign sends are the subset the rates are measured
    # on, because only they carry the per-send outcome flags.
    # Floored at the campaign count so a send whose thread row is missing can
    # never make the total read lower than one of its own parts.
    total_sent = max(week['sends'], EmailThread.objects.filter(
        contact__workspace=workspace,
        direction='outbound',
        sent_at__date__gte=since,
    ).count())

    def rate(n):
        return (n / week['sends']) if week['sends'] else 0.0

    return {
        'workspace':      workspace,
        'since':          since,
        'until':          today,
        'total_sent':     total_sent,
        'campaign_sent':  week['sends'],
        'opened':         opened,
        'bounced':        week['bounced'],
        'complained':     week['complained'],
        'unsubscribed':   week['unsubscribed'],
        'open_rate':      rate(opened),
        'bounce_rate':    week['bounce_rate'],
        'complaint_rate': week['complaint_rate'],
        'unsubscribe_rate': week['unsubscribe_rate'],
        'outlook':        outlook(workspace),
    }


def outlook(workspace):
    """
    What the ramp is expected to do next, without changing it.

    Mirrors the branches of `warming.evaluate` in the same order: a step-back is
    looked for before the week-of-evidence requirement, exactly as it is there.

    @param workspace: crm.models.Workspace
    @returns: dict With `call`, `cap`, `next_cap` and a one-line `reason`.
    """
    plan = warming.plan_for(workspace)
    if plan is None or not plan.enabled:
        cap = warming.daily_cap(workspace)
        return {
            'call': NOT_WARMING, 'cap': cap, 'next_cap': cap,
            'reason': 'Domain warming is off, so the daily cap stays at the '
                      'number set in Settings.',
        }

    cap = plan.current_cap()
    rungs = plan.get_ladder()
    up = rungs[min(plan.stage + 1, len(rungs) - 1)]
    down = rungs[max(plan.stage - 1, 0)]

    if plan.stage_started_on is None:
        return {
            'call': HOLDING, 'cap': cap, 'next_cap': cap,
            'reason': f'Warming begins on the next sending day at {cap} a day.',
        }

    metrics = warming.stage_metrics(workspace, plan.stage_started_on)
    call, why = warming.verdict(metrics)
    days = warming.sending_days(workspace, plan.stage_started_on)
    stage_note = (
        f'At this volume since {_date(plan.stage_started_on)}: '
        f'{metrics["sends"]} sends, {metrics["bounced"]} hard bounces, '
        f'{metrics["complained"]} spam reports, {metrics["unsubscribed"]} opt-outs.'
    )

    if call == 'back' and plan.stage > 0:
        return {
            'call': STEPPING_BACK, 'cap': cap, 'next_cap': down,
            'reason': f'{why}. {stage_note}',
        }
    if call in ('back', 'hold'):
        return {
            'call': HOLDING, 'cap': cap, 'next_cap': cap,
            'reason': f'{why}. {stage_note}',
        }
    if plan.at_cruise():
        return {
            'call': FULL_VOLUME, 'cap': cap, 'next_cap': cap,
            'reason': f'The ramp is complete and deliverability is clean. {stage_note}',
        }
    if days < WARMING_DAYS_PER_STAGE:
        more = WARMING_DAYS_PER_STAGE - days
        return {
            'call': HOLDING, 'cap': cap, 'next_cap': cap,
            'reason': (
                f'{days} of {WARMING_DAYS_PER_STAGE} sending days completed at this '
                f'volume. If the next {more} stay clean the cap rises to {up} a day. '
                f'{stage_note}'
            ),
        }
    return {
        'call': ADVANCING, 'cap': cap, 'next_cap': up,
        'reason': f'A clean week at {cap} a day. {stage_note}',
    }


def should_send(report):
    """
    Whether this workspace gets a report this week.

    A workspace that sent nothing and is not warming has nothing to say, and a weekly
    email of zeros is how a report gets filtered unread. A warming workspace that
    sent nothing is reported precisely because it should have sent something — a
    week of silence is how the broken cron was found last time.
    """
    return report['total_sent'] > 0 or report['outlook']['call'] != NOT_WARMING


def recipients(workspace):
    """
    Every member of the workspace with an address, whatever their role, once each.

    Wider than the per-batch report, which stays with owners and admins: that one
    arrives every sending day and is operational, while this is a once-a-week
    summary of how the campaign is doing that everyone on the account can use.
    Pending invites are not included — an address becomes a member on first
    sign-in, and the report starts then. Addresses in WEEKLY_REPORT_EXCLUDE are
    left out.
    """
    from .models import WorkspaceMembership

    emails = (
        WorkspaceMembership.objects
        .filter(workspace=workspace)
        .exclude(user__email='')
        .values_list('user__email', flat=True)
    )
    seen, out = set(settings.WEEKLY_REPORT_EXCLUDE), []
    for email in emails:
        key = email.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(email.strip())
    return out


_HEADLINES = {
    ADVANCING:     lambda o: f'ADVANCING — {o["cap"]} to {o["next_cap"]} emails a day',
    HOLDING:       lambda o: f'HOLDING — {o["cap"]} emails a day',
    STEPPING_BACK: lambda o: f'STEPPING BACK — {o["cap"]} to {o["next_cap"]} emails a day',
    FULL_VOLUME:   lambda o: f'AT FULL VOLUME — {o["cap"]} emails a day',
    NOT_WARMING:   lambda o: f'NOT WARMING — {o["cap"]} emails a day',
}


def _pct(rate):
    # Two decimals because the complaint gate sits at 0.08%; one decimal would show
    # a domain at the limit as 0.1% and one well under it as 0.0%.
    return f'{rate * 100:.2f}%'


def _date(d):
    return f'{d:%b} {d.day}'


def render(report):
    """
    (subject, body) as plain text.

    @param report: dict From `build`.
    @returns: tuple[str, str]
    """
    ws = report['workspace']
    o = report['outlook']
    period = f'{_date(report["since"])} – {_date(report["until"])}, {report["until"]:%Y}'
    campaign = report['campaign_sent']
    other = max(0, report['total_sent'] - campaign)

    lines = [
        f'Weekly sending report — {ws.name}',
        period,
        '',
        f'Emails sent:       {report["total_sent"]}',
    ]
    if other:
        lines += [
            f'  Campaign emails: {campaign}',
            f'  Other emails:    {other} (replies, drip and manual sends)',
        ]
    lines += [
        '',
        f'Open rate:         {_pct(report["open_rate"])}  ({report["opened"]})',
        f'Bounce rate:       {_pct(report["bounce_rate"])}  ({report["bounced"]})',
        f'Spam report rate:  {_pct(report["complaint_rate"])}  ({report["complained"]})',
        f'Opt-out rate:      {_pct(report["unsubscribe_rate"])}  ({report["unsubscribed"]})',
        '',
        f'Next week: {_HEADLINES[o["call"]](o)}',
        o['reason'].strip(),
        '',
        'Notes',
        '- Rates are measured on campaign emails.',
        '- Open rates run high: Apple Mail and some corporate filters open every '
        'message automatically.',
    ]
    if o['call'] != NOT_WARMING:
        lines.append(
            '- The outlook is a forecast. The ramp makes its decision on the morning '
            'of the next sending day, so anything arriving before then can change it.'
        )
    lines += [
        '',
        f'Dashboard: {settings.SITE_URL.rstrip("/")}/',
    ]

    subject = f'Weekly report for {ws.name}: {_HEADLINES[o["call"]](o)}'
    return subject, '\n'.join(lines) + '\n'
