"""
Tests for the ways someone gets a session: Google, Microsoft, and an emailed link.

The cases worth having here are the ones where being wrong is quiet. An invite gate
that a new provider forgets to call lets strangers in and looks like nothing. A
tenant check that passes anyone's Microsoft account looks like a working login. A
sign-in link that a mail scanner can spend looks like a flaky feature. Each of those
has a test below.

Run with: python manage.py test crm.tests.test_auth
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from crm import authflow
from crm.models import (HeatSettings, InvitedEmail, LoginToken, Workspace,
                        WorkspaceMembership)

User = get_user_model()

MS_SETTINGS = dict(
    MICROSOFT_LOGIN_CLIENT_ID='client-abc',
    MICROSOFT_LOGIN_CLIENT_SECRET='secret-abc',
    MICROSOFT_TENANT_ID='26737736-66d3-4e6b-b8b5-742026d5f0b3',
    SITE_URL='https://wvvy.pro',
)


def _make_workspace(name='acme'):
    owner = User.objects.create_user(username=f'owner_{name}', email=f'owner@{name}.com',
                                     password='x')
    ws = Workspace.objects.create(name=name, owner=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role='owner')
    return ws, owner


def _id_token(claims):
    """A JWT-shaped string whose payload decodes to `claims`."""
    import base64
    import json

    def segment(data):
        raw = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        return raw.rstrip('=')

    return f"{segment({'alg': 'RS256'})}.{segment(claims)}.signature-not-checked"


class _FakeResponse:
    def __init__(self, payload, ok=True):
        self._payload = payload
        self.ok = ok
        self.status_code = 200 if ok else 400
        self.text = str(payload)

    def json(self):
        return self._payload


# ── The shared gate ────────────────────────────────────────────────────────────

class InviteGateTests(TestCase):
    """
    Every route goes through is_allowed, so this is the one place access is decided.
    """

    def test_uninvited_address_is_refused(self):
        self.assertFalse(authflow.is_allowed('stranger@example.com'))

    def test_invited_address_is_allowed(self):
        InvitedEmail.objects.create(email='guest@pendholdings.com')
        self.assertTrue(authflow.is_allowed('guest@pendholdings.com'))

    def test_invite_match_ignores_case(self):
        InvitedEmail.objects.create(email='Guest@PendHoldings.com')
        self.assertTrue(authflow.is_allowed('guest@pendholdings.com'))

    @override_settings(MASTER_EMAIL='boss@wvvystudio.com')
    def test_master_bypasses_the_invite_list(self):
        self.assertTrue(authflow.is_allowed('boss@wvvystudio.com'))

    @override_settings(MASTER_EMAIL='')
    def test_blank_master_setting_does_not_admit_blank_addresses(self):
        """
        A deployment with MASTER_EMAIL unset must not treat '' as the master, or an
        empty address from a provider becomes an administrator.
        """
        self.assertFalse(authflow.is_allowed(''))
        self.assertFalse(authflow.is_master(''))


class CompleteLoginTests(TestCase):
    """The part after identity is established, shared by all three routes."""

    def setUp(self):
        self.ws, _ = _make_workspace()

    def test_invited_user_is_created_and_lands_in_their_workspace(self):
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws,
                                    role='member')

        response = self.client.post('/auth/link/', {'email': 'x@y.com'})  # warm session
        request = response.wsgi_request
        result = authflow.complete_login(request, 'Dana@PendHoldings.com',
                                         name='Dana Reed', provider='test')

        self.assertEqual(result.url, '/')
        user = User.objects.get(username='dana@pendholdings.com')
        self.assertEqual(user.email, 'dana@pendholdings.com')
        self.assertEqual(user.first_name, 'Dana')
        self.assertEqual(user.last_name, 'Reed')
        self.assertTrue(
            WorkspaceMembership.objects.filter(workspace=self.ws, user=user).exists())

    def test_the_same_address_from_two_providers_is_one_account(self):
        """
        Someone may hold both a Google and a Microsoft identity on one address. Both
        must reach the same user, or their workspace and history fork in two.
        """
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws)

        for provider in ('google', 'microsoft'):
            request = self.client.get('/auth/login/').wsgi_request
            authflow.complete_login(request, 'dana@pendholdings.com', provider=provider)

        self.assertEqual(User.objects.filter(username='dana@pendholdings.com').count(), 1)

    def test_membership_is_repaired_for_a_user_who_already_exists(self):
        """
        A user record can outlive a missing membership — an earlier attempt that got
        as far as creating the user and no further. With a valid invite on the table
        that should resolve itself rather than dead-end.
        """
        User.objects.create_user(username='dana@pendholdings.com',
                                 email='dana@pendholdings.com', password='x')
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws,
                                    role='admin')

        request = self.client.get('/auth/login/').wsgi_request
        result = authflow.complete_login(request, 'dana@pendholdings.com', provider='test')

        self.assertEqual(result.url, '/')
        membership = WorkspaceMembership.objects.get(user__username='dana@pendholdings.com')
        self.assertEqual(membership.role, 'admin')

    def test_invited_with_no_workspace_is_told_so(self):
        InvitedEmail.objects.create(email='nobody@pendholdings.com', workspace=None)

        request = self.client.get('/auth/login/').wsgi_request
        result = authflow.complete_login(request, 'nobody@pendholdings.com', provider='test')

        self.assertEqual(result.url, '/auth/login/')
        self.assertEqual(request.session['login_error'], authflow.NO_WORKSPACE)

    def test_two_memberships_go_to_the_picker(self):
        other, _ = _make_workspace('beta')
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws)
        user = User.objects.create_user(username='dana@pendholdings.com',
                                        email='dana@pendholdings.com', password='x')
        WorkspaceMembership.objects.create(workspace=self.ws, user=user, role='member')
        WorkspaceMembership.objects.create(workspace=other, user=user, role='member')

        request = self.client.get('/auth/login/').wsgi_request
        result = authflow.complete_login(request, 'dana@pendholdings.com', provider='test')

        self.assertEqual(result.url, '/workspaces/')


# ── Microsoft ──────────────────────────────────────────────────────────────────

@override_settings(**MS_SETTINGS)
class MicrosoftStartTests(TestCase):

    def test_redirects_to_the_configured_tenant_only(self):
        """
        The authority carries the tenant id, not `common` or `organizations`. That is
        what stops every Microsoft directory on earth from reaching the login.
        """
        response = self.client.get('/auth/microsoft/')

        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/{MS_SETTINGS['MICROSOFT_TENANT_ID']}/oauth2/v2.0/authorize",
                      response.url)
        self.assertNotIn('/common/', response.url)
        self.assertNotIn('/organizations/', response.url)

    def test_sends_pkce_and_state(self):
        response = self.client.get('/auth/microsoft/')

        self.assertIn('code_challenge_method=S256', response.url)
        self.assertIn('code_challenge=', response.url)
        self.assertTrue(self.client.session['ms_login_state'])
        self.assertTrue(self.client.session['ms_code_verifier'])

    def test_pkce_challenge_is_the_hash_of_the_stored_verifier(self):
        """A challenge that isn't derived from the verifier would make PKCE decorative."""
        import base64
        import hashlib
        from urllib.parse import parse_qs, urlparse

        response = self.client.get('/auth/microsoft/')
        sent = parse_qs(urlparse(response.url).query)['code_challenge'][0]

        verifier = self.client.session['ms_code_verifier']
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        self.assertEqual(sent, expected)

    @override_settings(MICROSOFT_LOGIN_CLIENT_ID='', MICROSOFT_LOGIN_CLIENT_SECRET='',
                       MICROSOFT_TENANT_ID='')
    def test_unconfigured_says_so_instead_of_failing_at_microsoft(self):
        response = self.client.get('/auth/microsoft/')

        self.assertEqual(response.url, '/auth/login/')
        self.assertIn('not configured', self.client.session['login_error'])

    @override_settings(MICROSOFT_LOGIN_CLIENT_ID='', MICROSOFT_LOGIN_CLIENT_SECRET='',
                       MICROSOFT_TENANT_ID='')
    def test_button_is_hidden_when_unconfigured(self):
        response = self.client.get('/auth/login/')
        self.assertNotContains(response, '/auth/microsoft/')

    def test_button_is_offered_when_configured(self):
        response = self.client.get('/auth/login/')
        self.assertContains(response, '/auth/microsoft/')


