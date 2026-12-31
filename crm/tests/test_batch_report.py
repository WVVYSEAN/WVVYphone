"""
Tests for the report admins get after each outreach batch.
Run with: python manage.py test crm.tests.test_batch_report
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from crm import batch_report
from crm.models import (Campaign, Contact, EmailThread, EmailVariant, HeatSettings,
                        VariantSend, Workspace, WorkspaceMembership)

User = get_user_model()


@override_settings(AUTH_RESEND_API_KEY='re_sys', AUTH_FROM_EMAIL='WVVYReach <login@wvvy.pro>',
                   BASE_URL='https://wvvy.pro')
class BatchReportTests(TestCase):

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', email='owner@casa.com', password='x')
        self.ws = Workspace.objects.create(name='Casa By Pend', owner=self.owner)
        WorkspaceMembership.objects.create(workspace=self.ws, user=self.owner, role='owner')
        for name, role in (('admin', 'admin'), ('member', 'member')):
            user = User.objects.create_user(username=name, email=f'{name}@casa.com', password='x')
            WorkspaceMembership.objects.create(workspace=self.ws, user=user, role=role)
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Casa Series')
        self.variant = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='A', subject_line='Hi', body='Hi',
            status='active')

    def _send_row(self, i, days_ago=0, bounced_hours_ago=None):
        contact = Contact.objects.create(workspace=self.ws, name=f'C{i}', email=f'c{i}@example.com')
        vs = VariantSend.objects.create(workspace=self.ws, variant=self.variant, contact=contact,
                                        subject_line_used='Hi', open_tracking_token=f't{i}')
        VariantSend.objects.filter(pk=vs.pk).update(sent_at=timezone.now() - timedelta(days=days_ago))
        if bounced_hours_ago is not None:
            Contact.objects.filter(pk=contact.pk).update(
                email_bounced=True,
                email_bounced_at=timezone.now() - timedelta(hours=bounced_hours_ago))
        return contact

    def test_rows_carry_the_campaign_day_sends_and_bounces(self):
        self._send_row(1, days_ago=4, bounced_hours_ago=90)   # day 1, old bounce
        self._send_row(2, days_ago=1, bounced_hours_ago=2)    # yesterday, bounced today
        self._send_row(3)
        self._send_row(4)

        [row] = batch_report.campaign_rows(self.ws)
        self.assertEqual(row['campaign'], 'Casa Series')
        self.assertEqual(row['day'], 5)
        self.assertEqual(row['sent_today'], 2)
        self.assertEqual(row['sent_total'], 4)
        self.assertEqual(row['bounces_24h'], 1)
        self.assertEqual(row['bounces_total'], 2)

    def test_only_owners_and_admins_receive_it_one_message_each(self):
        self._send_row(1)
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            reached = batch_report.send(self.ws, sent=1, failed=0)
        self.assertEqual(reached, 2)
        self.assertEqual(sorted(c.kwargs['to'][0] for c in send.call_args_list),
                         ['admin@casa.com', 'owner@casa.com'])
        kwargs = send.call_args.kwargs
        self.assertEqual(send.call_args.args[0], 're_sys')     # the system key, not the client's
        self.assertEqual(kwargs['from_addr'], 'WVVYReach <login@wvvy.pro>')
        self.assertIn('Day 1', kwargs['subject'])
        self.assertIn('Casa Series — Day 1: 1 sent today', kwargs['text'])
        self.assertEqual(kwargs['custom_variables'], {'model_type': 'batch_report'})

    def test_a_batch_that_sent_nothing_but_failed_is_flagged(self):
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            batch_report.send(self.ws, sent=0, failed=60,
                              error='Resend HTTP 403: not authorized to send from wvvystudio.com')
        kwargs = send.call_args.kwargs
        self.assertIn('sent nothing', kwargs['subject'])
        self.assertIn('60 failed', kwargs['subject'])
        self.assertIn('Sending is failing: Resend HTTP 403', kwargs['text'])

    def test_an_empty_batch_sends_no_report(self):
        with patch('crm.services.resend.send') as send:
            self.assertEqual(batch_report.send(self.ws, sent=0, failed=0), 0)
        send.assert_not_called()

    def test_the_report_never_counts_toward_warming(self):
        self._send_row(1)
        before = EmailThread.objects.count()
        with patch('crm.services.resend.send', return_value={'id': 'x'}):
            batch_report.send(self.ws, sent=1, failed=0)
        self.assertEqual(EmailThread.objects.count(), before)

    def test_a_failing_report_never_raises(self):
        self._send_row(1)
        with patch('crm.services.resend.send', side_effect=RuntimeError('resend down')):
            self.assertEqual(batch_report.send(self.ws, sent=1, failed=0), 0)
        with patch('crm.batch_report.compose', side_effect=RuntimeError('bad data')):
            self.assertEqual(batch_report.send(self.ws, sent=1, failed=0), 0)

    def test_campaign_names_are_escaped_in_the_html(self):
        self.campaign.name = '<b>Casa</b>'
        self.campaign.save()
        self._send_row(1)
        _, html_body, _ = batch_report.compose(self.ws, sent=1, failed=0)
        self.assertIn('&lt;b&gt;Casa&lt;/b&gt;', html_body)

    def test_a_bounce_on_a_report_is_ignored_by_the_webhook(self):
        admin_as_contact = Contact.objects.create(workspace=self.ws, name='Admin',
                                                  email='admin@casa.com')
        event = {'type': 'email.bounced', 'data': {
            'email_id': 'x', 'to': ['admin@casa.com'], 'bounce': {'type': 'Permanent'},
            'tags': {'model_type': 'batch_report'}}}
        self.client.post('/api/webhook/resend/', json.dumps(event), content_type='application/json')
        admin_as_contact.refresh_from_db()
        self.assertFalse(admin_as_contact.email_bounced)

    def test_run_outreach_sends_the_report_after_a_batch(self):
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.resend_api_key = 're_client'
        cfg.from_email = 'hello@casa.com'
        cfg.cold_lead_emails_per_day = 5
        cfg.save()
        Contact.objects.create(workspace=self.ws, name='Lead', email='lead@example.com',
                               stage='hopper', sequence_started=True,
                               assigned_campaign=self.campaign)
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send,              patch('crm.batch_copies.send', return_value=0):
            call_command('run_outreach', '--force', verbosity=0)
        keys = [c.args[0] for c in send.call_args_list]
        self.assertEqual(keys.count('re_client'), 1)   # the outreach email
        self.assertEqual(keys.count('re_sys'), 2)      # a report to owner and admin
        report = [c for c in send.call_args_list if c.args[0] == 're_sys'][0].kwargs
        self.assertIn('Casa By Pend: Day 1 — 1 sent', report['subject'])
