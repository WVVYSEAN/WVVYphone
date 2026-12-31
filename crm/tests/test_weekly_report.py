"""
Tests for the weekly sending report.

The outlook is the part worth guarding. It re-asks the questions `warming.evaluate`
asks, and a report that says "advancing" on Friday when Monday's run holds teaches
admins to stop reading it.
"""
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from crm import warming, weekly_report
from crm.models import (
    WARMING_DAYS_PER_STAGE,
    EmailThread,
    VariantSend,
    WarmingPlan,
    WorkspaceMembership,
)
from crm.tests.test_warming import _campaign, _contacts, _plan, _sends, _workspace

COMMAND = 'crm.management.commands.send_weekly_report'


class BuildTests(TestCase):
    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace()
        self.campaign, self.variant = _campaign(self.ws)
        self.today = timezone.localdate()

    def test_rates_cover_the_week(self):
        contacts = _contacts(self.ws, 100)
        _sends(self.ws, self.variant, contacts, on=self.today - timedelta(days=1))
        VariantSend.objects.filter(contact__in=contacts[:30]).update(opened=True)
        now = timezone.now()
        contacts[0].email_bounced, contacts[0].email_bounced_at = True, now
        contacts[0].save()
        contacts[1].complained, contacts[1].complained_at = True, now
        contacts[1].unsubscribed, contacts[1].unsubscribed_at = True, now
        contacts[1].save()
        contacts[2].unsubscribed, contacts[2].unsubscribed_at = True, now
        contacts[2].save()

        r = weekly_report.build(self.ws, today=self.today)

        self.assertEqual(r['campaign_sent'], 100)
        self.assertAlmostEqual(r['open_rate'], 0.30)
        self.assertAlmostEqual(r['bounce_rate'], 0.01)
        self.assertAlmostEqual(r['complaint_rate'], 0.01)
        # The complainer is not counted as an opt-out as well.
        self.assertAlmostEqual(r['unsubscribe_rate'], 0.01)

    def test_sends_before_the_week_are_excluded(self):
        _sends(self.ws, self.variant, _contacts(self.ws, 10, 'old'),
               on=self.today - timedelta(days=8))
        _sends(self.ws, self.variant, _contacts(self.ws, 4, 'new'),
               on=self.today - timedelta(days=6))

        self.assertEqual(weekly_report.build(self.ws, today=self.today)['campaign_sent'], 4)

    def test_total_includes_non_campaign_mail(self):
        contact = _contacts(self.ws, 1)[0]
        EmailThread.objects.create(contact=contact, direction='outbound',
                                   subject='Re: hi', body='ok')

        r = weekly_report.build(self.ws, today=self.today)
        self.assertEqual(r['total_sent'], 1)
        self.assertEqual(r['campaign_sent'], 0)
        self.assertIn('Other emails:    1', weekly_report.render(r)[1])

    def test_no_sends_does_not_divide_by_zero(self):
        r = weekly_report.build(self.ws, today=self.today)
        self.assertEqual(r['open_rate'], 0.0)
        self.assertIn('0.00%', weekly_report.render(r)[1])


class OutlookTests(TestCase):
    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace(cap=25)
        self.campaign, self.variant = _campaign(self.ws)
        self.today = timezone.localdate()

    def _week_of_sends(self, days, per_day=2):
        for d in range(days):
            _sends(self.ws, self.variant, _contacts(self.ws, per_day, f'd{d}-'),
                   on=self.today - timedelta(days=d))

    def test_no_plan_reports_the_settings_cap(self):
        o = weekly_report.outlook(self.ws)
        self.assertEqual(o['call'], weekly_report.NOT_WARMING)
        self.assertEqual(o['cap'], 25)

    def test_clean_full_week_advances(self):
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10))
        self._week_of_sends(WARMING_DAYS_PER_STAGE)

        o = weekly_report.outlook(self.ws)
        self.assertEqual(o['call'], weekly_report.ADVANCING)
        self.assertEqual((o['cap'], o['next_cap']), (40, 60))

    def test_short_week_holds_and_says_how_many_days_remain(self):
        _plan(self.ws, stage_started_on=self.today - timedelta(days=3))
        self._week_of_sends(3)

        o = weekly_report.outlook(self.ws)
        self.assertEqual(o['call'], weekly_report.HOLDING)
        self.assertIn(f'3 of {WARMING_DAYS_PER_STAGE}', o['reason'])
        self.assertIn('60 a day', o['reason'])

    def test_complaints_hold(self):
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10))
        self._week_of_sends(WARMING_DAYS_PER_STAGE)
        for c in VariantSend.objects.filter(workspace=self.ws)[:2]:
            c.contact.complained, c.contact.complained_at = True, timezone.now()
            c.contact.save()

        self.assertEqual(weekly_report.outlook(self.ws)['call'], weekly_report.HOLDING)

    def test_top_of_ladder_is_full_volume(self):
        _plan(self.ws, stage=7, stage_started_on=self.today - timedelta(days=10))
        self._week_of_sends(WARMING_DAYS_PER_STAGE)

        self.assertEqual(weekly_report.outlook(self.ws)['call'], weekly_report.FULL_VOLUME)

    def test_outlook_never_moves_the_plan(self):
        plan = _plan(self.ws, stage_started_on=self.today - timedelta(days=10))
        self._week_of_sends(WARMING_DAYS_PER_STAGE)

        weekly_report.outlook(self.ws)

        plan.refresh_from_db()
        self.assertEqual(plan.stage, 0)
        self.assertIsNone(plan.last_evaluated_on)

    def test_outlook_agrees_with_evaluate(self):
        """The forecast is only worth sending if Monday's run does the same thing."""
        plan = _plan(self.ws, stage_started_on=self.today - timedelta(days=10))
        self._week_of_sends(WARMING_DAYS_PER_STAGE)

        o = weekly_report.outlook(self.ws)
        warming.evaluate(self.ws, today=self.today)

        plan.refresh_from_db()
        self.assertEqual(plan.current_cap(), o['next_cap'])


