import json
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from crm.models import (Campaign, Contact, EmailVariant, HeatSettings, NewsletterBroadcast,
                        NewsletterDelivery, NewsletterList, NewsletterSubscription,
                        VariantSend, Workspace, WorkspaceMembership)
from crm.services import newsletters as service


@override_settings(BASE_URL='https://wvvy.pro')
class NewsletterTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='newsletter-owner', email='owner@example.com')
        self.workspace = Workspace.objects.create(name='Founders-Match', owner=self.owner)
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        self.other = Workspace.objects.create(name='Other', owner=self.owner)
        self.audience = NewsletterList.objects.create(workspace=self.workspace, name='Founders-Match newsletter', postal_address='123 Main St, Austin, TX 78701')
        self.key = service.rotate_key(self.audience)
        self.url = reverse('newsletter_subscribe', args=[self.audience.public_id])
        self.cfg = HeatSettings.get_for_workspace(self.workspace)
        self.cfg.resend_api_key = 'test-only'
        self.cfg.from_email = 'Founders-Match <news@founders-match.com>'
        self.cfg.save()
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()

    def signup(self, **overrides):
        payload = {'name': 'Alex Morgan', 'email': 'alex@example.com', 'company': 'Example Co',
                   'newsletter_consent': True, 'consent_text': 'I agree to receive the newsletter.',
                   'metadata': {'audience': 'founder'}}
        payload.update(overrides)
        return Client(enforce_csrf_checks=True).post(self.url, json.dumps(payload), content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.key}')

    def subscription(self, **overrides):
        self.assertEqual(self.signup(**overrides).status_code, 200)
        return self.audience.subscriptions.get(email=overrides.get('email', 'alex@example.com').lower())

    def draft(self, **overrides):
        values = {'newsletter_list': self.audience, 'subject': 'This week at Founders-Match', 'body': 'Hello founders!\n\nHere is our update.', 'created_by': self.owner}
        values.update(overrides)
        return NewsletterBroadcast.objects.create(**values)

    def test_signup_creates_parked_contact_and_records_consent(self):
        response = self.signup(email='Alex@EXAMPLE.com', phone='512-555-0100')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['subscribed'])
        contact = Contact.objects.get(pk=response.json()['contact_id'])
        self.assertEqual((contact.workspace_id, contact.email, contact.stage), (self.workspace.pk, 'alex@example.com', 'parked'))
        self.assertEqual(contact.company, 'Example Co')
        self.assertEqual(contact.phone, '512-555-0100')
        self.assertFalse(contact.sequence_started)
        self.assertFalse(contact.ai_managed)
        self.assertTrue(contact.sequence_stopped and contact.drip_sequence_stopped)
        subscription = self.audience.subscriptions.get()
        self.assertEqual(subscription.metadata, {'audience': 'founder'})
        self.assertEqual(subscription.consent_text, 'I agree to receive the newsletter.')
        self.assertIsNotNone(subscription.consent_at)

    def test_retry_reuses_contact_and_subscription_without_rewriting_consent(self):
        self.signup()
        first = self.audience.subscriptions.get()
        response = self.signup(email='ALEX@example.com', consent_text='Changed', name='Overwrite')
        first.refresh_from_db()
        self.assertFalse(response.json()['created'])
        self.assertEqual(Contact.objects.filter(workspace=self.workspace).count(), 1)
        self.assertEqual(self.audience.subscriptions.count(), 1)
        self.assertEqual(first.contact.name, 'Alex Morgan')
        self.assertEqual(first.consent_text, 'I agree to receive the newsletter.')

    def test_without_consent_creates_contact_only(self):
        response = self.signup(newsletter_consent=False, consent_text='')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['subscribed'])
        self.assertEqual(Contact.objects.filter(workspace=self.workspace).count(), 1)
        self.assertFalse(self.audience.subscriptions.exists())

    def test_custom_form_data_is_on_timeline_even_without_newsletter_consent(self):
        response = self.signup(newsletter_consent=False)
        contact = Contact.objects.get(pk=response.json()['contact_id'])
        self.assertIn('"audience": "founder"', contact.log_entries.get().summary)
        self.assertIn('"newsletter_consent": false', contact.log_entries.get().summary)
        self.signup(newsletter_consent=False)
        self.assertEqual(contact.log_entries.count(), 1)

    def test_combined_name_is_bounded_to_contact_field(self):
        response = self.signup(name='', first_name='A'*100, last_name='B'*100)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(Contact.objects.get(pk=response.json()['contact_id']).name), 200)

    def test_invalid_payloads_do_not_create_contacts(self):
        for payload in ({'email': 'bad'}, {'newsletter_consent': 'true'}, {'newsletter_consent': None}, {'consent_text': ''}, {'metadata': ['bad']}, {'metadata': {'large': 'x' * 8001}}, {'phone': 'x' * 51}):
            with self.subTest(payload=str(payload)[:60]):
                self.assertEqual(self.signup(**payload).status_code, 400)
        self.assertFalse(Contact.objects.filter(workspace=self.workspace).exists())

    def test_requires_key_not_session_and_rotation_invalidates_old_key(self):
        self.assertEqual(self.client.post(self.url, '{}', content_type='application/json').status_code, 401)
        new_key = service.rotate_key(self.audience)
        self.assertEqual(self.signup().status_code, 401)
        self.key = new_key
        self.assertEqual(self.signup().status_code, 200)
        self.assertNotEqual(self.audience.webhook_key_hash, new_key)

    def test_key_cannot_submit_to_another_list(self):
        audience = NewsletterList.objects.create(workspace=self.other, name='Private list')
        service.rotate_key(audience)
        self.url = reverse('newsletter_subscribe', args=[audience.public_id])
        self.assertEqual(self.signup().status_code, 401)
        self.assertFalse(self.other.contacts.exists())

    def test_paused_list_rejects_signup(self):
        self.audience.active = False
        self.audience.save()
        self.assertEqual(self.signup().status_code, 404)

    def test_invalid_json_types_and_oversize_payload(self):
        client = Client()
        for raw in ('{broken', '[]', 'null', '1'):
            self.assertEqual(client.post(self.url, raw, content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.key}').status_code, 400)
        self.assertEqual(client.post(self.url, 'x'*32001, content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.key}').status_code, 413)
        self.assertEqual(client.post(self.url, {}, HTTP_AUTHORIZATION=f'Bearer {self.key}').status_code, 415)

    def test_existing_contact_and_other_workspace_are_preserved(self):
        existing = Contact.objects.create(workspace=self.workspace, email='ALEX@example.com', name='Existing', stage='warm_lead')
        other = Contact.objects.create(workspace=self.other, email='alex@example.com', name='Private')
        response = self.signup()
        self.assertEqual(response.json()['contact_id'], existing.pk)
        self.assertEqual(other.newsletter_subscriptions.count(), 0)
        existing.refresh_from_db()
        self.assertEqual((existing.name, existing.stage), ('Existing', 'warm_lead'))

    def test_signup_does_not_resubscribe_opted_out_contact(self):
        Contact.objects.create(workspace=self.workspace, email='alex@example.com', name='Alex', unsubscribed=True)
        self.assertFalse(self.signup().json()['subscribed'])
        self.assertEqual(self.audience.subscriptions.get().status, 'unsubscribed')

    def test_unsubscribe_get_is_inert_post_is_scoped_and_replay_preserves_it(self):
        subscription = self.subscription()
        second_list = NewsletterList.objects.create(workspace=self.workspace, name='Investors')
        second = NewsletterSubscription.objects.create(newsletter_list=second_list, contact=subscription.contact, email=subscription.email, consent_at=timezone.now(), consent_text='Yes')
        url = reverse('newsletter_unsubscribe', args=[subscription.unsubscribe_token])
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(url).status_code, 200)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, 'active')
        self.assertEqual(client.post(url, {'List-Unsubscribe': 'One-Click'}).status_code, 200)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, 'unsubscribed')
        self.assertIsNotNone(subscription.unsubscribed_at)
        second.refresh_from_db()
        self.assertEqual(second.status, 'active')
        subscription.contact.refresh_from_db()
        self.assertFalse(subscription.contact.unsubscribed)
        self.assertFalse(self.signup().json()['subscribed'])

    def test_pages_scope_lists_drafts_preview_and_subscriber_mutations(self):
        other_list = NewsletterList.objects.create(workspace=self.other, name='Confidential audience')
        other_draft = self.draft(newsletter_list=other_list)
        response = self.client.get(reverse('newsletters'))
        self.assertContains(response, self.audience.name)
        self.assertNotContains(response, 'Confidential audience')
        for url in (reverse('newsletter_list', args=[other_list.pk]), reverse('newsletter_broadcast', args=[other_draft.pk]), reverse('newsletter_preview', args=[other_draft.pk])):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_member_can_read_but_cannot_edit_or_see_key_controls(self):
        member = get_user_model().objects.create_user(username='reader', email='reader@example.com')
        WorkspaceMembership.objects.create(workspace=self.workspace, user=member)
        self.client.force_login(member)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()
        list_url = reverse('newsletter_list', args=[self.audience.pk])
        self.assertNotContains(self.client.get(list_url), 'Generate integration key')
        self.assertEqual(self.client.post(list_url, {'action': 'rotate_key'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('newsletters'), {'name': 'No'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('newsletter_broadcast', args=[self.draft().pk]), {'action': 'queue', 'reviewed': 'on'}).status_code, 403)

    def test_list_creation_duplicate_names_and_settings(self):
        url = reverse('newsletters')
        response = self.client.post(url, {'name': 'General', 'active': 'on'})
        self.assertEqual(response.status_code, 302)
        general = NewsletterList.objects.get(workspace=self.workspace, name='General')
        self.assertContains(self.client.post(url, {'name': 'GENERAL', 'active': 'on'}), 'already exists')
        response = self.client.post(reverse('newsletter_list', args=[general.pk]), {'action': 'save_list', 'name': 'General', 'postal_address': 'New address'})
        self.assertEqual(response.status_code, 302)
        general.refresh_from_db()
        self.assertFalse(general.active)

    def test_key_is_shown_once_and_never_cached(self):
        url = reverse('newsletter_list', args=[self.audience.pk])
        response = self.client.post(url, {'action': 'rotate_key'})
        self.assertContains(response, 'Save this key now')
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertNotContains(self.client.get(url), 'Save this key now')

    def test_preview_escapes_html_and_can_be_embedded(self):
        draft = self.draft(body='<script>alert(1)</script>\nHello')
        response = self.client.get(reverse('newsletter_preview', args=[draft.pk]))
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')
        self.assertContains(response, '&lt;script&gt;')
        self.assertNotContains(response, '<script>')
        self.assertContains(response, 'Unsubscribe')

    def test_draft_editor_and_list_pages_render(self):
        self.subscription()
        draft = self.draft()
        self.assertContains(self.client.get(reverse('newsletter_list', args=[self.audience.pk])), 'alex@example.com')
        url = reverse('newsletter_broadcast', args=[draft.pk])
        self.assertContains(self.client.get(url), 'Send test to my email')
        self.assertEqual(self.client.post(url, {'action': 'save', 'subject': 'Updated', 'body': 'New body'}).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.subject, 'Updated')

    @patch('crm.services.newsletters.send', return_value={'id': 'test-email'})
    def test_test_send_only_goes_to_current_user_and_has_inert_unsubscribe(self, send):
        draft = self.draft()
        response = self.client.post(reverse('newsletter_broadcast', args=[draft.pk]), {'action': 'test', 'email': 'someone-else@example.com'})
        self.assertContains(response, 'Test sent to owner@example.com')
        self.assertEqual(send.call_args.kwargs['to'], ['owner@example.com'])
        self.assertIn('/newsletter/unsubscribe/test/', send.call_args.kwargs['text'])
        self.assertEqual(send.call_args.kwargs['custom_variables']['model_type'], 'test_send')
        self.assertFalse(draft.deliveries.exists())

    def test_queue_requires_configuration_content_and_eligible_subscribers(self):
        draft = self.draft()
        with self.assertRaisesMessage(ValueError, 'no eligible'):
            service.queue_broadcast(draft)
        self.subscription()
        self.audience.postal_address = ''
        self.audience.save()
        with self.assertRaisesMessage(ValueError, 'mailing address'):
            service.queue_broadcast(draft)
        self.audience.postal_address = 'Address'
        self.audience.save()
        draft.body = ''
        draft.save()
        with self.assertRaisesMessage(ValueError, 'subject and message'):
            service.queue_broadcast(draft)
        self.assertFalse(draft.deliveries.exists())

    def test_queue_snapshot_excludes_suppressed_and_cannot_be_queued_twice(self):
        self.subscription()
        blocked = self.subscription(email='blocked@example.com')
        blocked.contact.email_bounced = True
        blocked.contact.save()
        draft = self.draft()
        self.assertEqual(service.queue_broadcast(draft), 1)
        delivery = draft.deliveries.get()
        self.assertEqual(delivery.email, 'alex@example.com')
        self.assertIn('123 Main St', delivery.payload['text'])
        self.assertEqual(delivery.payload['headers']['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')
        with self.assertRaisesMessage(ValueError, 'already been queued'):
            service.queue_broadcast(draft)
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'queued')

    @patch('crm.services.newsletters.start_worker')
    def test_queue_ui_requires_confirmation_and_cannot_edit_queued_draft(self, worker):
        self.subscription()
        draft = self.draft()
        url = reverse('newsletter_broadcast', args=[draft.pk])
        self.assertContains(self.client.post(url, {'action': 'queue'}), 'Review the saved draft')
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(url, {'action': 'queue', 'reviewed': 'on'}).status_code, 302)
        worker.assert_called_once_with(draft.pk)
        self.assertContains(self.client.post(url, {'action': 'save', 'subject': 'Bad', 'body': 'Bad'}), 'cannot be edited')
        draft.refresh_from_db()
        self.assertNotEqual(draft.subject, 'Bad')

    @patch('crm.services.newsletters.time.sleep')
    @patch('crm.services.newsletters.send', return_value={'id': 'provider-id'})
    def test_worker_sends_once_and_rechecks_unsubscribes(self, send, sleep):
        self.subscription()
        opted_out = self.subscription(email='optout@example.com')
        draft = self.draft()
        service.queue_broadcast(draft)
        opted_out.status = 'unsubscribed'
        opted_out.save()
        self.assertEqual(service.process_queue(), 1)
        self.assertEqual(service.process_queue(), 0)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs['custom_variables']['model_type'], 'newsletter')
        self.assertEqual(draft.deliveries.filter(status='sent').count(), 1)
        self.assertEqual(draft.deliveries.filter(status='skipped').count(), 1)
        self.assertEqual(draft.deliveries.get(status='sent').provider_message_id, 'provider-id')
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'sent')

    @patch('crm.services.newsletters.time.sleep')
    @patch('crm.services.newsletters.send', side_effect=TimeoutError('provider may have accepted'))
    def test_ambiguous_failure_is_not_retried(self, send, sleep):
        self.subscription()
        draft = self.draft()
        service.queue_broadcast(draft)
        service.process_queue()
        self.assertEqual(draft.deliveries.get().status, 'uncertain')
        service.process_queue()
        send.assert_called_once()

    @patch('crm.services.newsletters.send')
    def test_crashed_worker_claim_never_sends_again(self, send):
        self.subscription()
        draft = self.draft()
        service.queue_broadcast(draft)
        draft.deliveries.update(status='sending')
        service.process_queue()
        send.assert_not_called()
        self.assertEqual(draft.deliveries.get().status, 'uncertain')

    @patch('crm.services.newsletters.time.sleep')
    @patch('crm.services.newsletters.send', side_effect=RuntimeError('Resend HTTP 422: rejected'))
    def test_provider_rejection_is_failed_and_not_retried(self, send, sleep):
        self.subscription()
        draft = self.draft()
        service.queue_broadcast(draft)
        with self.assertLogs(service.logger, level='ERROR'):
            service.process_queue()
        self.assertEqual(draft.deliveries.get().status, 'failed')
        service.process_queue()
        send.assert_called_once()

    @patch('crm.services.newsletters.time.sleep')
    @patch('crm.services.newsletters.send', return_value={'id': 'provider-id'})
    def test_missing_key_leaves_queue_pending_until_restored(self, send, sleep):
        self.subscription()
        draft = self.draft()
        service.queue_broadcast(draft)
        self.cfg.resend_api_key = ''
        self.cfg.save()
        self.assertEqual(service.process_queue(), 0)
        self.assertEqual(draft.deliveries.get().status, 'pending')
        self.cfg.resend_api_key = 'restored'
        self.cfg.save()
        self.assertEqual(service.process_queue(), 1)
        send.assert_called_once()

    @patch('crm.services.newsletters.send')
    def test_deleted_subscriber_is_skipped(self, send):
        subscription = self.subscription()
        draft = self.draft()
        service.queue_broadcast(draft)
        subscription.contact.delete()
        service.process_queue()
        send.assert_not_called()
        self.assertEqual(draft.deliveries.get().status, 'skipped')

    @patch('crm.services.newsletters.send')
    def test_pause_and_global_suppression_after_queue_prevent_send(self, send):
        subscription = self.subscription()
        draft = self.draft()
        service.queue_broadcast(draft)
        # A duplicate CRM contact opted out; that address must be suppressed too.
        Contact.objects.create(workspace=self.workspace, name='Duplicate', email=subscription.email.upper(), unsubscribed=True)
        service.process_queue()
        send.assert_not_called()
        self.assertEqual(draft.deliveries.get().status, 'skipped')
        Contact.objects.filter(workspace=self.workspace).update(unsubscribed=False)
        second = self.draft()
        service.queue_broadcast(second)
        self.audience.active = False
        self.audience.save()
        service.process_queue()
        send.assert_not_called()

    @patch('crm.services.newsletters.time.sleep')
    @patch('crm.services.newsletters.send', return_value={'id': 'provider-id'})
    def test_management_command_resumes_pending_queue_with_limit(self, send, sleep):
        self.subscription()
        self.subscription(email='second@example.com')
        draft = self.draft()
        service.queue_broadcast(draft)
        call_command('send_newsletters', workspace=self.workspace.pk, limit=1, stdout=StringIO())
        self.assertEqual(draft.deliveries.filter(status='pending').count(), 1)
        call_command('send_newsletters', workspace=self.workspace.pk, limit=1, stdout=StringIO())
        self.assertEqual(send.call_count, 2)

    def test_newsletter_provider_events_do_not_change_outreach_metrics(self):
        subscription = self.subscription()
        campaign = Campaign.objects.create(workspace=self.workspace, name='Outreach')
        variant = EmailVariant.objects.create(campaign=campaign, workspace=self.workspace, subject_line='Outreach', body='Hello', label='A')
        sent = VariantSend.objects.create(variant=variant, workspace=self.workspace, contact=subscription.contact)
        tags = {'model_type': 'newsletter', 'object_id': str(subscription.contact_id)}
        event = {'type': 'email.opened', 'data': {'to': [subscription.email], 'tags': tags}}
        response = Client().post('/api/webhook/resend/', json.dumps(event), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        sent.refresh_from_db()
        self.assertFalse(sent.opened)
        event['type'] = 'email.bounced'
        event['data']['bounce'] = {'type': 'Permanent', 'message': 'No mailbox'}
        Client().post('/api/webhook/resend/', json.dumps(event), content_type='application/json')
        subscription.contact.refresh_from_db()
        self.assertTrue(subscription.contact.email_bounced)
        sent.refresh_from_db()
        self.assertFalse(sent.bounced)
