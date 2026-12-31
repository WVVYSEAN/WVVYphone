"""
Campaign A/B testing utilities.

Functions:
  get_next_variant(campaign)          — round-robin variant selection
  get_variant_metrics(variant)        — aggregate send/open/reply/booking stats
  significance_badge(a, b, min)       — two-proportion z-test significance label
  evaluate_auto_winner(campaign)      — auto-pause losing variants when winner is clear
"""
import logging

from django.db.models import Count, Q
from django.utils import timezone

logger = logging.getLogger(__name__)


def get_next_variant(campaign):
    """
    Returns the active EmailVariant with the fewest sends (ties broken by
    creation order). Returns None if no active variants exist.
    """
    active = (
        campaign.variants
        .filter(status='active')
        .annotate(send_count=Count('sends'))
        .order_by('send_count', 'created_at')
    )
    return active.first()


def get_variant_metrics(variant):
    """Return a dict of aggregate metrics for one EmailVariant."""
    sends     = variant.sends.all()
    total     = sends.count()
    delivered = sends.filter(bounced=False).count()
    opens     = sends.filter(opened=True).count()
    replies   = sends.filter(replied=True).count()
    bookings  = sends.filter(booked=True).count()
    bounces   = sends.filter(bounced=True).count()
    unsubs    = sends.filter(unsubscribed=True).count()
    pos_replies = sends.filter(reply_was_positive=True).count()

    def pct(n, d):
        return round(n / d * 100, 1) if d > 0 else 0.0

    return {
        'sends':                total,
        'delivered':            delivered,
        'open_rate':            pct(opens,       delivered),
        'reply_rate':           pct(replies,     delivered),
        'booking_rate':         pct(bookings,    delivered),
        'bounce_rate':          pct(bounces,     total),
        'unsubscribe_rate':     pct(unsubs,      delivered),
        'positive_reply_rate':  pct(pos_replies, replies),
    }


def significance_badge(variant_a_metrics, variant_b_metrics, min_sends=100):
    """
    Compare reply rates between two variants via two-proportion z-test.
    Returns: 'needs_data' | 'trending' | 'significant'
    """
    try:
        from scipy import stats
    except ImportError:
        logger.warning('scipy not installed — significance_badge returning needs_data')
        return 'needs_data'

    a_sends = variant_a_metrics['delivered']
    b_sends = variant_b_metrics['delivered']

    if a_sends < min_sends or b_sends < min_sends:
        return 'needs_data'

    a_replies = round(variant_a_metrics['reply_rate'] / 100 * a_sends)
    b_replies = round(variant_b_metrics['reply_rate'] / 100 * b_sends)

    # Avoid divide-by-zero if both have 0 replies
    if a_replies + b_replies == 0:
        return 'needs_data'

    try:
        _, p_value = stats.proportions_ztest(
            [a_replies, b_replies],
            [a_sends,   b_sends],
        )
    except Exception:
        return 'needs_data'

    return 'significant' if p_value <= 0.05 else 'trending'


def evaluate_auto_winner(campaign):
    """
    If auto-winner is enabled and all active variants have enough sends,
    pause the losers and declare a winner. No-ops silently on any error.
    """
    from .models import CampaignActivityLog

    if not campaign.auto_winner_enabled:
        return

    active_variants = list(campaign.variants.filter(status='active'))
    if len(active_variants) < 2:
        return

    metrics = [(v, get_variant_metrics(v)) for v in active_variants]

    if any(m['delivered'] < campaign.auto_winner_min_sends for _, m in metrics):
        return

    metrics.sort(key=lambda x: x[1]['reply_rate'], reverse=True)
    best_variant, best_metrics = metrics[0]
    _, worst_metrics = metrics[-1]

    gap = best_metrics['reply_rate'] - worst_metrics['reply_rate']
    if gap < campaign.auto_winner_min_gap:
        return

    badge = significance_badge(best_metrics, worst_metrics, campaign.auto_winner_min_sends)
    if badge != 'significant':
        return

    for variant, m in metrics[1:]:
        if variant.status == 'active':
            variant.status = 'paused'
            variant.save(update_fields=['status'])
            CampaignActivityLog.objects.create(
                campaign=campaign,
                workspace=campaign.workspace,
                event_type='variant_auto_paused',
                detail=f'Variant "{variant.label}" auto-paused. Reply rate: {m["reply_rate"]}%',
            )

    best_variant.is_winner = True
    best_variant.save(update_fields=['is_winner'])

    campaign.drift_winner_variant = best_variant
    campaign.save(update_fields=['drift_winner_variant'])

    CampaignActivityLog.objects.create(
        campaign=campaign,
        workspace=campaign.workspace,
        event_type='auto_winner_declared',
        detail=(
            f'Variant "{best_variant.label}" declared winner. '
            f'Reply rate: {best_metrics["reply_rate"]}% (gap: {gap:.1f}pp)'
        ),
    )