@override_settings(**MS_SETTINGS)
class MicrosoftCallbackTests(TestCase):

    def setUp(self):
        self.ws, _ = _make_workspace()
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws,
                                    role='member')

    def _start(self):
        """Run the redirect so session state and verifier exist, and return the state."""
        self.client.get('/auth/microsoft/')
        return self.client.session['ms_login_state']

    def _callback(self, claims, state=None, **extra):
        token = _id_token(claims)
        with patch('crm.views.requests.post',
                   return_value=_FakeResponse({'id_token': token})) as post:
            response = self.client.get('/auth/microsoft/callback/', {
                'code': 'auth-code', 'state': state, **extra,
            })
        return response, post

    def test_signs_in_a_tenant_member(self):
        state = self._start()

        response, post = self._callback({
            'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
            'email': 'dana@pendholdings.com',
            'name': 'Dana Reed',
        }, state=state)

        self.assertEqual(response.url, '/')
        self.assertEqual(int(self.client.session['_auth_user_id']),
                         User.objects.get(username='dana@pendholdings.com').pk)
        # The exchange must go to the tenant's token endpoint, not a shared one.
        self.assertIn(MS_SETTINGS['MICROSOFT_TENANT_ID'], post.call_args.args[0])

    def test_upn_is_used_when_there_is_no_email_claim(self):
        """Work accounts without a mail attribute carry the address in preferred_username."""
        state = self._start()

        response, _ = self._callback({
            'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
            'preferred_username': 'dana@pendholdings.com',
        }, state=state)

        self.assertEqual(response.url, '/')

    def test_another_tenant_is_refused(self):
        """
        The authority already restricts this, so reaching the check means something
        upstream changed — which is exactly when it needs to hold.
        """
        state = self._start()

        response, _ = self._callback({
            'tid': '99999999-0000-0000-0000-000000000000',
            'email': 'dana@pendholdings.com',
        }, state=state)

        self.assertEqual(response.url, '/auth/login/')
        self.assertIn('different organisation', self.client.session['login_error'])
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_uninvited_tenant_member_is_refused(self):
        """Being in the directory is not the same as having been invited to the app."""
        state = self._start()

        response, _ = self._callback({
            'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
            'email': 'someone.else@pendholdings.com',
        }, state=state)

        self.assertEqual(response.url, '/auth/login/')
        self.assertEqual(self.client.session['login_error'], authflow.NOT_INVITED)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_mismatched_state_is_refused(self):
        self._start()

        response, _ = self._callback({
            'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
            'email': 'dana@pendholdings.com',
        }, state='not-the-state-we-issued')

        self.assertEqual(response.url, '/auth/login/')
        self.assertIn('could not be verified', self.client.session['login_error'])
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_callback_without_a_started_flow_is_refused(self):
        """No session state means this is not the continuation of anything."""
        response, _ = self._callback({
            'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
            'email': 'dana@pendholdings.com',
        }, state='invented')

        self.assertEqual(response.url, '/auth/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_state_is_not_reusable(self):
        """A replayed callback must not sign anyone in a second time."""
        state = self._start()
        self._callback({'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
                        'email': 'dana@pendholdings.com'}, state=state)
        self.client.logout()

        response, _ = self._callback({'tid': MS_SETTINGS['MICROSOFT_TENANT_ID'],
                                      'email': 'dana@pendholdings.com'}, state=state)

        self.assertEqual(response.url, '/auth/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_declined_consent_is_reported(self):
        self._start()

        response = self.client.get('/auth/microsoft/callback/', {
            'error': 'access_denied',
            'error_description': 'The user declined to consent.',
        })

        self.assertEqual(response.url, '/auth/login/')
        self.assertIn('declined', self.client.session['login_error'])

    def test_failed_token_exchange_is_reported(self):
        state = self._start()

        with patch('crm.views.requests.post', return_value=_FakeResponse(
                {'error': 'invalid_client',
                 'error_description': 'Client secret expired.'}, ok=False)):
            response = self.client.get('/auth/microsoft/callback/',
                                       {'code': 'c', 'state': state})

        self.assertEqual(response.url, '/auth/login/')
        self.assertIn('Client secret expired', self.client.session['login_error'])
        self.assertNotIn('_auth_user_id', self.client.session)


# ── Emailed sign-in links ──────────────────────────────────────────────────────

@override_settings(SITE_URL='https://wvvy.pro', AUTH_RESEND_API_KEY='re_test',
                   AUTH_FROM_EMAIL='WVVYReach <login@wvvy.pro>',
                   MAGIC_LINK_TTL_MINUTES=15, MAGIC_LINK_MAX_PER_HOUR=5)
class MagicLinkRequestTests(TestCase):

    def setUp(self):
        self.ws, _ = _make_workspace()
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws,
                                    role='member')

    def test_invited_address_gets_a_link(self):
        with patch('crm.services.resend.send') as send:
            response = self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(LoginToken.objects.count(), 1)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], 're_test')
        self.assertEqual(send.call_args.kwargs['to'], ['dana@pendholdings.com'])
        self.assertEqual(send.call_args.kwargs['from_addr'], 'WVVYReach <login@wvvy.pro>')
        self.assertIn('https://wvvy.pro/auth/link/', send.call_args.kwargs['text'])

    def test_the_raw_token_is_never_stored(self):
        """
        A login table holding usable secrets turns any read of the database into a
        set of credentials.
        """
        with patch('crm.services.resend.send') as send:
            self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        raw = send.call_args.kwargs['text'].split('/auth/link/')[1].split('/')[0]
        token = LoginToken.objects.get()
        self.assertNotIn(raw, token.token_hash)
        self.assertEqual(token.token_hash, LoginToken.hash_token(raw))

    def test_uninvited_address_gets_the_same_page_and_no_mail(self):
        """
        Saying "no such account" here would turn the form into a way to test which
        addresses have access.
        """
        with patch('crm.services.resend.send'):
            invited = self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})
        with patch('crm.services.resend.send') as send_stranger:
            stranger = self.client.post('/auth/link/', {'email': 'nobody@example.com'})

        self.assertEqual(stranger.status_code, invited.status_code)
        self.assertTemplateUsed(stranger, 'crm/magic_link_sent.html')
        # The two pages differ only where each echoes back the address it was given.
        self.assertEqual(
            stranger.content.replace(b'nobody@example.com', b'ADDRESS'),
            invited.content.replace(b'dana@pendholdings.com', b'ADDRESS'),
        )
        self.assertEqual(send_stranger.call_count, 0)
        self.assertFalse(LoginToken.objects.filter(email='nobody@example.com').exists())

    def test_requests_are_capped_per_address(self):
        with patch('crm.services.resend.send') as send:
            for _ in range(7):
                self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertEqual(send.call_count, 5)
        self.assertEqual(LoginToken.objects.count(), 5)

    def test_the_cap_only_counts_the_last_hour(self):
        with patch('crm.services.resend.send'):
            for _ in range(5):
                self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})
        LoginToken.objects.update(created_at=timezone.now() - timedelta(hours=2))

        with patch('crm.services.resend.send') as send:
            self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertEqual(send.call_count, 1)

    def test_a_failed_send_leaves_no_live_token(self):
        """A token nobody received is a live secret with no purpose."""
        with patch('crm.services.resend.send', side_effect=RuntimeError('domain not verified')):
            response = self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(LoginToken.objects.count(), 0)

    def test_a_malformed_address_is_rejected_outright(self):
        with patch('crm.services.resend.send') as send:
            response = self.client.post('/auth/link/', {'email': 'not-an-email'})

        self.assertContains(response, 'valid email address')
        self.assertEqual(send.call_count, 0)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get('/auth/link/').status_code, 405)

    @override_settings(AUTH_RESEND_API_KEY='')
    def test_falls_back_to_the_inviting_workspace_key(self):
        HeatSettings.objects.create(workspace=self.ws, resend_api_key='re_workspace')

        with patch('crm.services.resend.send') as send:
            self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertEqual(send.call_args.args[0], 're_workspace')

    @override_settings(AUTH_RESEND_API_KEY='')
    def test_no_key_anywhere_is_reported_rather_than_swallowed(self):
        """
        This failure is the same for every address, so naming it leaks nothing — and
        silence would leave an admin watching a queue that never moves.
        """
        response = self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertContains(response, 'not configured')
        self.assertEqual(LoginToken.objects.count(), 0)


