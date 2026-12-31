"""
Tests that a follow-up step lands in the thread it says it's replying to.
Run with: python manage.py test crm.tests.test_sequence_threading
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import (Campaign, Contact, EmailThread, EmailVariant,
                        HeatSettings, Workspace, WorkspaceMembership)
from crm.views import _send_variant_outreach, _thread_headers

User = get_user_model()


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    cfg = HeatSettings.get_for_workspace(ws)
    cfg.resend_api_key = 're_test'
    cfg.from_email     = 'Andy <andy.b@wvvystudio.com>'
    cfg.save()
    return ws, user, cfg


class ThreadHeaderTests(TestCase):

    def setUp(self):
        self.ws, self.user, self.cfg = _make_workspace('thread')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Pack')
        self.contact  = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
            assigned_campaign=self.campaign,
        )

    def _variant(self, step, track=''):
        return EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label=f'step-{step}{track}',
            subject_line='Subject', body='Body', status='active',
            step_number=step, track=track,
        )

    def test_a_first_touch_opens_the_thread_rather_than_joining_one(self):
        self.contact.last_message_id = '<earlier@wvvy.pro>'
        self.assertEqual(_thread_headers(self.contact, self._variant(1)), {})

    def test_a_follow_up_replies_to_the_previous_send(self):
        self.contact.last_message_id = '<first@wvvy.pro>'
        headers = _thread_headers(self.contact, self._variant(2))

        self.assertEqual(headers['In-Reply-To'], '<first@wvvy.pro>')
        self.assertIn('<first@wvvy.pro>', headers['References'])

    def test_a_contact_with_nothing_sent_yet_gets_no_headers(self):
        self.contact.last_message_id = ''
        self.assertEqual(_thread_headers(self.contact, self._variant(2)), {})

    def test_references_carry_the_whole_chain_in_order(self):
        for mid in ('<one@wvvy.pro>', '<two@wvvy.pro>'):
            EmailThread.objects.create(contact=self.contact, message_id=mid,
                                       direction='outbound', subject='s', body='b')
        self.contact.last_message_id = '<two@wvvy.pro>'

        refs = _thread_headers(self.contact, self._variant(3))['References']
        self.assertEqual(refs, '<one@wvvy.pro> <two@wvvy.pro>')

    def test_inbound_replies_are_not_treated_as_our_own_sends(self):
        EmailThread.objects.create(contact=self.contact, message_id='<ours@wvvy.pro>',
                                   direction='outbound', subject='s', body='b')
        EmailThread.objects.create(contact=self.contact, message_id='<theirs@example.com>',
                                   direction='inbound', subject='s', body='b')
        self.contact.last_message_id = '<ours@wvvy.pro>'

        refs = _thread_headers(self.contact, self._variant(2))['References']
        self.assertNotIn('theirs@example.com', refs)

    def test_a_very_long_chain_is_trimmed_but_keeps_both_ends(self):
        ids = [f'<m{i}@wvvy.pro>' for i in range(20)]
        for mid in ids:
            EmailThread.objects.create(contact=self.contact, message_id=mid,
                                       direction='outbound', subject='s', body='b')
        self.contact.last_message_id = ids[-1]

        refs = _thread_headers(self.contact, self._variant(4))['References'].split()
        self.assertEqual(len(refs), 10)
        self.assertEqual(refs[0], ids[0])
        self.assertEqual(refs[-1], ids[-1])


class SendingUsesTheHeadersTests(TestCase):

    def setUp(self):
        self.ws, self.user, self.cfg = _make_workspace('send')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Pack')
        self.first = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='01',
            subject_line='Your idea, funded. Free.', body='Body one',
            status='active', step_number=1,
        )
        self.follow = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='02',
            subject_line='Re: Your idea, funded. Free.', body='Nudge',
            status='active', step_number=2, delay_days=3,
        )
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
            assigned_campaign=self.campaign,
        )

    def _send(self, variant):
        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            ok, reason = _send_variant_outreach(
                self.contact, self.ws, self.user, self.cfg, self.campaign, variant=variant,
            )
        self.assertTrue(ok, reason)
        return send.call_args.kwargs['headers']

    def test_the_follow_up_points_at_the_first_email_actually_sent(self):
        first_headers = self._send(self.first)
        self.assertNotIn('In-Reply-To', first_headers)

        self.contact.refresh_from_db()
        follow_headers = self._send(self.follow)

        self.assertEqual(follow_headers['In-Reply-To'], first_headers['Message-ID'])
        self.assertIn(first_headers['Message-ID'], follow_headers['References'])

    def test_the_unsubscribe_headers_still_go_out_on_a_follow_up(self):
        self._send(self.first)
        self.contact.refresh_from_db()
        headers = self._send(self.follow)

        self.assertIn('List-Unsubscribe', headers)
