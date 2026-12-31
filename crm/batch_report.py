"""
The report each workspace's admins get when an outreach batch finishes.

One email per admin per batch: which campaigns sent, what day of each campaign
it is, how many went out, and how many hard bounces there have been. It also goes
out when a batch sent nothing because every attempt failed. That case matters
most: from late September to 2026-10-07 Casa By Pend's daily run refused every
email with a Resend 403 and nobody noticed for over a week, because a failed run
looked exactly like a quiet one.

Deliberately not campaign mail:
- It goes through the system key (`_auth_mail_credentials`), like sign-in links,
  so it neither depends on nor spends the client's sending reputation.
- It writes no EmailThread or VariantSend, so warming never counts it.
- It carries no unsubscribe link: it is account mail to the workspace's own
  admins, not commercial email to a contact.

Bounces arrive by webhook minutes to hours after a send, so a report written the
moment a batch ends cannot know this batch's bounces. It reports the last 24 hours
and the campaign to date instead, which in practice means each report carries the
previous batch's bounces. Only permanent bounces count (`Contact.email_bounced`),
the same definition warming uses; soft bounces never suppress anyone.

Never raises. A report that fails to build or send is logged and dropped: losing
a summary is a nuisance, but an exception here would abort the outreach run that
called it, partway through its workspaces.
"""

import html
import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Count, Min, Q
from django.utils import timezone

logger = logging.getLogger(__name__)


def campaign_rows(workspace, now=None):
    """One row per campaign that sent today, with its day number and bounces."""
    from .models import Contact, VariantSend

    now   = now or timezone.now()
    today = timezone.localdate(now)
    since = now - timedelta(hours=24)

    sent_today = (
        VariantSend.objects
        .filter(workspace=workspace, sent_at__date=today)
        .values('variant__campaign_id', 'variant__campaign__name')
        .annotate(n=Count('id'))
        .order_by('variant__campaign__name')
    )

    rows = []
    for row in sent_today:
        campaign_id = row['variant__campaign_id']
        sends = VariantSend.objects.filter(workspace=workspace, variant__campaign_id=campaign_id)
        first = sends.aggregate(first=Min('sent_at'))['first']
        bounced = Contact.objects.filter(
            workspace=workspace, email_bounced=True,
            variant_sends__variant__campaign_id=campaign_id,
        ).distinct()
        sent_total = sends.count()
        opened     = sends.filter(opened=True)
        rows.append({
            'campaign':    row['variant__campaign__name'],
            'day':         (today - timezone.localdate(first)).days + 1 if first else 1,
            'sent_today':  row['n'],
            'sent_total':  sent_total,
            # People who opened for the first time in the window, not pixel loads.
            'opens_24h':   opened.filter(opened_at__gte=since).count(),
            'open_rate':   round(opened.count() / sent_total * 100, 1) if sent_total else 0,
            'bounces_24h': bounced.filter(email_bounced_at__gte=since).count(),
            'bounces_total': bounced.count(),
        })
    return rows


def recipients(workspace):
    """Every owner and admin of the workspace with an address, once each."""
    from .models import WorkspaceMembership

    emails = (
        WorkspaceMembership.objects
        .filter(workspace=workspace, role__in=('owner', 'admin'))
        .exclude(user__email='')
        .values_list('user__email', flat=True)
    )
    seen, out = set(), []
    for email in emails:
        key = email.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(email.strip())
    return out


