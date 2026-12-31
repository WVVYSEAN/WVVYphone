from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from crm.campaign_dashboard import health_score, messages_left
from crm.models import Campaign, Contact, EmailVariant, HeatSettings, VariantSend, Workspace, WorkspaceMembership


class CampaignDashboardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='dash-owner', email='dash@example.com')
        self.ws = Workspace.objects.create(name='Dashboard', owner=self.user)
        WorkspaceMembership.objects.create(user=self.user, workspace=self.ws, role='owner')
        self.cfg = HeatSettings.objects.create(workspace=self.ws, cold_lead_emails_per_day=100)
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Selected', daily_send_limit=20)
        self.variant = EmailVariant.objects.create(workspace=self.ws, campaign=self.campaign,
                                                 label='First', subject_line='Hello', body='Hello')
        self.contact = Contact.objects.create(workspace=self.ws, name='Recipient', email='lead@example.com',
                                              assigned_campaign=self.campaign)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def send(self, **kwargs):
        return VariantSend.objects.create(workspace=self.ws, variant=self.variant, contact=self.contact,
                                          open_tracking_token='token-' + str(VariantSend.objects.count()), **kwargs)

    def page(self, **kwargs):
        return self.client.get('/', {'campaign': self.campaign.pk, **kwargs})

    def test_latest_campaign_and_variant_edits_choose_default(self):
        newer = Campaign.objects.create(workspace=self.ws, name='Newer')
        self.assertEqual(self.client.get('/').context['selected_campaign'], newer)
        self.variant.body = 'Edited'
        self.variant.save(update_fields=['body'])
        self.assertEqual(self.client.get('/').context['selected_campaign'], self.campaign)
        self.assertContains(self.page(), 'Inbox health')

    def test_default_campaign_includes_unassigned_hopper_audience(self):
        self.campaign.is_default = True
        self.campaign.save()
        Contact.objects.create(workspace=self.ws, name='Queued', email='queued@example.com', stage='hopper')
        response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['stats']['total_contacts'], 2)
        self.assertEqual(sum(stage['count'] for stage in response.context['pipeline']), 2)

    def test_campaign_selection_never_leaks_other_workspace(self):
        other_ws = Workspace.objects.create(name='Other', owner=self.user)
        other = Campaign.objects.create(workspace=other_ws, name='Private')
        self.assertEqual(self.client.get('/', {'campaign': other.pk}).status_code, 404)
        self.assertNotContains(self.client.get('/'), 'Private')
        self.assertEqual(self.client.get('/', {'campaign': 'invalid'}).status_code, 404)

    def test_all_campaigns_and_send_cohort_filter(self):
        self.send(replied=True)
        old = timezone.now() - timedelta(days=60)
        VariantSend.objects.update(sent_at=old)
        self.assertEqual(self.page(range='7d').context['stats']['total'], 0)
        result = self.page(range='90d')
        self.assertEqual(result.context['stats']['total'], 1)
        self.assertEqual(result.context['stats']['replies'], 1)
        self.assertIsNone(self.client.get('/', {'campaign': 'all'}).context['selected_campaign'])
        self.assertEqual(self.client.get('/', {'campaign': 'all', 'range': 'all'}).context['stats']['total'], 1)

    def test_messages_left_counts_steps_not_alternatives_or_suppressed_contacts(self):
        EmailVariant.objects.create(workspace=self.ws, campaign=self.campaign, label='Alternative', step_number=1)
        EmailVariant.objects.create(workspace=self.ws, campaign=self.campaign, label='Follow-up', step_number=2)
        self.assertEqual(messages_left(self.ws, [self.campaign]), 2)
        self.contact.campaign = self.campaign
        self.contact.sequence_step = 1
        self.contact.save()
        self.assertEqual(messages_left(self.ws, [self.campaign]), 1)
        self.contact.unsubscribed = True
        self.contact.save()
        self.assertEqual(messages_left(self.ws, [self.campaign]), 0)

    def test_health_handles_no_data_and_does_not_double_count_complaints(self):
        self.assertIsNone(health_score(0, 0, 0, 0)['score'])
        self.assertEqual(health_score(100, 0, 0, 0)['score'], 100)
        self.assertEqual(health_score(100, 2, 0, 0)['status'], 'Needs attention')
        self.send(complained=True, unsubscribed=True)
        stats = self.page().context['stats']
        self.assertEqual(stats['complaints'], 1)
        self.assertEqual(stats['unsubscribes'], 0)

    def test_daily_limit_validates_and_can_inherit_or_pause(self):
        url = f'/api/campaigns/{self.campaign.pk}/update/'
        for value in [-1, True, '20', 1.5, 100001]:
            self.assertEqual(self.client.post(url, {'daily_send_limit': value}, content_type='application/json').status_code, 400)
        for value in [0, 25, None]:
            self.assertEqual(self.client.post(url, {'daily_send_limit': value}, content_type='application/json').status_code, 200)
            self.campaign.refresh_from_db()
            self.assertEqual(self.campaign.daily_send_limit, value)

    def test_member_cannot_change_daily_limit(self):
        WorkspaceMembership.objects.filter(workspace=self.ws, user=self.user).update(role='member')
        response = self.client.post(f'/api/campaigns/{self.campaign.pk}/update/',
                                   {'daily_send_limit': 500}, content_type='application/json')
        self.assertEqual(response.status_code, 403)

    def test_daily_quota_blocks_delivery_at_shared_boundary(self):
        from crm.views import _send_variant_outreach
        self.campaign.daily_send_limit = 1
        self.campaign.save()
        self.send()
        with patch('crm.views._send_variant_outreach_unlimited') as deliver:
            result = _send_variant_outreach(self.contact, self.ws, self.user, self.cfg, self.campaign)
        self.assertEqual(result, (False, 'campaign_daily_limit'))
        deliver.assert_not_called()

    def test_yesterdays_sends_do_not_spend_todays_quota(self):
        from crm.views import _send_variant_outreach
        self.campaign.daily_send_limit = 1
        self.campaign.save()
        self.send()
        VariantSend.objects.update(sent_at=timezone.now() - timedelta(days=1))
        with patch('crm.views._send_variant_outreach_unlimited', return_value=(True, 'sent')) as deliver:
            self.assertEqual(_send_variant_outreach(self.contact, self.ws, self.user, self.cfg, self.campaign), (True, 'sent'))
        deliver.assert_called_once()

    def test_scope_stats_and_variants_exclude_other_campaign(self):
        self.send()
        other = Campaign.objects.create(workspace=self.ws, name='Other campaign')
        v = EmailVariant.objects.create(workspace=self.ws, campaign=other, label='Other variant')
        VariantSend.objects.create(workspace=self.ws, variant=v, contact=self.contact, open_tracking_token='other')
        response = self.page(range='all')
        self.assertEqual(response.context['stats']['total'], 1)
        self.assertEqual(len(response.context['variant_rows']), 1)
        self.assertNotContains(response, 'Other variant')

    def test_daily_budget_accounts_for_other_campaign_sending(self):
        from crm.models import EmailThread
        self.cfg.cold_lead_emails_per_day = 1
        self.cfg.save()
        EmailThread.objects.create(contact=self.contact, direction='outbound')
        self.assertEqual(self.page().context['budget_left'], 0)

    def test_hopper_keeps_capped_campaign_queued_and_sends_another_campaign(self):
        from crm.services import hopper
        self.cfg.resend_api_key = 'test-key'
        self.cfg.save()
        self.campaign.daily_send_limit = 0
        self.campaign.save()
        self.contact.stage = 'hopper'
        self.contact.sequence_started = True
        self.contact.save()
        other = Campaign.objects.create(workspace=self.ws, name='Available', daily_send_limit=5)
        ready = Contact.objects.create(workspace=self.ws, name='Ready', email='ready@example.com',
                                       stage='hopper', sequence_started=True, assigned_campaign=other)
        with patch('crm.views._send_variant_outreach_unlimited', return_value=(True, 'sent')):
            result = hopper.drain(self.ws, limit=1)
        self.contact.refresh_from_db()
        ready.refresh_from_db()
        self.assertEqual(result['sent'], 1)
        self.assertEqual(self.contact.stage, 'hopper')
        self.assertEqual(ready.stage, 'cold_lead')

    def test_sequences_do_not_defer_capped_contacts_or_starve_other_campaigns(self):
        from crm import sequences
        self.cfg.resend_api_key = 'test-key'
        self.cfg.save()
        self.campaign.daily_send_limit = 0
        self.campaign.save()
        EmailVariant.objects.create(workspace=self.ws, campaign=self.campaign, label='Capped follow-up', step_number=2)
        due_at = timezone.now() - timedelta(hours=1)
        self.contact.campaign = self.campaign
        self.contact.sequence_step = 1
        self.contact.sequence_started = True
        self.contact.sequence_next_at = due_at
        self.contact.save()
        other = Campaign.objects.create(workspace=self.ws, name='Available', daily_send_limit=5)
        EmailVariant.objects.create(workspace=self.ws, campaign=other, label='Available follow-up', step_number=2)
        ready = Contact.objects.create(workspace=self.ws, name='Ready', email='ready@example.com',
            assigned_campaign=other, campaign=other, sequence_started=True, sequence_step=1, sequence_next_at=due_at)
        with patch('crm.views._send_variant_outreach_unlimited', return_value=(True, 'sent')):
            result = sequences.run(self.ws, limit=1)
        self.contact.refresh_from_db()
        self.assertEqual(result['sent'], 1)
        self.assertEqual(self.contact.sequence_next_at, due_at)

    def test_chart_engagement_counts_emails_once_and_follows_send_cohort(self):
        self.send(opened=True, open_count=5, clicked=True)
        response = self.page(range='7d')
        self.assertEqual(response.context['stats']['opens'], 1)
        self.assertEqual(response.context['stats']['clicks'], 1)
        self.assertEqual(sum(row['opens'] for row in response.context['chart_data']), 1)
        self.assertEqual(sum(row['clicks'] for row in response.context['chart_data']), 1)
        self.assertEqual(response.context['chart_data'][0]['clicks'], 0)
        self.assertContains(response, '<th>Opens</th><th>Clicks</th>')
        VariantSend.objects.update(sent_at=timezone.now() - timedelta(days=60))
        self.assertEqual(self.page(range='7d').context['stats']['clicks'], 0)
        self.assertEqual(self.page(range='90d').context['stats']['clicks'], 1)

    def test_click_webhook_matches_exact_email_and_is_idempotent(self):
        send = self.send(resend_email_id='provider-id')
        url = '/api/webhook/resend/'
        event = {'type': 'email.clicked', 'data': {'email_id': 'provider-id',
                 'to': [self.contact.email]}}
        self.assertEqual(self.client.post(url, event, content_type='application/json').status_code, 200)
        send.refresh_from_db()
        self.assertTrue(send.clicked)
        first = send.clicked_at
        self.client.post(url, event, content_type='application/json')
        send.refresh_from_db()
        self.assertEqual(send.clicked_at, first)
        send.clicked = False
        send.save(update_fields=['clicked'])
        event['data']['email_id'] = 'unknown-id'
        self.client.post(url, event, content_type='application/json')
        send.refresh_from_db()
        self.assertFalse(send.clicked)