@override_settings(MAGIC_LINK_TTL_MINUTES=15)
class LoginEmailTests(TestCase):
    """
    The message itself, which is the only thing standing between an invited person
    and the app. Most of these guard against email-specific failures that look fine
    in a browser.
    """

    LINK = 'https://wvvy.pro/auth/link/tok-en-value/'

    def setUp(self):
        from crm.views import _login_link_parts
        self.subject, self.html, self.text = _login_link_parts(self.LINK, 15)

    def test_the_link_appears_in_both_parts(self):
        self.assertIn(self.LINK, self.html)
        self.assertIn(self.LINK, self.text)

    def test_the_html_offers_the_url_as_text_as_well_as_a_button(self):
        """
        Corporate gateways strip and rewrite buttons, and this address is the entire
        point of the message, so it has to survive as readable, copyable text — not
        only as an href somebody would have to view source to recover.
        """
        import re

        visible = ' '.join(re.sub(r'<[^>]+>', ' ', self.html).split())
        self.assertIn(self.LINK, visible)

    def test_the_plain_text_link_is_not_punctuated(self):
        """
        Clients auto-link by scanning whitespace-delimited runs, so a trailing full
        stop gets swallowed into the URL and the link 404s.
        """
        line = next(l for l in self.text.splitlines() if self.LINK in l)
        self.assertEqual(line.strip(), self.LINK)

    def test_the_expiry_is_stated_in_both_parts(self):
        self.assertIn('15 minutes', self.html)
        self.assertIn('15 minutes', self.text)

    def test_the_expiry_follows_the_setting(self):
        from crm.views import _login_link_parts

        with override_settings(MAGIC_LINK_TTL_MINUTES=45):
            _, html, text = _login_link_parts(self.LINK, 45)

        self.assertIn('45 minutes', html)
        self.assertIn('45 minutes', text)

    def test_the_preview_text_does_not_carry_the_link(self):
        """The inbox preview is visible before opening; it should say what, not where."""
        preheader = self.html.split('</div>')[0]
        self.assertIn('sign-in link', preheader)
        self.assertNotIn(self.LINK, preheader)

    def test_the_button_pads_the_cell_not_the_anchor(self):
        """
        Outlook renders with Word's engine and ignores padding on an inline-block
        anchor, which collapses the button into a coloured word.
        """
        self.assertIn('bgcolor="#00e8c8"', self.html)
        self.assertRegex(self.html, r'<td[^>]*bgcolor="#00e8c8"[^>]*padding:14px 34px')

    def test_nothing_is_loaded_from_the_network(self):
        """
        No images or webfonts: each is a request that can fail or be blocked in a
        message that has exactly one job.
        """
        self.assertNotIn('<img', self.html)
        self.assertNotIn('fonts.googleapis.com', self.html)
        self.assertNotIn('@import', self.html)

    def test_the_html_starts_at_the_doctype(self):
        """Template comments must not push whitespace ahead of the document."""
        self.assertTrue(self.html.startswith('<!DOCTYPE html>'), self.html[:60])

    def test_template_comments_do_not_reach_the_recipient(self):
        for leak in ('Outlook still', 'Deliberately absent', 'measures 2.51:1'):
            self.assertNotIn(leak, self.html)
        self.assertNotIn('Not a formality', self.text)

    def test_the_subject_says_what_it_is(self):
        self.assertEqual(self.subject, 'Your WVVYReach sign-in link')

    def test_the_send_is_not_tagged_for_tracking(self):
        """
        Click tracking rewrites the URL through a redirect, putting another hop — and
        another thing for a scanner to follow — in front of a single-use token.
        """
        ws, _ = _make_workspace('tracking')
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=ws)

        with override_settings(AUTH_RESEND_API_KEY='re_test', SITE_URL='https://wvvy.pro'):
            with patch('crm.services.resend.send') as send:
                self.client.post('/auth/link/', {'email': 'dana@pendholdings.com'})

        self.assertIsNone(send.call_args.kwargs.get('custom_variables'))


