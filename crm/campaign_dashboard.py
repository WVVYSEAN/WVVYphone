"""Campaign-scoped reporting. Date ranges describe send cohorts, not event dates."""
from datetime import timedelta

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.http import Http404
from django.utils import timezone

from .authflow import is_master
from .models import Campaign, Contact, EmailVariant, VariantSend, STAGE_META


def health_score(total, bounces, complaints, unsubscribes):
    if not total:
        return {'score': None, 'status': 'No sending data', 'tone': 'neutral', 'provisional': True}
    # Product score: each risk consumes its own weighted portion of 100 points.
    # Spam reports are complaints, so they are counted once. These are internal
    # warning thresholds, not a claim to measure inbox placement.
    rates = [bounces / total * 100, complaints / total * 100, unsubscribes / total * 100]
    score = round(100 - sum(weight * min(1, rate / threshold)
                           for rate, threshold, weight in zip(rates, [2, .1, 1], [40, 40, 20])))
    attention = score < 80 or any(rate >= threshold for rate, threshold in zip(rates, [2, .1, 1]))
    return {'score': score, 'status': 'Needs attention' if attention else 'Healthy',
            'tone': 'warning' if attention else 'good', 'provisional': total < 100}


def campaign_contacts(workspace, campaign):
    qs = Contact.objects.filter(workspace=workspace)
    if campaign:
        qs = qs.filter(Q(assigned_campaign=campaign) | Q(campaign=campaign) |
                       Q(pk__in=VariantSend.objects.filter(workspace=workspace,
                           variant__campaign=campaign).values('contact_id')))
    return qs


def messages_left(workspace, campaigns):
    """One email per remaining active step, never one per A/B alternative.

    Includes queued leads that have not started; paused sequences remain planned.
    Suppressed/replied/stopped recipients are excluded. An unassigned track is
    an estimate using the longest available path until its first send assigns it.
    """
    by_id = {c.pk: c for c in campaigns}
    plans = {}
    for row in EmailVariant.objects.filter(campaign_id__in=by_id, status='active').values(
            'campaign_id', 'step_number', 'track'):
        plans.setdefault(row['campaign_id'], {}).setdefault(row['track'], set()).add(row['step_number'])
    default = next((c.pk for c in campaigns if c.is_default and c.status == 'active'), None)
    contacts = Contact.objects.filter(workspace=workspace, unsubscribed=False, complained=False,
        email_bounced=False, drip_sequence_stopped=False).exclude(email='').exclude(
        stage__in=['closed_won', 'closed_lost']).values(
        'assigned_campaign_id', 'campaign_id', 'stage', 'skip_default_campaign',
        'sequence_step', 'sequence_track')
    count = 0
    for c in contacts.iterator():
        cid = c['assigned_campaign_id'] or c['campaign_id']
        if not cid and c['stage'] == 'hopper' and not c['skip_default_campaign']:
            cid = default
        if cid not in plans:
            continue
        tracks = plans[cid]
        position = c['sequence_step'] if c['campaign_id'] == cid else 0
        common = tracks.get('', set())
        if c['sequence_track']:
            paths = [common | tracks.get(c['sequence_track'], set())]
        else:
            paths = [common | steps for steps in tracks.values()]
        count += max((sum(step > position for step in path) for path in paths), default=0)
    return count


