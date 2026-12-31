"""
Tests for bounce and spam-complaint suppression via the Resend webhook.

Run with: python manage.py test crm.tests.test_bounce_suppression
"""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from crm.models import (Campaign, Contact, EmailVariant, HeatSettings, VariantSend,
                        Workspace, WorkspaceMembership)
from crm.unsubscribe import suppressed_reason

User = get_user_model()

WEBHOOK_URL = '/api/webhook/resend/'


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _event(event_type, *, to, email_id='resend-abc', contact_pk=None, bounce=None):
    data = {
        'email_id': email_id,
        'to': [to],
        'subject': 'The architects behind Casa by Pend.',
    }
    if contact_pk is not None:
        data['tags'] = {'model_type': 'contact', 'object_id': str(contact_pk)}
    if bounce is not None:
        data['bounce'] = bounce
    return {'type': event_type, 'created_at': '2026-08-06T18:00:00.000Z', 'data': data}


class BounceTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('bounce')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )

    def _post(self, payload):
        return self.client.post(
            WEBHOOK_URL, data=json.dumps(payload), content_type='application/json',
        )

    def test_permanent_bounce_suppresses_the_address(self):
        response = self._post(_event(
            'email.bounced', to='dana@example.com', contact_pk=self.contact.pk,
            bounce={'type': 'Permanent', 'subType': 'General',
                    'message': 'mailbox unavailable'},
        ))
        self.assertEqual(response.status_code, 200)

        self.contact.refresh_from_db()
        self.assertTrue(self.contact.email_bounced)
        self.assertIsNotNone(self.contact.email_bounced_at)
        self.assertIn('mailbox unavailable', self.contact.email_bounce_reason)
        self.assertEqual(suppressed_reason(self.contact), 'email_bounced')

    def test_temporary_bounce_does_not_suppress(self):
        """
        A full mailbox or a server having a bad afternoon is not a reason to stop
        mailing a real prospect for good.
        """
        self._post(_event(
            'email.bounced', to='dana@example.com', contact_pk=self.contact.pk,
            bounce={'type': 'Temporary', 'subType': 'MailboxFull',
                    'message': 'mailbox full'},
        ))

        self.contact.refresh_from_db()
        self.assertFalse(self.contact.email_bounced)
        self.assertIsNone(suppressed_reason(self.contact))
        # Still recorded, so a pattern of soft bounces is visible.
        self.assertEqual(
            self.contact.log_entries.filter(summary__icontains='soft bounce').count(), 1,
        )

    def test_bounce_is_recorded_on_the_timeline(self):
        self._post(_event(
            'email.bounced', to='dana@example.com', contact_pk=self.contact.pk,
            bounce={'type': 'Permanent', 'subType': 'Suppressed', 'message': 'on list'},
        ))
        entry = self.contact.log_entries.get()
        self.assertIn('Hard bounce', entry.summary)
        self.assertIn('suppressed', entry.summary.lower())

    def test_a_bounce_with_no_tags_is_matched_by_address(self):
        """
        Drip sends and AI replies set no tags, so the address is the only handle on
        the contact for those events.
        """
        self._post(_event(
            'email.bounced', to='dana@example.com',
            bounce={'type': 'Permanent', 'subType': 'General', 'message': 'no such user'},
        ))
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.email_bounced)

    def test_an_unknown_recipient_is_ignored_quietly(self):
        response = self._post(_event(
            'email.bounced', to='nobody@example.com',
            bounce={'type': 'Permanent', 'subType': 'General', 'message': 'x'},
        ))
        # 200 so Resend does not retry an event we have no use for.
        self.assertEqual(response.status_code, 200)

    def test_the_same_address_in_two_workspaces_is_suppressed_in_both(self):
        """
        A mailbox that permanently rejects mail rejects it for everyone, so every
        copy of the address should stop being mailed.
        """
        other_ws, _ = _make_workspace('other')
        twin = Contact.objects.create(
            workspace=other_ws, name='Dana Elsewhere', email='dana@example.com',
        )

        self._post(_event(
            'email.bounced', to='dana@example.com',
            bounce={'type': 'Permanent', 'subType': 'General', 'message': 'gone'},
        ))

        self.contact.refresh_from_db()
        twin.refresh_from_db()
        self.assertTrue(self.contact.email_bounced)
        self.assertTrue(twin.email_bounced)

    def test_repeat_bounce_keeps_the_first_reason(self):
        first = {'type': 'Permanent', 'subType': 'General', 'message': 'first reason'}
        self._post(_event('email.bounced', to='dana@example.com',
                          contact_pk=self.contact.pk, bounce=first))
        second = {'type': 'Permanent', 'subType': 'General', 'message': 'second reason'}
        self._post(_event('email.bounced', to='dana@example.com',
                          contact_pk=self.contact.pk, bounce=second))

        self.contact.refresh_from_db()
        self.assertIn('first reason', self.contact.email_bounce_reason)


class ComplaintTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('complaint')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )

    def _post(self, payload):
        return self.client.post(
            WEBHOOK_URL, data=json.dumps(payload), content_type='application/json',
        )

    def test_complaint_suppresses_and_also_opts_out(self):
        """
        A complaint is at least as strong as using the unsubscribe link, so any
        path that only checks `unsubscribed` must honour it too.
        """
        self._post(_event('email.complained', to='dana@example.com',
                          contact_pk=self.contact.pk))

        self.contact.refresh_from_db()
        self.assertTrue(self.contact.complained)
        self.assertTrue(self.contact.unsubscribed)
        self.assertTrue(self.contact.drip_sequence_stopped)
        self.assertIsNotNone(self.contact.complained_at)

    def test_complaint_is_the_reason_reported(self):
        """The reason on a skipped send should say what actually happened."""
        self._post(_event('email.complained', to='dana@example.com',
                          contact_pk=self.contact.pk))
        self.contact.refresh_from_db()
        self.assertEqual(suppressed_reason(self.contact), 'spam_complaint')

    def test_complaint_is_recorded_on_the_timeline(self):
        self._post(_event('email.complained', to='dana@example.com',
                          contact_pk=self.contact.pk))
        self.assertEqual(
            self.contact.log_entries.filter(summary__icontains='spam').count(), 1,
        )


@override_settings(BASE_URL='https://wvvy.pro')
class SendAfterSuppressionTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('aftermath')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        self.variant = EmailVariant.objects.create(
            campaign=self.campaign, workspace=self.ws, label='01-a',
            subject_line='Subject', body='Body {{unsubscribe_url}}', status='active',
        )
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )
        self.cfg = HeatSettings.get_for_workspace(self.ws)
        self.cfg.resend_api_key = 're_test_key'
        self.cfg.save()

    def _send(self):
        from crm.views import _send_variant_outreach
        with patch('crm.services.resend.send', return_value={'id': 'resend-xyz'}) as mock:
            ok, reason = _send_variant_outreach(
                self.contact, self.ws, self.user, self.cfg, self.campaign,
            )
        return ok, reason, mock

    def test_the_resend_id_is_stored_so_events_can_be_attributed(self):
        ok, reason, _ = self._send()
        self.assertTrue(ok, reason)
        self.assertEqual(VariantSend.objects.get().resend_email_id, 'resend-xyz')

    def test_a_bounce_flags_the_exact_send_it_belongs_to(self):
        self._send()
        self.client.post(
            WEBHOOK_URL,
            data=json.dumps(_event(
                'email.bounced', to='dana@example.com', email_id='resend-xyz',
                contact_pk=self.contact.pk,
                bounce={'type': 'Permanent', 'subType': 'General', 'message': 'gone'},
            )),
            content_type='application/json',
        )
        send = VariantSend.objects.get()
        self.assertTrue(send.bounced)
        self.assertIsNotNone(send.bounced_at)

    def test_a_bounced_contact_is_not_emailed_again(self):
        self._send()
        self.contact.email_bounced = True
        self.contact.save(update_fields=['email_bounced'])

        # unique_together on (variant, contact) would block a second send anyway,
        # so use a fresh variant to prove suppression is what stops it.
        EmailVariant.objects.filter(pk=self.variant.pk).update(status='paused')
        EmailVariant.objects.create(
            campaign=self.campaign, workspace=self.ws, label='02-a',
            subject_line='Second', body='Body', status='active',
        )

        ok, reason, mock = self._send()
        self.assertFalse(ok)
        self.assertEqual(reason, 'email_bounced')
        mock.assert_not_called()

    def test_bounces_do_not_abort_a_hopper_run(self):
        from crm.services.hopper import _PER_CONTACT_REASONS
        self.assertIn('email_bounced', _PER_CONTACT_REASONS)
        self.assertIn('spam_complaint', _PER_CONTACT_REASONS)


class WebhookSecurityTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('security')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
        )
        self.cfg = HeatSettings.get_for_workspace(self.ws)
        self.cfg.resend_webhook_secret = 'whsec_dGVzdHNlY3JldA=='
        self.cfg.save()

    def test_a_bad_signature_cannot_suppress_a_contact(self):
        """
        Without this, anyone who knows the URL could wipe out a workspace's list by
        posting fake bounces.
        """
        response = self.client.post(
            WEBHOOK_URL,
            data=json.dumps(_event(
                'email.bounced', to='dana@example.com', contact_pk=self.contact.pk,
                bounce={'type': 'Permanent', 'subType': 'General', 'message': 'x'},
            )),
            content_type='application/json',
            HTTP_SVIX_ID='msg_1', HTTP_SVIX_TIMESTAMP='1', HTTP_SVIX_SIGNATURE='v1,bogus',
        )
        self.assertEqual(response.status_code, 400)

        self.contact.refresh_from_db()
        self.assertFalse(self.contact.email_bounced)

    def test_a_genuine_signature_is_accepted(self):
        """
        The counterpart to the test above, and the more dangerous direction to get
        wrong: if verification rejected real requests, every bounce would be
        dropped and nothing would look broken.
        """
        import base64, hashlib, hmac

        payload = json.dumps(_event(
            'email.bounced', to='dana@example.com', contact_pk=self.contact.pk,
            bounce={'type': 'Permanent', 'subType': 'General', 'message': 'gone'},
        ))
        svix_id, svix_ts = 'msg_2xyz', '1754500000'
        key = base64.b64decode(self.cfg.resend_webhook_secret.split('_', 1)[1])
        signed = f'{svix_id}.{svix_ts}.{payload}'.encode()
        digest = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()

        response = self.client.post(
            WEBHOOK_URL, data=payload, content_type='application/json',
            HTTP_SVIX_ID=svix_id, HTTP_SVIX_TIMESTAMP=svix_ts,
            HTTP_SVIX_SIGNATURE=f'v1,{digest}',
        )
        self.assertEqual(response.status_code, 200)

        self.contact.refresh_from_db()
        self.assertTrue(self.contact.email_bounced)

    def test_the_webhook_id_header_spelling_is_also_accepted(self):
        """Svix sends `webhook-*`; older senders use `svix-*`. Both must work."""
        import base64, hashlib, hmac

        payload = json.dumps(_event('email.complained', to='dana@example.com',
                                    contact_pk=self.contact.pk))
        wid, wts = 'msg_3abc', '1754500001'
        key = base64.b64decode(self.cfg.resend_webhook_secret.split('_', 1)[1])
        digest = base64.b64encode(
            hmac.new(key, f'{wid}.{wts}.{payload}'.encode(), hashlib.sha256).digest()
        ).decode()

        response = self.client.post(
            WEBHOOK_URL, data=payload, content_type='application/json',
            HTTP_WEBHOOK_ID=wid, HTTP_WEBHOOK_TIMESTAMP=wts,
            HTTP_WEBHOOK_SIGNATURE=f'v1,{digest}',
        )
        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.complained)

    def test_an_unhandled_event_type_is_accepted_and_ignored(self):
        response = self.client.post(
            WEBHOOK_URL,
            data=json.dumps(_event('email.delivery_delayed', to='dana@example.com')),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertFalse(self.contact.email_bounced)

    def test_malformed_json_does_not_error(self):
        """A non-2xx makes Resend retry a payload we can never process."""
        response = self.client.post(
            WEBHOOK_URL, data='not json', content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
