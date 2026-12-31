"""
Tests for sending a single test of a campaign email outside the warming ramp.
Run with: python manage.py test crm.tests.test_campaign_test_send
"""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from crm import warming
from crm.models import (
    Campaign, CampaignActivityLog, Contact, EmailThread, EmailVariant, HeatSettings,
    VariantSend, Workspace, WorkspaceMembership,
)

User = get_user_model()


def _workspace(name):
    user = User.objects.create_user(username=f'{name}-user', email=f'{name}@example.com',
                                    password='pw')
    workspace = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=workspace, user=user, role='owner')
    cfg = HeatSettings.get_for_workspace(workspace)
    cfg.resend_api_key = 're_test'
    cfg.from_email = 'hello@wvvy.pro'
    cfg.save()
    return workspace, user


@override_settings(BASE_URL='https://wvvy.pro')
class CampaignTestSendTests(TestCase):

    def setUp(self):
        self.workspace, self.user = _workspace('testsend')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()
        self.campaign = Campaign.objects.create(workspace=self.workspace, name='Glow Up')
        self.variant = EmailVariant.objects.create(
            workspace=self.workspace, campaign=self.campaign, label='Glow up letter',
            subject_line='Hi {{first_name}}, a glow-up for {{company}}',
            body='Hello {{first_name}}. Unsubscribe: {{unsubscribe_url}}',
            body_html='<html><body><p>Hi {{first_name}}</p>'
                      '<a href="{{unsubscribe_url}}">Unsubscribe</a></body></html>',
            status='paused',
        )

    def _send(self, email='me@example.com', variant=None, campaign=None):
        campaign = campaign or self.campaign
        return self.client.post(
            f'/api/campaigns/{campaign.pk}/send-test/',
            json.dumps({'email': email, 'variant_id': (variant or self.variant).pk}),
            content_type='application/json',
        )

    def test_a_paused_email_is_sent_with_sample_values_and_a_test_subject(self):
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            response = self._send()

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['personalised_from'], 'sample')
        kwargs = send.call_args.kwargs
        self.assertEqual(kwargs['to'], ['me@example.com'])
        self.assertEqual(kwargs['subject'], '[Test] Hi Alex, a glow-up for Sample Company')
        self.assertIn('<p>Hi Alex</p>', kwargs['html'])
        self.assertIn('https://wvvy.pro/u/test-send/', kwargs['html'])
        self.assertIn('https://wvvy.pro/u/test-send/', kwargs['text'])
        self.assertNotIn('{{', kwargs['html'] + kwargs['text'] + kwargs['subject'])
        self.assertEqual(kwargs['custom_variables']['model_type'], 'test_send')

    def test_a_test_send_leaves_nothing_the_warming_ramp_counts(self):
        with patch('crm.services.resend.send', return_value={'id': 'x'}):
            self._send()

        self.assertEqual(warming.sent_today(self.workspace), 0)
        self.assertEqual(EmailThread.objects.count(), 0)
        self.assertEqual(VariantSend.objects.count(), 0)
        self.assertEqual(Contact.objects.count(), 0)
        log = CampaignActivityLog.objects.get(campaign=self.campaign, event_type='test_sent')
        self.assertIn('me@example.com', log.detail)

    def test_an_existing_contact_personalises_the_test_without_being_changed(self):
        contact = Contact.objects.create(workspace=self.workspace, name='Dana Reed',
                                         email='dana@example.com', company='Reed & Co')
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            response = self._send(email='Dana@Example.com')

        self.assertEqual(response.json()['personalised_from'], 'contact')
        self.assertEqual(send.call_args.kwargs['subject'], '[Test] Hi Dana, a glow-up for Reed & Co')
        contact.refresh_from_db()
        # Minting a real opt-out token for a test would be a write to the contact.
        self.assertFalse(contact.unsubscribe_token)
        self.assertIsNone(contact.campaign_id)

    def test_a_suppressed_address_is_not_mailed_even_as_a_test(self):
        Contact.objects.create(workspace=self.workspace, name='Gone', email='gone@example.com',
                               unsubscribed=True)
        with patch('crm.services.resend.send') as send:
            response = self._send(email='gone@example.com')
        self.assertEqual(response.status_code, 400)
        send.assert_not_called()

    def test_bad_input_is_refused(self):
        with patch('crm.services.resend.send') as send:
            self.assertEqual(self._send(email='not an address').status_code, 400)
            self.assertEqual(self._send(email='a@b.com, c@d.com').status_code, 400)
            other = Campaign.objects.create(workspace=self.workspace, name='Other')
            self.assertEqual(self._send(campaign=other).status_code, 400)
        send.assert_not_called()

    def test_another_workspaces_campaign_cannot_be_tested(self):
        other_ws, _ = _workspace('elsewhere')
        foreign = Campaign.objects.create(workspace=other_ws, name='Private')
        foreign_variant = EmailVariant.objects.create(
            workspace=other_ws, campaign=foreign, label='x', subject_line='x', body='x')
        with patch('crm.services.resend.send') as send:
            response = self._send(campaign=foreign, variant=foreign_variant)
        self.assertEqual(response.status_code, 404)
        send.assert_not_called()

    def test_test_sends_are_capped_per_hour(self):
        for _ in range(20):
            CampaignActivityLog.objects.create(campaign=self.campaign, workspace=self.workspace,
                                               event_type='test_sent')
        with patch('crm.services.resend.send') as send:
            response = self._send()
        self.assertEqual(response.status_code, 429)
        send.assert_not_called()

    def test_a_resend_failure_is_reported_and_not_logged_as_sent(self):
        with patch('crm.services.resend.send', side_effect=RuntimeError('domain not verified')):
            response = self._send()
        self.assertEqual(response.status_code, 502)
        self.assertIn('domain not verified', response.json()['error'])
        self.assertFalse(CampaignActivityLog.objects.filter(event_type='test_sent').exists())

    def test_the_test_unsubscribe_link_explains_itself_and_changes_nothing(self):
        for method in (self.client.get, self.client.post):
            response = method('/u/test-send/')
            self.assertEqual(response.status_code, 200)
            self.assertIn('test email', response.content.decode())

    def test_a_bounce_on_a_test_send_does_not_suppress_a_contact_with_that_address(self):
        contact = Contact.objects.create(workspace=self.workspace, name='Dana',
                                         email='dana@example.com')
        event = {'type': 'email.bounced', 'data': {
            'email_id': 'x', 'to': ['dana@example.com'],
            'bounce': {'type': 'Permanent'},
            'tags': {'model_type': 'test_send', 'object_id': str(self.variant.pk)},
        }}
        response = self.client.post('/api/webhook/resend/', json.dumps(event),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200)
        contact.refresh_from_db()
        self.assertFalse(contact.email_bounced)

    def test_the_campaign_page_offers_every_email_including_paused_ones(self):
        html = self.client.get(f'/campaigns/{self.campaign.pk}/').content.decode()
        self.assertIn('id="testEmail"', html)
        self.assertIn('value="testsend@example.com"', html)
        self.assertIn('Glow up letter (paused)', html)