class CleanAddressTests(TestCase):
    """
    Whatever an admin pastes into the invite box has to come out as an address a login
    can match, or not at all. The production invite list holds a row for
    '<pablo@pendholdings.com' because the old code only called strip().
    """

    def test_a_pasted_display_name_is_reduced_to_the_address(self):
        from crm.views import _clean_address

        for pasted in ('Pablo <pablo@pendholdings.com>',
                       '<pablo@pendholdings.com>',
                       '  Pablo  <PABLO@Pendholdings.com>  ',
                       '"Pablo, P" <pablo@pendholdings.com>'):
            self.assertEqual(_clean_address(pasted), 'pablo@pendholdings.com', pasted)

    def test_a_bare_address_is_lower_cased_and_trimmed(self):
        from crm.views import _clean_address

        self.assertEqual(_clean_address('  Dana@PendHoldings.com '), 'dana@pendholdings.com')

    def test_junk_is_rejected_rather_than_stored(self):
        from crm.views import _clean_address

        for junk in ('', '   ', 'pablo', 'pablo@', '@pendholdings.com', 'pablo@localhost',
                     'a@b@c.com', 'pablo@.com', 'pablo@com.'):
            self.assertEqual(_clean_address(junk), '', repr(junk))

    def test_a_stray_space_is_repaired_rather_than_rejected(self):
        """
        parseaddr closes up 'pablo @domain', and that is the behaviour we want: it is
        unambiguously a slip, and rejecting it just makes the admin retype.
        """
        from crm.views import _clean_address

        self.assertEqual(_clean_address('pablo @pendholdings.com'), 'pablo@pendholdings.com')

    def test_the_endpoint_refuses_an_unusable_address(self):
        ws, owner = _make_workspace('junk')
        self.client.force_login(owner)
        session = self.client.session
        session['active_workspace_id'] = ws.pk
        session.save()

        response = self.client.post('/api/workspace/invite/',
                                    data='{"email": "not-an-address", "role": "member"}',
                                    content_type='application/json')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(InvitedEmail.objects.exists())

    def test_an_angle_bracketed_paste_is_stored_usably(self):
        """The bug that put '<pablo@pendholdings.com' in the invite list."""
        ws, owner = _make_workspace('brackets')
        self.client.force_login(owner)
        session = self.client.session
        session['active_workspace_id'] = ws.pk
        session.save()

        with override_settings(AUTH_RESEND_API_KEY='re_test', SITE_URL='https://wvvy.pro'):
            with patch('crm.services.resend.send'):
                self.client.post('/api/workspace/invite/',
                                 data='{"email": "<pablo@pendholdings.com>"}',
                                 content_type='application/json')

        self.assertTrue(InvitedEmail.objects.filter(email='pablo@pendholdings.com').exists())