@override_settings(WEEKLY_REPORT_EXCLUDE=[])
class RecipientTests(TestCase):
    def test_every_member_whatever_their_role(self):
        ws, owner, _ = _workspace()
        admin = User.objects.create_user('a', 'Admin@Example.com', 'pw')
        member = User.objects.create_user('m', 'member@example.com', 'pw')
        WorkspaceMembership.objects.create(workspace=ws, user=admin, role='admin')
        WorkspaceMembership.objects.create(workspace=ws, user=member, role='member')

        self.assertEqual(sorted(e.lower() for e in weekly_report.recipients(ws)),
                         ['admin@example.com', 'member@example.com', 'warm@example.com'])

    def test_excluded_addresses_are_left_out(self):
        ws, owner, _ = _workspace()
        cole = User.objects.create_user('c', 'Cole@Example.com', 'pw')
        WorkspaceMembership.objects.create(workspace=ws, user=cole, role='member')

        with self.settings(WEEKLY_REPORT_EXCLUDE=['cole@example.com']):
            self.assertEqual(weekly_report.recipients(ws), ['warm@example.com'])


@override_settings(AUTH_RESEND_API_KEY='re_system', AUTH_FROM_EMAIL='R <login@wvvy.pro>')
class CommandTests(TestCase):
    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace()
        self.campaign, self.variant = _campaign(self.ws)
        _sends(self.ws, self.variant, _contacts(self.ws, 3),
               on=timezone.localdate() - timedelta(days=1))

    def _run(self, at, *args):
        out = StringIO()
        with patch(f'{COMMAND}.datetime') as dt, \
                patch('crm.services.resend.send') as send:
            dt.now.return_value = at
            call_command('send_weekly_report', *args, stdout=out, stderr=StringIO())
        return send, out.getvalue()

    def _chicago(self, *args):
        from crm.management.commands.send_weekly_report import REPORT_TZ
        return datetime(*args, tzinfo=REPORT_TZ)

    def test_sends_friday_at_six_central(self):
        send, _ = self._run(self._chicago(2026, 10, 23, 18, 0))

        send.assert_called_once()
        kwargs = send.call_args.kwargs
        self.assertEqual(send.call_args.args[0], 're_system')
        self.assertEqual(kwargs['to'], ['warm@example.com'])
        self.assertIn('Emails sent:       3', kwargs['text'])
        self.assertEqual(kwargs['custom_variables'], {'model_type': 'weekly_report'})

    def test_the_other_cron_firings_do_nothing(self):
        # 23:00 UTC in winter is 17:00 Central; 00:00 UTC Friday is Thursday evening.
        for at in (self._chicago(2026, 12, 4, 17, 0), self._chicago(2026, 10, 22, 19, 0)):
            send, out = self._run(at)
            send.assert_not_called()
            self.assertIn('skipping', out)

    def test_dry_run_sends_nothing(self):
        send, out = self._run(self._chicago(2026, 10, 20, 9, 0), '--dry-run')
        send.assert_not_called()
        self.assertIn('Weekly sending report', out)

    def test_to_sends_now_to_that_address_only(self):
        send, _ = self._run(self._chicago(2026, 10, 20, 9, 0), '--to', 'me@example.com')

        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs['to'], ['me@example.com'])
        self.assertTrue(send.call_args.kwargs['subject'].startswith('[Test] '))

    def test_idle_workspace_without_warming_is_skipped(self):
        VariantSend.objects.all().delete()
        send, _ = self._run(self._chicago(2026, 10, 23, 18, 0))
        send.assert_not_called()

    def test_idle_warming_workspace_is_still_reported(self):
        """A warming domain that sent nothing all week is the thing to hear about."""
        VariantSend.objects.all().delete()
        WarmingPlan.objects.create(workspace=self.ws, enabled=True,
                                   stage_started_on=timezone.localdate())
        send, _ = self._run(self._chicago(2026, 10, 23, 18, 0))
        send.assert_called_once()


class WebhookTests(TestCase):
    def test_report_bounce_never_matches_a_contact(self):
        from crm.views import _contacts_for_event

        ws, _, _ = _workspace()
        _contacts(ws, 1)  # c-0@example.com
        data = {'to': ['c-0@example.com'],
                'tags': [{'name': 'model_type', 'value': 'weekly_report'}]}
        self.assertEqual(_contacts_for_event(data), [])