def compose(workspace, *, sent, failed, error='', now=None):
    """(subject, html, text) for one batch."""
    from . import warming

    rows        = campaign_rows(workspace, now=now)
    total_today = warming.sent_today(workspace)
    lead_day    = max((r['day'] for r in rows), default=None)

    if sent == 0 and failed:
        subject = f'⚠ {workspace.name}: today\'s batch sent nothing — {failed} failed'
    else:
        day = f'Day {lead_day} — ' if lead_day else ''
        subject = f'{workspace.name}: {day}{sent} sent' + (f', {failed} failed' if failed else '')

    lines = [f'Outreach batch for {workspace.name} — {timezone.localdate(now or timezone.now()):%A %d %B %Y}', '']
    lines.append(f'Sent in this batch: {sent}')
    if failed:
        lines.append(f'Failed in this batch: {failed}')
    lines.append(f'Sent today in total: {total_today}')
    if error:
        lines += ['', f'Sending is failing: {error}']
    lines.append('')
    if rows:
        for r in rows:
            lines.append(
                f'{r["campaign"]} — Day {r["day"]}: {r["sent_today"]} sent today '
                f'({r["sent_total"]} to date). Opens: {r["opens_24h"]} new in the last 24h, '
                f'{r["open_rate"]}% to date. Bounces: {r["bounces_24h"]} in the last 24h, '
                f'{r["bounces_total"]} to date.'
            )
    else:
        lines.append('No campaign emails went out today.')
    base = (getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    if base:
        lines += ['', f'Campaigns: {base}/campaigns/']
    text = '\n'.join(lines)

    esc = html.escape
    table = ''.join(
        f'<tr><td style="padding:6px 10px;border-bottom:1px solid #eee">{esc(r["campaign"])}</td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #eee;text-align:right">Day {r["day"]}</td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #eee;text-align:right">{r["sent_today"]}'
        f' <span style="color:#888">/ {r["sent_total"]}</span></td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #eee;text-align:right">{r["opens_24h"]}'
        f' <span style="color:#888">/ {r["open_rate"]}%</span></td>'
        f'<td style="padding:6px 10px;border-bottom:1px solid #eee;text-align:right">{r["bounces_24h"]}'
        f' <span style="color:#888">/ {r["bounces_total"]}</span></td></tr>'
        for r in rows
    )
    alert = (f'<p style="background:#fff4e5;border:1px solid #f5c26b;padding:10px 12px;border-radius:6px">'
             f'<strong>Sending is failing:</strong> {esc(error)}</p>') if error else ''
    html_body = f"""<!DOCTYPE html><html><body style="font-family:Arial,Helvetica,sans-serif;color:#222;font-size:14px">
<h2 style="font-size:18px;margin:0 0 4px">{esc(workspace.name)} — outreach batch</h2>
<p style="color:#666;margin:0 0 16px">{timezone.localdate(now or timezone.now()):%A %d %B %Y}</p>
{alert}
<p style="margin:0 0 16px">Sent in this batch: <strong>{sent}</strong>{f' · Failed: <strong>{failed}</strong>' if failed else ''} · Sent today in total: <strong>{total_today}</strong></p>
{('<table role="presentation" cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;max-width:600px">'
  '<tr style="text-align:left;color:#666;font-size:12px"><th style="padding:6px 10px">Campaign</th>'
  '<th style="padding:6px 10px;text-align:right">Day</th><th style="padding:6px 10px;text-align:right">Sent today / to date</th>'
  '<th style="padding:6px 10px;text-align:right">Opens 24h / rate</th>'
  '<th style="padding:6px 10px;text-align:right">Bounces 24h / to date</th></tr>' + table + '</table>')
  if rows else '<p>No campaign emails went out today.</p>'}
<p style="color:#888;font-size:12px;margin-top:16px">Bounces are permanent (hard) bounces only. They arrive after sending, so each report includes the previous batch's.</p>
{f'<p><a href="{esc(base)}/campaigns/">Open campaigns</a></p>' if base else ''}
</body></html>"""
    return subject, html_body, text


def send(workspace, *, sent, failed, error='', now=None):
    """Email the batch report to the workspace's admins. Returns how many it reached."""
    from .services.resend import send as _resend_send
    from .views import _auth_mail_credentials

    if not sent and not failed:
        return 0
    try:
        to = recipients(workspace)
        if not to:
            return 0
        subject, html_body, text = compose(workspace, sent=sent, failed=failed, error=error, now=now)
        key, from_addr = _auth_mail_credentials(to[0], workspace=workspace)
        if not key:
            logger.warning('batch report for workspace %s not sent: no Resend key', workspace.pk)
            return 0
        delivered = 0
        # One message per admin, so nobody sees the others' addresses.
        for address in to:
            try:
                _resend_send(key, from_addr=from_addr, to=[address], subject=subject[:500],
                             html=html_body, text=text,
                             custom_variables={'model_type': 'batch_report'})
                delivered += 1
            except Exception:
                logger.exception('batch report to %s for workspace %s failed', address, workspace.pk)
        return delivered
    except Exception:
        logger.exception('batch report for workspace %s could not be built', workspace.pk)
        return 0