@override_settings(SITE_URL='https://wvvy.pro', AUTH_RESEND_API_KEY='re_sys',
                   AUTH_FROM_EMAIL='WVVYReach <login@wvvy.pro>')
class InviteEmailTests(TestCase):

    def setUp(self):
        self.ws, self.owner = _make_workspace('invites')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _invite(self, email='dana@pendholdings.com', role='member'):
        with patch('crm.services.resend.send') as send:
            response = self.client.post(
                '/api/workspace/invite/',
                data=json.dumps({'email': email, 'role': role}),
                content_type='application/json')
        return response, send

    def test_the_invite_points_at_the_login_page_not_google(self):
        """
        Invitees now include people whose domain has no Google identity, so dropping
        them into Google's consent screen is a dead end.
        """
        response, send = self._invite()

        self.assertEqual(response.status_code, 200)
        html = send.call_args.kwargs['html']
        self.assertIn('https://wvvy.pro/auth/login/', html)
        self.assertNotIn('/auth/google/', html)

    def test_it_is_sent_from_the_system_address_not_the_campaign_sender(self):
        """
        This workspace mails campaigns as a salesperson at a client domain. An
        unexpected sign-in invitation from that address reads as phishing, and it is
        the wrong domain's reputation to spend on account mail.
        """
        from crm.models import HeatSettings

        HeatSettings.objects.create(workspace=self.ws, resend_api_key='re_ws',
                                    from_email='Nicholas D <Nicholas.D@e.pendholdings.com>')

        _, send = self._invite()

        self.assertEqual(send.call_args.kwargs['from_addr'], 'WVVYReach <login@wvvy.pro>')
        self.assertEqual(send.call_args.args[0], 're_sys')

    def test_it_carries_a_plain_text_part(self):
        _, send = self._invite()

        text = send.call_args.kwargs['text']
        self.assertIn('https://wvvy.pro/auth/login/', text)
        self.assertIn('dana@pendholdings.com', text)

    def test_it_names_the_address_that_was_invited(self):
        """
        The sign-in page asks for an address, and only one of someone's addresses was
        invited. Leaving them to guess is how an invite goes unused.
        """
        _, send = self._invite(email='dana@pendholdings.com')

        for part in ('html', 'text'):
            self.assertIn('dana@pendholdings.com', send.call_args.kwargs[part])

    def test_it_says_who_added_them_and_to_what(self):
        _, send = self._invite()

        for part in ('html', 'text'):
            body = send.call_args.kwargs[part]
            self.assertIn(self.ws.name, body)
            self.assertIn(self.owner.email, body)

    def test_it_spells_out_the_emailed_link_route(self):
        """The one route that works for every address, so it must be the instructions."""
        _, send = self._invite()

        self.assertIn('Email me a sign-in link', send.call_args.kwargs['text'])

    def test_re_inviting_sends_again(self):
        """How an admin recovers from a bounced or spam-foldered invite."""
        first, send_one = self._invite()
        second, send_two = self._invite()

        self.assertEqual(send_one.call_count, 1)
        self.assertEqual(send_two.call_count, 1)
        self.assertFalse(first.json()['resent'])
        self.assertTrue(second.json()['resent'])

    def test_a_send_failure_is_reported_rather_than_swallowed(self):
        """
        The old code caught everything and returned ok, so the admin was told
        "Invitation sent" whether or not anything left the building.
        """
        with patch('crm.services.resend.send', side_effect=RuntimeError('boom')):
            response = self.client.post(
                '/api/workspace/invite/',
                data='{"email": "dana@pendholdings.com"}',
                content_type='application/json')

        body = response.json()
        self.assertTrue(body['ok'])
        self.assertIn('dana@pendholdings.com', body['email_warning'])
        self.assertIn('failed to send', body['email_warning'])

    def test_the_invite_is_still_recorded_when_the_mail_fails(self):
        """An invite that was not delivered is still a working invite."""
        with patch('crm.services.resend.send', side_effect=RuntimeError('boom')):
            self.client.post('/api/workspace/invite/',
                             data='{"email": "dana@pendholdings.com"}',
                             content_type='application/json')

        self.assertTrue(InvitedEmail.objects.filter(email='dana@pendholdings.com').exists())

    def test_no_key_anywhere_is_reported_too(self):
        with override_settings(AUTH_RESEND_API_KEY=''):
            with patch('crm.services.resend.send') as send:
                response = self.client.post(
                    '/api/workspace/invite/',
                    data='{"email": "dana@pendholdings.com"}',
                    content_type='application/json')

        send.assert_not_called()
        self.assertIn('no Resend API key', response.json()['email_warning'])

    def test_it_falls_back_to_the_workspace_key_without_a_system_one(self):
        from crm.models import HeatSettings

        HeatSettings.objects.create(workspace=self.ws, resend_api_key='re_ws')

        with override_settings(AUTH_RESEND_API_KEY=''):
            with patch('crm.services.resend.send') as send:
                self.client.post('/api/workspace/invite/',
                                 data='{"email": "dana@pendholdings.com"}',
                                 content_type='application/json')

        self.assertEqual(send.call_args.args[0], 're_ws')

    def test_a_non_admin_cannot_invite(self):
        User = get_user_model()
        member = User.objects.create(username='member@x.com', email='member@x.com')
        WorkspaceMembership.objects.create(workspace=self.ws, user=member, role='member')
        self.client.force_login(member)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

        with patch('crm.services.resend.send') as send:
            response = self.client.post('/api/workspace/invite/',
                                        data='{"email": "dana@pendholdings.com"}',
                                        content_type='application/json')

        self.assertEqual(response.status_code, 403)
        send.assert_not_called()

    def test_an_invited_address_can_then_sign_in(self):
        """The invite and the gate have to agree on the address."""
        self._invite(email='Dana@PendHoldings.com')

        self.assertTrue(authflow.is_allowed('dana@pendholdings.com'))


