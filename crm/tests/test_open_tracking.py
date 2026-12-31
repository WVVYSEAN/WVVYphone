"""
Tests for seeing who opened campaign email.
Run with: python manage.py test crm.tests.test_open_tracking
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from crm import batch_report
from crm.models import (Campaign, Contact, EmailVariant, VariantSend, Workspace,
                        WorkspaceMembership)

User = get_user_model()


class OpenTrackingTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='opens', email='opens@example.com', password='x')
        self.ws = Workspace.objects.create(name='Opens WS', owner=self.user)
        WorkspaceMembership.objects.create(workspace=self.ws, user=self.user, role='owner')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Casa Series')
        self.variant = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='Letter one',
            subject_line='Hi', body='Hi', status='active')

    def _send(self, name, token):
        contact = Contact.objects.create(workspace=self.ws, name=name, email=f'{token}@example.com',
                                         company=f'{name} Co')
        return VariantSend.objects.create(workspace=self.ws, variant=self.variant, contact=contact,
                                          subject_line_used='Hi', open_tracking_token=token)

    def test_every_pixel_load_counts_but_first_open_is_kept(self):
        send = self._send('Dana', 'tok-dana')
        for _ in range(3):
            response = self.client.get('/t/tok-dana/')
            self.assertEqual(response['Content-Type'], 'image/gif')
        send.refresh_from_db()
        self.assertTrue(send.opened)
        self.assertEqual(send.open_count, 3)
        self.assertLessEqual(send.opened_at, send.last_opened_at)

    def test_an_unknown_token_still_returns_the_image(self):
        response = self.client.get('/t/no-such-token/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/gif')

    def test_the_campaign_page_lists_who_opened(self):
        self._send('Dana Reed', 'tok-a')
        self._send('Never Opened', 'tok-b')
        self.client.get('/t/tok-a/')
        self.client.get('/t/tok-a/')

        html = self.client.get(f'/campaigns/{self.campaign.pk}/').content.decode()
        self.assertIn('id="opens"', html)
        self.assertIn('1 of 2 people opened (50.0%)', html)
        self.assertIn('Dana Reed', html)
        self.assertIn('Dana Reed Co', html)
        self.assertNotIn('Never Opened', html)
        self.assertRegex(html, r'<td style="text-align:right">2</td>')

    def test_another_workspaces_opens_are_not_listed(self):
        other_user = User.objects.create_user(username='other', email='o@example.com', password='x')
        other_ws = Workspace.objects.create(name='Other', owner=other_user)
        contact = Contact.objects.create(workspace=other_ws, name='Stranger', email='s@example.com')
        # Same campaign object can't belong to two workspaces, so a send row that
        # names this campaign under another workspace must still be excluded.
        VariantSend.objects.create(workspace=other_ws, variant=self.variant, contact=contact,
                                   subject_line_used='Hi', open_tracking_token='tok-x',
                                   opened=True, opened_at=timezone.now(), open_count=1)
        html = self.client.get(f'/campaigns/{self.campaign.pk}/').content.decode()
        self.assertNotIn('Stranger', html)

    def test_the_contact_timeline_shows_when_and_how_often(self):
        send = self._send('Dana', 'tok-c')
        self.client.get('/t/tok-c/')
        self.client.get('/t/tok-c/')
        html = self.client.get(f'/contact/{send.contact_id}/').content.decode()
        self.assertIn('Opened \u00d72', html)

    def test_the_batch_report_carries_opens(self):
        opened = self._send('Dana', 'tok-d')
        self._send('Sam', 'tok-e')
        self.client.get('/t/tok-d/')
        VariantSend.objects.filter(pk=opened.pk).update(opened_at=timezone.now() - timedelta(hours=1))

        [row] = batch_report.campaign_rows(self.ws)
        self.assertEqual(row['opens_24h'], 1)
        self.assertEqual(row['open_rate'], 50.0)
        _, html_body, text = batch_report.compose(self.ws, sent=2, failed=0)
        self.assertIn('Opens: 1 new in the last 24h, 50.0% to date', text)
        self.assertIn('Opens 24h / rate', html_body)
