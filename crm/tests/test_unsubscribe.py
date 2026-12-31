"""
Tests for opt-out: the one-click endpoint, the confirm page, suppression, and
which sends carry the List-Unsubscribe headers.

Run with: python manage.py test crm.tests.test_unsubscribe
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from crm.models import (Campaign, Contact, EmailVariant, HeatSettings, Workspace,
                        WorkspaceMembership)
from crm.unsubscribe import (suppressed_reason, unsubscribe_headers,
                             unsubscribe_url)

User = get_user_model()


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


@override_settings(BASE_URL='https://wvvy.pro')
class UnsubscribeLinkTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('link')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )

    def test_token_is_minted_once_and_reused(self):
        """
        The link must keep working for the life of the contact — an email is read
        long after it is sent — so the token cannot be regenerated per send.
        """
        first = self.contact.ensure_unsubscribe_token()
        second = self.contact.ensure_unsubscribe_token()

        self.assertTrue(first)
        self.assertEqual(first, second)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.unsubscribe_token, first)

    def test_url_is_absolute(self):
        url = unsubscribe_url(self.contact)
        self.assertTrue(url.startswith('https://wvvy.pro/u/'))

    def test_send_token_is_carried_for_attribution(self):
        url = unsubscribe_url(self.contact, send_token='abc123')
        self.assertIn('?s=abc123', url)

    def test_headers_declare_one_click(self):
        """
        Without List-Unsubscribe-Post, providers show a link rather than their own
        unsubscribe button, and a recipient who cannot find the button reports spam
        instead.
        """
        headers = unsubscribe_headers(self.contact)
        self.assertEqual(headers['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')
        self.assertRegex(headers['List-Unsubscribe'], r'^<https://wvvy\.pro/u/[\w-]+/>$')

    def test_suppression_reasons(self):
        self.assertIsNone(suppressed_reason(self.contact))

        self.contact.unsubscribed = True
        self.assertEqual(suppressed_reason(self.contact), 'unsubscribed')

        no_email = Contact.objects.create(workspace=self.ws, name='No Email', email='')
        # Same string the hopper uses, so it is treated as a fact about one contact
        # rather than a sign that sending is broken.
        self.assertEqual(suppressed_reason(no_email), 'no_email_on_contact')


@override_settings(BASE_URL='https://wvvy.pro')
class UnsubscribeEndpointTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('endpoint')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )
        self.token = self.contact.ensure_unsubscribe_token()

    def test_post_opts_out_with_no_confirmation(self):
        """One-click: providers POST directly and expect it honoured immediately."""
        response = self.client.post(f'/u/{self.token}/')
        self.assertEqual(response.status_code, 200)

        self.contact.refresh_from_db()
        self.assertTrue(self.contact.unsubscribed)
        self.assertIsNotNone(self.contact.unsubscribed_at)

    def test_post_needs_no_csrf_token(self):
        """
        The POST comes from Gmail or Yahoo, which has no CSRF token of ours. If
        this 403s, one-click unsubscribe silently does nothing.
        """
        client = self.client_class(enforce_csrf_checks=True)
        response = client.post(f'/u/{self.token}/')
        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.unsubscribed)

    def test_get_does_not_opt_out(self):
        """
        Mail clients and security scanners follow links in email. Opting out on GET
        loses leads to a link checker, so a human gets a confirm button.
        """
        response = self.client.get(f'/u/{self.token}/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('<form method="post">', response.content.decode())

        self.contact.refresh_from_db()
        self.assertFalse(self.contact.unsubscribed)

    def test_get_after_opt_out_confirms_state(self):
        self.client.post(f'/u/{self.token}/')
        response = self.client.get(f'/u/{self.token}/')

        body = response.content.decode()
        self.assertIn('unsubscribed', body.lower())
        self.assertNotIn('<form method="post">', body)

    def test_repeat_post_is_harmless(self):
        self.client.post(f'/u/{self.token}/')
        first_at = Contact.objects.get(pk=self.contact.pk).unsubscribed_at

        response = self.client.post(f'/u/{self.token}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contact.objects.get(pk=self.contact.pk).unsubscribed_at, first_at)

    def test_unknown_token_is_not_an_error_page(self):
        response = self.client.get('/u/not-a-real-token/')
        self.assertEqual(response.status_code, 404)
        self.assertIn('no longer valid', response.content.decode())

    def test_opt_out_also_stops_the_drip(self):
        """
        Campaign sends and the AI drip are separate mechanisms. An opt-out that
        only stopped one would keep mailing someone who asked to be left alone.
        """
        self.client.post(f'/u/{self.token}/')
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.drip_sequence_stopped)

    def test_opt_out_is_recorded_on_the_timeline(self):
        self.client.post(f'/u/{self.token}/')
        self.assertEqual(
            self.contact.log_entries.filter(summary__icontains='unsubscribed').count(), 1,
        )

    def test_requires_no_login(self):
        """Recipients are not users. If this needs auth, nobody can ever opt out."""
        response = self.client.get(f'/u/{self.token}/')
        self.assertEqual(response.status_code, 200)


@override_settings(BASE_URL='https://wvvy.pro')
class SendSuppressionTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('suppress')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        self.variant = EmailVariant.objects.create(
            campaign=self.campaign, workspace=self.ws, label='01-a',
            subject_line='The architects behind Casa by Pend.',
            body='Body text.\n\nUnsubscribe: {{unsubscribe_url}}\n',
            body_html='<!DOCTYPE html><html><body><p>Body</p>'
                      '<a href="{{unsubscribe_url}}">Unsubscribe</a></body></html>',
            status='active',
        )
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )
        self.cfg = HeatSettings.get_for_workspace(self.ws)
        self.cfg.resend_api_key = 're_test_key'
        self.cfg.from_email = 'Nicholas D <Nicholas.D@e.pendholdings.com>'
        self.cfg.save()

    def test_variant_send_refuses_an_unsubscribed_contact(self):
        from crm.views import _send_variant_outreach

        self.contact.unsubscribed = True
        self.contact.save(update_fields=['unsubscribed'])

        with patch('crm.services.resend.send') as mock_send:
            ok, reason = _send_variant_outreach(
                self.contact, self.ws, self.user, self.cfg, self.campaign,
            )

        self.assertFalse(ok)
        self.assertEqual(reason, 'unsubscribed')
        mock_send.assert_not_called()

    def test_variant_send_carries_the_headers_and_a_real_link(self):
        from crm.views import _send_variant_outreach

        with patch('crm.services.resend.send') as mock_send:
            ok, reason = _send_variant_outreach(
                self.contact, self.ws, self.user, self.cfg, self.campaign,
            )

        self.assertTrue(ok, reason)
        kwargs = mock_send.call_args.kwargs

        self.assertEqual(kwargs['headers']['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')
        self.assertIn('List-Unsubscribe', kwargs['headers'])

        # The footer placeholder must be gone from both parts. Literal braces in a
        # delivered email are worse than no link at all.
        self.assertNotIn('{{unsubscribe_url}}', kwargs['html'])
        self.assertNotIn('{{unsubscribe_url}}', kwargs['text'])
        self.assertIn('https://wvvy.pro/u/', kwargs['html'])
        self.assertIn('https://wvvy.pro/u/', kwargs['text'])

    def test_footer_link_is_attributed_to_the_send(self):
        """
        Without the send token the per-variant unsubscribe rate cannot be computed,
        which is half the point of running an A/B test.
        """
        from crm.models import VariantSend
        from crm.views import _send_variant_outreach

        with patch('crm.services.resend.send') as mock_send:
            _send_variant_outreach(self.contact, self.ws, self.user, self.cfg, self.campaign)

        send = VariantSend.objects.get()
        self.assertIn(f'?s={send.open_tracking_token}', mock_send.call_args.kwargs['html'])

    def test_clicking_that_link_marks_the_send_as_unsubscribed(self):
        from crm.models import VariantSend
        from crm.views import _send_variant_outreach

        with patch('crm.services.resend.send'):
            _send_variant_outreach(self.contact, self.ws, self.user, self.cfg, self.campaign)

        send = VariantSend.objects.get()
        token = Contact.objects.get(pk=self.contact.pk).unsubscribe_token
        self.client.post(f'/u/{token}/?s={send.open_tracking_token}')

        send.refresh_from_db()
        self.assertTrue(send.unsubscribed)
        self.assertIsNotNone(send.unsubscribed_at)

    def test_workspace_invite_has_no_unsubscribe_header(self):
        """
        A team invite is not commercial email. Offering "unsubscribe" on it would
        let a colleague opt out of transactional mail they need.
        """
        import inspect
        from crm import views

        source = inspect.getsource(views.workspace_invite)
        self.assertNotIn('unsub', source.lower())


@override_settings(BASE_URL='https://wvvy.pro')
class HopperSuppressionTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('hopper')
        self.cfg = HeatSettings.get_for_workspace(self.ws)
        self.cfg.resend_api_key = 're_test_key'
        self.cfg.cold_lead_emails_per_day = 10
        self.cfg.save()

    def test_opt_outs_do_not_trip_the_systemic_failure_guard(self):
        """
        The drain stops early if the first few sends fail with nothing succeeding,
        on the assumption that sending itself is broken. A batch that happens to
        open with unsubscribed leads must not look like that.
        """
        from crm.services.hopper import _PER_CONTACT_REASONS

        self.assertIn('unsubscribed', _PER_CONTACT_REASONS)