class PendingInviteListTests(TestCase):
    """
    Settings showed only people who had already signed in, so an admin could not tell
    a slow invitee from an invite that never arrived.
    """

    def setUp(self):
        self.ws, self.owner = _make_workspace('pending')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_a_pending_invite_is_listed_with_a_resend_control(self):
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws,
                                    role='member')

        page = self.client.get('/settings/').content.decode()

        self.assertIn('dana@pendholdings.com', page)
        self.assertIn("hasn't signed in yet", page)
        self.assertIn('resendInvite(', page)

    def test_someone_who_has_signed_in_is_not_listed_twice(self):
        User = get_user_model()
        user = User.objects.create(username='dana@pendholdings.com',
                                   email='dana@pendholdings.com')
        WorkspaceMembership.objects.create(workspace=self.ws, user=user, role='member')
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws)

        page = self.client.get('/settings/').content.decode()

        self.assertNotIn("hasn't signed in yet", page)

    def test_another_workspaces_invites_are_not_shown(self):
        other, _ = _make_workspace('other')
        InvitedEmail.objects.create(email='stranger@example.com', workspace=other)

        page = self.client.get('/settings/').content.decode()

        self.assertNotIn('stranger@example.com', page)


@override_settings(SITE_URL='https://wvvy.pro', AUTH_RESEND_API_KEY='re_test',
                   MAGIC_LINK_TTL_MINUTES=15)
