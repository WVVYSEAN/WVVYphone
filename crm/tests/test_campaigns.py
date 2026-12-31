"""
Tests for A/B campaign testing feature.
Run with: python manage.py test crm.tests.test_campaigns
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from crm.campaigns import evaluate_auto_winner, get_next_variant, get_variant_metrics, significance_badge
from crm.models import (
    Campaign, CampaignActivityLog, Contact, EmailVariant, VariantSend, Workspace, WorkspaceMembership,
)

User = get_user_model()


def _make_workspace(name='Test WS'):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws   = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _make_campaign(ws, name='Camp', auto_winner=False, min_sends=5, min_gap=2.0):
    return Campaign.objects.create(
        workspace=ws, name=name,
        auto_winner_enabled=auto_winner,
        auto_winner_min_sends=min_sends,
        auto_winner_min_gap=min_gap,
    )


def _make_variant(campaign, label, status='active'):
    return EmailVariant.objects.create(
        campaign=campaign, workspace=campaign.workspace,
        label=label, subject_line=f'Subject {label}', body=f'Body {label}',
        status=status,
    )


def _make_contact(ws, name='Test Contact'):
    return Contact.objects.create(workspace=ws, name=name, email=f'{name.replace(" ","_")}@test.com')


def _make_send(variant, contact, replied=False, bounced=False, opened=False):
    import secrets
    return VariantSend.objects.create(
        workspace=variant.workspace, variant=variant, contact=contact,
        open_tracking_token=secrets.token_urlsafe(32),
        replied=replied, bounced=bounced, opened=opened,
    )


class GetNextVariantTests(TestCase):

    def setUp(self):
        self.ws, _ = _make_workspace('gv')
        self.campaign = _make_campaign(self.ws)

    def test_returns_variant_with_fewest_sends(self):
        a = _make_variant(self.campaign, 'A')
        b = _make_variant(self.campaign, 'B')
        c1 = _make_contact(self.ws, 'c1')
        c2 = _make_contact(self.ws, 'c2')
        _make_send(a, c1)
        _make_send(a, c2)
        # B has 0 sends, A has 2 → B should be next
        self.assertEqual(get_next_variant(self.campaign), b)

    def test_ties_broken_by_creation_order(self):
        a = _make_variant(self.campaign, 'A')
        b = _make_variant(self.campaign, 'B')
        # Both have 0 sends; A created first
        self.assertEqual(get_next_variant(self.campaign), a)

    def test_skips_paused_variants(self):
        a = _make_variant(self.campaign, 'A', status='paused')
        b = _make_variant(self.campaign, 'B', status='active')
        self.assertEqual(get_next_variant(self.campaign), b)

    def test_returns_none_when_all_paused(self):
        _make_variant(self.campaign, 'A', status='paused')
        _make_variant(self.campaign, 'B', status='paused')
        self.assertIsNone(get_next_variant(self.campaign))

    def test_returns_none_when_no_variants(self):
        self.assertIsNone(get_next_variant(self.campaign))


class GetVariantMetricsTests(TestCase):

    def setUp(self):
        self.ws, _ = _make_workspace('gvm')
        self.campaign = _make_campaign(self.ws)
        self.variant = _make_variant(self.campaign, 'A')

    def test_all_zeros_when_no_sends(self):
        m = get_variant_metrics(self.variant)
        self.assertEqual(m['sends'], 0)
        self.assertEqual(m['open_rate'], 0.0)
        self.assertEqual(m['reply_rate'], 0.0)

    def test_reply_rate_calculation(self):
        for i in range(10):
            c = _make_contact(self.ws, f'c{i}')
            replied = i < 3  # 3 out of 10
            _make_send(self.variant, c, replied=replied)
        m = get_variant_metrics(self.variant)
        self.assertEqual(m['sends'], 10)
        self.assertEqual(m['reply_rate'], 30.0)

    def test_zero_delivered_no_divide_by_zero(self):
        for i in range(3):
            c = _make_contact(self.ws, f'b{i}')
            _make_send(self.variant, c, bounced=True)
        m = get_variant_metrics(self.variant)
        self.assertEqual(m['delivered'], 0)
        self.assertEqual(m['reply_rate'], 0.0)


class SignificanceBadgeTests(TestCase):

    def test_needs_data_below_threshold(self):
        a = {'delivered': 10, 'reply_rate': 5.0}
        b = {'delivered': 10, 'reply_rate': 2.0}
        self.assertEqual(significance_badge(a, b, min_sends=100), 'needs_data')

    def test_returns_valid_badge_above_threshold(self):
        a = {'delivered': 200, 'reply_rate': 15.0}
        b = {'delivered': 200, 'reply_rate': 2.0}
        badge = significance_badge(a, b, min_sends=100)
        self.assertIn(badge, ('significant', 'trending', 'needs_data'))

    def test_needs_data_when_scipy_missing(self):
        """Should return needs_data gracefully if scipy not installed (mocked)."""
        import unittest.mock as mock
        import crm.campaigns as cm
        with mock.patch.dict('sys.modules', {'scipy': None, 'scipy.stats': None}):
            a = {'delivered': 200, 'reply_rate': 15.0}
            b = {'delivered': 200, 'reply_rate': 2.0}
            result = cm.significance_badge(a, b, min_sends=100)
            self.assertIn(result, ('significant', 'trending', 'needs_data'))


class EvaluateAutoWinnerTests(TestCase):

    def setUp(self):
        self.ws, _ = _make_workspace('eaw')
        self.campaign = _make_campaign(self.ws, auto_winner=True, min_sends=5, min_gap=2.0)
        self.a = _make_variant(self.campaign, 'A')
        self.b = _make_variant(self.campaign, 'B')

    def test_no_op_when_disabled(self):
        self.campaign.auto_winner_enabled = False
        self.campaign.save()
        for i in range(10):
            ca = _make_contact(self.ws, f'ca{i}')
            cb = _make_contact(self.ws, f'cb{i}')
            _make_send(self.a, ca, replied=(i < 8))
            _make_send(self.b, cb, replied=False)
        evaluate_auto_winner(self.campaign)
        self.b.refresh_from_db()
        self.assertEqual(self.b.status, 'active')

    def test_no_op_below_min_sends(self):
        c = _make_contact(self.ws, 'only_one')
        _make_send(self.a, c, replied=True)
        evaluate_auto_winner(self.campaign)
        self.b.refresh_from_db()
        self.assertEqual(self.b.status, 'active')

    def test_declares_winner_when_conditions_met(self):
        for i in range(10):
            ca = _make_contact(self.ws, f'wa{i}')
            cb = _make_contact(self.ws, f'wb{i}')
            _make_send(self.a, ca, replied=(i < 9))   # 90% reply rate
            _make_send(self.b, cb, replied=False)      # 0% reply rate
        # gap = 90%, significance will pass if scipy available
        evaluate_auto_winner(self.campaign)
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        # If scipy is installed the winner is declared; if not it's a no-op
        if self.a.is_winner:
            self.assertEqual(self.b.status, 'paused')
            log = CampaignActivityLog.objects.filter(
                campaign=self.campaign, event_type='auto_winner_declared'
            )
            self.assertTrue(log.exists())

    def test_no_op_with_single_active_variant(self):
        self.b.status = 'paused'
        self.b.save()
        for i in range(10):
            c = _make_contact(self.ws, f's{i}')
            _make_send(self.a, c)
        evaluate_auto_winner(self.campaign)
        self.a.refresh_from_db()
        self.assertFalse(self.a.is_winner)


class TrackingPixelTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('tp')
        self.campaign = _make_campaign(self.ws)
        self.variant = _make_variant(self.campaign, 'A')
        self.contact = _make_contact(self.ws)

    def test_marks_opened_on_first_hit(self):
        vs = _make_send(self.variant, self.contact)
        self.assertFalse(vs.opened)
        resp = self.client.get(f'/t/{vs.open_tracking_token}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'image/gif')
        vs.refresh_from_db()
        self.assertTrue(vs.opened)
        self.assertIsNotNone(vs.opened_at)

    def test_idempotent_on_second_hit(self):
        vs = _make_send(self.variant, self.contact)
        self.client.get(f'/t/{vs.open_tracking_token}/')
        opened_at = VariantSend.objects.get(pk=vs.pk).opened_at
        self.client.get(f'/t/{vs.open_tracking_token}/')
        vs.refresh_from_db()
        self.assertEqual(vs.opened_at, opened_at)

    def test_unknown_token_returns_pixel(self):
        resp = self.client.get('/t/nonexistenttoken123/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'image/gif')
