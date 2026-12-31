from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from crm.models import (AICallLog, Campaign, Contact, ContactLogEntry, ContactTask,
                        EmailThread, EmailVariant, HeatSettings, VariantSend,
                        Workspace, WorkspaceMembership)


class ColesVersionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='cole-owner', email='cole@example.com')
        self.ws = Workspace.objects.create(name='Cole workspace', owner=self.user)
        WorkspaceMembership.objects.create(workspace=self.ws, user=self.user, role='owner')
        HeatSettings.objects.create(workspace=self.ws)
        self.contact = Contact.objects.create(workspace=self.ws, name='First Person', email='first@example.com')
        self.other = Workspace.objects.create(name='Private workspace', owner=self.user)
        self.private = Contact.objects.create(workspace=self.other, name='Private', email='private@example.com')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def post(self, path, data):
        return self.client.post(path, data, content_type='application/json')

    def test_core_pages_render_with_shared_navigation(self):
        for path in ['/', '/contacts/', '/campaigns/', '/drafts/', '/leads/search/', '/leads/import/', f'/contact/{self.contact.pk}/']:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertContains(response, 'aria-label="Main"')
            self.assertContains(response, 'Find leads')
            self.assertNotContains(response, 'Private workspace')

    def test_member_sees_primary_tabs_without_admin_links(self):
        WorkspaceMembership.objects.filter(workspace=self.ws, user=self.user).update(role='member')
        response = self.client.get('/contacts/')
        self.assertContains(response, 'Today')
        self.assertNotContains(response, 'href="/master/"')
        self.assertNotContains(response, 'href="/settings/"')

    def test_stage_changes_are_logged_and_scoped(self):
        path = f'/api/contact/{self.contact.pk}/stage/'
        self.assertEqual(self.post(path, {'stage': 'proposal'}).status_code, 200)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.stage, 'proposal')
        self.assertEqual(ContactLogEntry.objects.filter(contact=self.contact).count(), 1)
        self.post(path, {'stage': 'proposal'})
        self.assertEqual(ContactLogEntry.objects.filter(contact=self.contact).count(), 1)
        self.assertEqual(self.post(path, {'stage': []}).status_code, 400)
        self.assertEqual(self.post(f'/api/contact/{self.private.pk}/stage/', {'stage': 'proposal'}).status_code, 404)

    def test_tasks_survive_reload_and_cannot_cross_contacts(self):
        path = f'/api/contact/{self.contact.pk}/tasks/'
        response = self.post(path, {'title': 'Book a call'})
        self.assertEqual(response.status_code, 200)
        task = ContactTask.objects.get(pk=response.json()['task']['id'])
        self.assertContains(self.client.get(f'/contact/{self.contact.pk}/'), 'Book a call')
        self.assertEqual(self.post(path, {'id': task.pk, 'done': True}).status_code, 200)
        task.refresh_from_db()
        self.assertTrue(task.done)
        self.assertEqual(self.post(f'/api/contact/{self.private.pk}/tasks/', {'id': task.pk, 'done': False}).status_code, 404)

    def test_contact_timeline_combines_send_and_email_without_losing_open_data(self):
        campaign = Campaign.objects.create(workspace=self.ws, name='Campaign')
        variant = EmailVariant.objects.create(workspace=self.ws, campaign=campaign, label='A')
        send = VariantSend.objects.create(workspace=self.ws, contact=self.contact, variant=variant,
            subject_line_used='Hello', opened=True, open_count=3, open_tracking_token='cole-token')
        thread = EmailThread.objects.create(contact=self.contact, direction='outbound', subject='Hello', body='Real email body')
        response = self.client.get(f'/contact/{self.contact.pk}/')
        self.assertEqual(len(response.context['timeline']), 1)
        self.assertEqual(response.context['timeline'][0]['send'], send)
        self.assertContains(response, 'Real email body')
        self.assertContains(response, 'Opened 3 times')

    def test_quick_filter_and_last_touch_are_scoped(self):
        AICallLog.objects.create(contact=self.contact, status='pending', response='Draft')
        AICallLog.objects.create(contact=self.private, status='pending', response='Private draft')
        EmailThread.objects.create(contact=self.contact, direction='inbound', subject='Hello', body='Reply')
        response = self.client.get('/contacts/?filter=needs_reply')
        self.assertEqual(response.context['contact_count'], 1)
        self.assertIsNotNone(list(response.context['page_obj'])[0].last_touch)
        self.assertNotContains(response, 'private@example.com')

    @override_settings(OUTBOUND_EMAIL_ENABLED=True)
    @patch('crm.views._do_send_ai_email')
    def test_unresolved_merge_tags_cannot_be_sent(self, send):
        draft = AICallLog.objects.create(contact=self.contact, status='pending', response='Hi {{ NAME }}', draft_subject='Hello')
        response = self.post(f'/api/ai-drafts/{draft.pk}/approve/', {})
        self.assertEqual(response.status_code, 400)
        send.assert_not_called()

    @override_settings(OUTBOUND_EMAIL_ENABLED=False)
    @patch('crm.views._do_send_ai_email')
    def test_dev_review_cannot_send_or_dismiss_draft(self, send):
        draft = AICallLog.objects.create(contact=self.contact, status='pending', response='Hello there', draft_subject='Hello')
        response = self.post(f'/api/ai-drafts/{draft.pk}/approve/', {'text': 'Edited reply'})
        self.assertEqual(response.status_code, 400)
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'pending')
        send.assert_not_called()

    @override_settings(OUTBOUND_EMAIL_ENABLED=True)
    @patch('crm.views._do_send_ai_email')
    def test_review_sends_edits_and_subject_then_actions_draft(self, send):
        draft = AICallLog.objects.create(contact=self.contact, status='pending', response='Original', draft_subject='Original subject')
        response = self.post(f'/api/ai-drafts/{draft.pk}/approve/', {'text': 'Edited', 'subject': 'Edited subject'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send.call_args.args[1:3], ('Edited', 'Edited subject'))
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'edited')

    @override_settings(OUTBOUND_EMAIL_ENABLED=True)
    @patch('crm.views._do_send_ai_email')
    def test_transport_failure_keeps_draft_waiting(self, send):
        draft = AICallLog.objects.create(contact=self.contact, status='pending', response='Hello', draft_subject='Hello')
        send.side_effect = lambda *args: AICallLog.objects.filter(pk=draft.pk).update(flagged=True)
        self.assertEqual(self.post(f'/api/ai-drafts/{draft.pk}/approve/', {}).status_code, 502)
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'pending')