class MagicLinkConfirmTests(TestCase):

    def setUp(self):
        self.ws, _ = _make_workspace()
        InvitedEmail.objects.create(email='dana@pendholdings.com', workspace=self.ws,
                                    role='member')
        self.token, self.raw = LoginToken.issue('dana@pendholdings.com', ttl_minutes=15)

    def _url(self, raw=None):
        return f'/auth/link/{raw or self.raw}/'

    def test_get_shows_the_page_without_signing_in(self):
        """
        The whole reason for the extra click: mail scanners — Microsoft 365's Safe
        Links among them — fetch the URL before the recipient does. A GET that spent
        the token would hand the scanner the login and leave the person with an
        error.
        """
        response = self.client.get(self._url())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.token.refresh_from_db()
        self.assertIsNone(self.token.used_at)

    def test_prefetch_then_click_still_works(self):
        self.client.get(self._url())          # the scanner
        response = self.client.post(self._url())  # the person

        self.assertEqual(response.url, '/')
        self.assertIn('_auth_user_id', self.client.session)

    def test_post_signs_in_and_spends_the_token(self):
        response = self.client.post(self._url())

        self.assertEqual(response.url, '/')
        self.assertEqual(int(self.client.session['_auth_user_id']),
                         User.objects.get(username='dana@pendholdings.com').pk)
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.used_at)

    def test_a_token_works_only_once(self):
        self.client.post(self._url())
        self.client.logout()

        response = self.client.post(self._url())

        self.assertEqual(response.status_code, 410)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_an_expired_token_is_refused(self):
        LoginToken.objects.update(expires_at=timezone.now() - timedelta(minutes=1))

        response = self.client.post(self._url())

        self.assertEqual(response.status_code, 410)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_an_unknown_token_is_refused(self):
        response = self.client.post(self._url('not-a-real-token'))

        self.assertEqual(response.status_code, 410)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_using_one_link_retires_the_others(self):
        """
        Someone who clicks "email me a link" three times leaves two live secrets in
        their mailbox once the third has worked.
        """
        _, second_raw = LoginToken.issue('dana@pendholdings.com', ttl_minutes=15)

        self.client.post(self._url())
        self.client.logout()
        response = self.client.post(self._url(second_raw))

        self.assertEqual(response.status_code, 410)

    def test_an_invite_withdrawn_after_the_link_was_sent_is_honoured(self):
        """
        The gate is checked when the link is used, not only when it is sent, so
        revoking access closes the door on links already in flight.
        """
        InvitedEmail.objects.all().delete()

        response = self.client.post(self._url())

        self.assertEqual(response.url, '/auth/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_the_token_is_kept_out_of_the_referer(self):
        """
        The secret is in the path, so the page must not leak it onward.

        It must specifically not be no-referrer, which reads as the stricter choice
        and silently breaks the sign-in button: it is the one policy that also
        serialises a non-GET request's `Origin` header as `null`, which Django's CSRF
        check rejects. strict-origin sends host but never path, and keeps Origin.
        """
        response = self.client.get(self._url())

        self.assertContains(response, 'name="referrer" content="strict-origin"')
        self.assertNotContains(response, 'content="no-referrer"')


class LoginPageTests(TestCase):

    def test_the_email_form_is_always_offered(self):
        """It needs no OAuth registration, so it is the route that always works."""
        response = self.client.get('/auth/login/')
        self.assertContains(response, 'action="/auth/link/"')

    def test_an_authenticated_user_is_sent_home(self):
        user = User.objects.create_user(username='dana', email='dana@x.com', password='x')
        self.client.force_login(user)

        response = self.client.get('/auth/login/')

        self.assertEqual(response.url, '/')
