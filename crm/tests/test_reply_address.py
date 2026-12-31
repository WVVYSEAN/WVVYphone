"""
Tests for which address a recipient's reply goes to.
Run with: python manage.py test crm.tests.test_reply_address
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import (Campaign, Contact, EmailVariant, HeatSettings,
                        Workspace, WorkspaceMembership)
from crm.views import INBOUND_DOMAIN, _reply_address

User = get_user_model()


def _make_workspace(name, reply_domain=''):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    cfg = HeatSettings.get_for_workspace(ws)
    cfg.resend_api_key   = 're_test_key'
    cfg.from_email       = f'Nicholas D <Nicholas.D@{reply_domain or "example.com"}>'
    cfg.reply_to_domain  = reply_domain
    cfg.save()
    return ws, user, cfg


class ReplyAddressTests(TestCase):

    def test_a_workspace_with_its_own_domain_gets_it(self):
        ws, _, cfg = _make_workspace('pend', reply_domain='e.pendholdings.com')
        contact = Contact.objects.create(workspace=ws, name='Dana', email='d@example.com')
        self.assertEqual(_reply_address(contact, cfg),
                         f'reply+{contact.pk}@e.pendholdings.com')

    def test_a_workspace_without_one_falls_back_to_the_shared_domain(self):
        ws, _, cfg = _make_workspace('nodomain')
        contact = Contact.objects.create(workspace=ws, name='Dana', email='d@example.com')
        self.assertEqual(_reply_address(contact, cfg),
                         f'reply+{contact.pk}@{INBOUND_DOMAIN}')


class CampaignSendUsesTheWorkspaceDomainTests(TestCase):
    """The campaign send path is the one that matters for client outreach."""

    def setUp(self):
        self.ws, self.user, self.cfg = _make_workspace('casa', reply_domain='e.pendholdings.com')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='A',
            subject_line='Hello {{first_name}}', body='Body copy', status='active',
        )
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
            campaign=self.campaign,
        )

    def _send(self):
        from crm.views import _send_variant_outreach

        # The send helper is imported inside the view function, so the patch has
        # to land on the service it comes from.
        with patch('crm.services.resend.send', return_value={'id': 'abc'}) as send:
            _send_variant_outreach(self.contact, self.ws, self.user, self.cfg, self.campaign)
        return send

    def test_the_reply_to_carries_the_clients_domain(self):
        send = self._send()
        self.assertEqual(send.call_args.kwargs['reply_to'],
                         f'reply+{self.contact.pk}@e.pendholdings.com')

    def test_without_a_domain_the_send_still_works_on_the_shared_one(self):
        self.cfg.reply_to_domain = ''
        self.cfg.save()
        send = self._send()
        self.assertEqual(send.call_args.kwargs['reply_to'],
                         f'reply+{self.contact.pk}@{INBOUND_DOMAIN}')


class InboundMatchingTests(TestCase):
    """Whatever domain the reply comes back on, it has to find its contact."""

    def setUp(self):
        self.ws, _, _ = _make_workspace('inbound', reply_domain='e.pendholdings.com')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )

    def _post(self, to_address):
        return self.client.post(
            '/api/webhook/inbound/',
            data={
                'type': 'email.received',
                'data': {
                    'to': [to_address],
                    'from': 'Dana Reed <dana@example.com>',
                    'subject': 'Re: Hello',
                    'text': 'Sounds good, send times.',
                    'message_id': '<abc@example.com>',
                },
            },
            content_type='application/json',
        )

    def test_a_reply_on_the_clients_domain_is_matched(self):
        response = self._post(f'reply+{self.contact.pk}@e.pendholdings.com')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            self.contact.email_thread.filter(direction='inbound').exists()
        )

    def test_a_reply_on_the_old_shared_domain_still_matches(self):
        """Mail already in flight when the domain changed must not be dropped."""
        response = self._post(f'reply+{self.contact.pk}@{INBOUND_DOMAIN}')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            self.contact.email_thread.filter(direction='inbound').exists()
        )


class FromAddressTests(TestCase):
    """One owner, two workspaces on different domains — how Casa stopped sending."""

    def setUp(self):
        from crm.models import UserProfile

        self.ws, self.user, self.cfg = _make_workspace('casa-from', reply_domain='e.pendholdings.com')
        # The owner's personal address belongs to a different workspace's domain.
        profile = UserProfile.get_for_user(self.user)
        profile.from_email = 'sean@wvvystudio.com'
        profile.save()
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='A',
            subject_line='Hello', body='Body copy', status='active',
        )
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com', campaign=self.campaign,
        )

    def _send(self):
        from crm.views import _send_variant_outreach

        with patch('crm.services.resend.send', return_value={'id': 'abc'}) as send:
            ok, reason = _send_variant_outreach(self.contact, self.ws, self.user, self.cfg,
                                                self.campaign)
        self.assertTrue(ok, reason)
        return send.call_args.kwargs['from_addr']

    def test_the_workspace_address_wins_over_the_owners_personal_one(self):
        self.assertEqual(self._send(), 'Nicholas D <Nicholas.D@e.pendholdings.com>')

    def test_the_personal_address_is_the_fallback_when_the_workspace_has_none(self):
        self.cfg.from_email = ''
        self.cfg.save()
        self.assertEqual(self._send(), 'sean@wvvystudio.com')
