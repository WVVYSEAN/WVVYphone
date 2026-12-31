"""
Tests for the per-batch template copies sent to a reviewer.
Run with: python manage.py test crm.tests.test_batch_copies
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from crm import batch_copies
from crm.models import (Campaign, CampaignActivityLog, Contact, EmailThread, EmailVariant,
                        HeatSettings, VariantSend, Workspace, WorkspaceMembership)

User = get_user_model()


@override_settings(BASE_URL='https://wvvy.pro')
class BatchCopyTests(TestCase):

    def setUp(self):
        self.owner = User.objects.create_user(username='nick', email='nick@pend.com', password='x')
        self.ws = Workspace.objects.create(name='Casa By Pend', owner=self.owner)
        WorkspaceMembership.objects.create(workspace=self.ws, user=self.owner, role='owner')
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.resend_api_key = 're_casa'
        cfg.from_email = 'Nicholas D <Nicholas.D@e.pendholdings.com>'
        cfg.save()
        self.campaign = Campaign.objects.create(workspace=self.ws, name='The letters', status='active')
        self.a = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='Letter A', status='active',
            subject_line='A note for {{first_name}}', body='Hi {{first_name}} at {{company}}',
            step_number=1, track='a')
        self.b = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='Letter B', status='active',
            subject_line='Another note for {{first_name}}', body='Hello {{first_name}}',
            step_number=1, track='b')
        self.recipients = patch.dict(batch_copies.RECIPIENTS, {self.ws.pk: ['andy@wvvystudio.com']})
        self.recipients.start()
        self.addCleanup(self.recipients.stop)

    def _batch(self, n=60, ago=None):
        """n sends alternating between the two templates."""
        for i in range(n):
            contact = Contact.objects.create(workspace=self.ws, name=f'Lead{i} Person',
                                             email=f'lead{i}@example.com', company=f'Co{i}')
            vs = VariantSend.objects.create(workspace=self.ws, variant=self.a if i % 2 == 0 else self.b,
                                            contact=contact, subject_line_used='x',
                                            open_tracking_token=f'tok{i}-{n}-{ago}')
            if ago is not None:
                VariantSend.objects.filter(pk=vs.pk).update(sent_at=timezone.now() - ago)

    def test_sixty_sends_of_two_templates_make_two_copies(self):
        since = timezone.now() - timedelta(seconds=1)
        self._batch(60)
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            copies = batch_copies.send(self.ws, since=since)

        self.assertEqual(copies, 2)
        subjects = [c.kwargs['subject'] for c in send.call_args_list]
        self.assertEqual(subjects, ['[Test for Andy] A note for Lead0',
                                    '[Test for Andy] Another note for Lead1'])
        for call in send.call_args_list:
            self.assertEqual(call.kwargs['to'], ['andy@wvvystudio.com'])
            self.assertEqual(call.args[0], 're_casa')
            self.assertEqual(call.kwargs['from_addr'], 'Nicholas D <Nicholas.D@e.pendholdings.com>')
            self.assertEqual(call.kwargs['custom_variables']['model_type'], 'test_send')
        # Merged with a real recipient, exactly as they received it.
        self.assertIn('Hi Lead0 at Co0', send.call_args_list[0].kwargs['text'])

    def test_copies_leave_nothing_warming_counts_and_change_no_contact(self):
        since = timezone.now() - timedelta(seconds=1)
        self._batch(4)
        before_sends = VariantSend.objects.count()
        with patch('crm.services.resend.send', return_value={'id': 'x'}):
            batch_copies.send(self.ws, since=since)
        self.assertEqual(VariantSend.objects.count(), before_sends)
        self.assertEqual(EmailThread.objects.count(), 0)
        self.assertFalse(Contact.objects.filter(unsubscribe_token__gt='').exists())
        self.assertEqual(CampaignActivityLog.objects.filter(event_type='batch_copy_sent').count(), 2)
        # They are not test-button sends, so they do not eat the hourly test cap.
        self.assertFalse(CampaignActivityLog.objects.filter(event_type='test_sent').exists())

    def test_only_templates_from_this_batch_are_copied(self):
        self._batch(2, ago=timedelta(days=1))          # yesterday: both templates
        since = timezone.now() - timedelta(seconds=1)
        contact = Contact.objects.create(workspace=self.ws, name='Today Lead', email='t@example.com')
        VariantSend.objects.create(workspace=self.ws, variant=self.b, contact=contact,
                                   subject_line_used='x', open_tracking_token='today')
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            self.assertEqual(batch_copies.send(self.ws, since=since), 1)
        self.assertEqual(send.call_args.kwargs['subject'], '[Test for Andy] Another note for Today')

    def test_other_workspaces_get_no_copies(self):
        other_owner = User.objects.create_user(username='w', email='w@wvvy.pro', password='x')
        other = Workspace.objects.create(name='WVVYReach', owner=other_owner)
        with patch('crm.services.resend.send') as send:
            self.assertEqual(batch_copies.send(other, since=timezone.now() - timedelta(days=1)), 0)
        send.assert_not_called()

    def test_casa_is_the_hard_coded_workspace(self):
        self.recipients.stop()
        self.assertEqual(batch_copies.RECIPIENTS, {2: ['andy@wvvystudio.com']})
        self.recipients.start()

    def test_a_failing_copy_never_raises(self):
        since = timezone.now() - timedelta(seconds=1)
        self._batch(2)
        with patch('crm.services.resend.send', side_effect=RuntimeError('resend down')):
            self.assertEqual(batch_copies.send(self.ws, since=since), 0)

    def test_run_outreach_sends_the_copies_after_the_batch(self):
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.cold_lead_emails_per_day = 10
        cfg.save()
        for i in range(4):
            Contact.objects.create(workspace=self.ws, name=f'Hop{i} Lead', email=f'hop{i}@example.com',
                                   stage='hopper', sequence_started=True, assigned_campaign=self.campaign)
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send, \
             patch('crm.batch_report.send', return_value=0):
            call_command('run_outreach', '--force', verbosity=0)
        to_andy = [c for c in send.call_args_list if c.kwargs['to'] == ['andy@wvvystudio.com']]
        self.assertEqual(len(send.call_args_list) - len(to_andy), 4)   # the real batch
        self.assertEqual(len(to_andy), 2)                               # one per template
        self.assertTrue(all(c.kwargs['subject'].startswith('[Test for Andy] ') for c in to_andy))
