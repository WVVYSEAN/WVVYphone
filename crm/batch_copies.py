"""
A copy of every email template a batch used, sent to a fixed reviewer.

Hard-coded on purpose, with no setting or UI: Andy reviews what Casa By Pend
actually sends. After each Casa batch he gets one copy of each distinct email
that went out in it — two templates across sixty recipients means two copies,
not sixty — with "[Test for Andy]" in the subject.

Each copy is merged with the details of one real recipient of that template (read,
never saved), so it reads exactly as a lead received it rather than with sample
values. It goes out through `_send_test_copy`, the same path as the test-send
button, so it writes no EmailThread or VariantSend (warming never counts it), is
tagged so the bounce webhook ignores it, and carries the inert test unsubscribe
link. It does not count toward the hourly test-send cap, which exists to stop
people mailing from the UI, not to ration a fixed daily copy.

Never raises: a copy that fails is logged, and the outreach run that called this
carries on.

To add or change a reviewer, edit RECIPIENTS. Keys are workspace pks, because a
workspace can be renamed.
"""

import logging

logger = logging.getLogger(__name__)

PREFIX = '[Test for Andy]'

RECIPIENTS = {
    2: ['andy@wvvystudio.com'],   # Casa By Pend
}


def send(workspace, since):
    """Copy each template sent in `workspace` since `since` to its reviewers.

    Returns how many copies went out.
    """
    from .models import CampaignActivityLog, HeatSettings, VariantSend
    from .views import _send_test_copy

    recipients = RECIPIENTS.get(workspace.pk)
    if not recipients:
        return 0

    try:
        # The first recipient of each template in this batch, in send order.
        first = {}
        for vs in (VariantSend.objects
                   .filter(workspace=workspace, sent_at__gte=since)
                   .select_related('variant__campaign', 'contact')
                   .order_by('sent_at')):
            first.setdefault(vs.variant_id, vs)
        if not first:
            return 0

        cfg = HeatSettings.get_for_workspace(workspace)
        if not cfg.resend_api_key:
            return 0

        ordered = sorted(first.values(),
                         key=lambda vs: (vs.variant.step_number, vs.variant.track, vs.variant.label))
        copies = 0
        for vs in ordered:
            for to in recipients:
                try:
                    _send_test_copy(workspace, cfg, vs.variant, to, workspace.owner,
                                    prefix=PREFIX, merge_from=vs.contact)
                    copies += 1
                    CampaignActivityLog.objects.create(
                        campaign=vs.variant.campaign, workspace=workspace,
                        event_type='batch_copy_sent',
                        detail=f'Batch copy of "{vs.variant.label}" sent to {to}',
                    )
                except Exception:
                    logger.exception('batch copy of variant %s to %s failed', vs.variant_id, to)
        return copies
    except Exception:
        logger.exception('batch copies for workspace %s could not be sent', workspace.pk)
        return 0