def dashboard_context(request, workspace, membership):
    campaigns = list(Campaign.objects.filter(workspace=workspace).order_by('-last_edited_at', '-pk'))
    # Include a default campaign's unassigned hopper only when computing its plan.
    raw = request.GET.get('campaign')
    selected = None
    if raw != 'all' and campaigns:
        if raw is None:
            selected = campaigns[0]
        else:
            selected = next((c for c in campaigns if str(c.pk) == raw), None)
            if selected is None:
                raise Http404('Campaign not found')
    elif raw not in (None, 'all'):
        raise Http404('Campaign not found')
    range_key = request.GET.get('range', '30d')
    if range_key not in ('7d', '30d', '90d', 'all'):
        range_key = '30d'
    today = timezone.localdate()
    days = {'7d': 7, '30d': 30, '90d': 90}.get(range_key)
    start = today - timedelta(days=days - 1) if days else None
    sends = VariantSend.objects.filter(workspace=workspace)
    if selected:
        sends = sends.filter(variant__campaign=selected)
    all_sends = sends
    if start:
        sends = sends.filter(sent_at__date__gte=start)
    stats = sends.aggregate(total=Count('pk'), contacted=Count('contact_id', distinct=True),
        replies=Count('contact_id', distinct=True, filter=Q(replied=True)),
        bounces=Count('pk', filter=Q(bounced=True)), complaints=Count('pk', filter=Q(complained=True)),
        unsubscribes=Count('pk', filter=Q(unsubscribed=True, complained=False)),
        opens=Count('pk', filter=Q(opened=True)), clicks=Count('pk', filter=Q(clicked=True)), bookings=Count('pk', filter=Q(booked=True)))
    contacts = campaign_contacts(workspace, selected)
    if selected and selected.is_default:
        contacts = contacts | Contact.objects.filter(workspace=workspace, stage='hopper',
            assigned_campaign__isnull=True, skip_default_campaign=False)
    total_contacts = contacts.count()
    contacted_all = all_sends.values('contact_id').distinct().count()
    stats.update(total_contacts=total_contacts,
                 remaining_contacts=max(0, total_contacts - contacted_all),
                 reply_rate=round(100 * stats['replies'] / stats['contacted'], 1) if stats['contacted'] else 0,
                 today=all_sends.filter(sent_at__date=today).count(),
                 messages_left=messages_left(workspace, [selected] if selected else campaigns))
    health = health_score(stats['total'], stats['bounces'], stats['complaints'], stats['unsubscribes'])
    risks = [{'label': label, 'count': stats[key],
              'rate': round(stats[key] / stats['total'] * 100, 2) if stats['total'] else None,
              'threshold': threshold}
             for label, key, threshold in [('Bounces', 'bounces', '2'),
                ('Spam complaints', 'complaints', '0.1'), ('Unsubscribes', 'unsubscribes', '1')]]
    from . import warming
    workspace_cap = warming.daily_cap(workspace)
    daily_limit = selected.daily_send_limit if selected else None
    effective_cap = min(daily_limit, workspace_cap) if daily_limit is not None else workspace_cap
    # Daily chart includes explicit zero days and always uses the selected cohort.
    daily = {row['day']: row for row in sends.annotate(day=TruncDate('sent_at')).values('day').annotate(
        sent=Count('pk'), replied=Count('pk', filter=Q(replied=True)),
        opens=Count('pk', filter=Q(opened=True)), clicks=Count('pk', filter=Q(clicked=True))).order_by('day')}
    chart_start = start or (min(daily) if daily else today - timedelta(days=6))
    chart = []
    day = chart_start
    while day <= today:
        row = daily.get(day, {})
        chart.append({'label': day.isoformat(), 'sent': row.get('sent', 0), 'replied': row.get('replied', 0),
                      'opens': row.get('opens', 0), 'clicks': row.get('clicks', 0)})
        day += timedelta(days=1)
    variants = sends.values('variant_id', 'variant__label', 'variant__step_number', 'variant__track').annotate(
        sent=Count('pk'), replies=Count('pk', filter=Q(replied=True)),
        opens=Count('pk', filter=Q(opened=True)), bounces=Count('pk', filter=Q(bounced=True))).order_by('variant__step_number', 'variant__label')
    variant_rows = []
    for v in variants:
        v['reply_rate'] = round(v['replies'] / v['sent'] * 100, 1)
        variant_rows.append(v)
    pipeline_counts = {r['stage']: r['count'] for r in contacts.order_by().values('stage').annotate(count=Count('pk'))}
    pipeline = [{'key': key, 'label': label, 'count': pipeline_counts.get(key, 0)} for key, label, _ in STAGE_META]
    recent = sends.select_related('contact', 'variant', 'variant__campaign').order_by('-sent_at')[:12]
    return {'workspace': workspace, 'membership': membership, 'campaigns': campaigns,
        'selected_campaign': selected, 'campaign_key': str(selected.pk) if selected else 'all',
        'range_key': range_key, 'range_options': [('7d', '7 days'), ('30d', '30 days'), ('90d', '90 days'), ('all', 'All time')],
        'stats': stats, 'health': health, 'risks': risks, 'workspace_cap': workspace_cap,
        'daily_limit': daily_limit, 'effective_cap': effective_cap,
        'budget_left': min(max(0, effective_cap - stats['today']), warming.remaining_today(workspace)),
        'can_edit_limits': bool(membership and membership.role in ('owner', 'admin')) or is_master(request.user.email),
        'chart_data': chart, 'variant_rows': variant_rows, 'pipeline': pipeline, 'recent_sends': recent}
