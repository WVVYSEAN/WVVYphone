"""
The opt-out token has to survive two callers minting it at once.

Whichever email is already in the recipient's inbox carries whichever token was
generated for it, so a second caller overwriting the field breaks the only link in
a commercial email that is legally required to work.
"""
from django.contrib.auth.models import User
from django.test import TestCase

from crm.models import Contact, Workspace


class EnsureUnsubscribeTokenTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user('owner', 'owner@example.com', 'pw')
        self.ws = Workspace.objects.create(name='WS', owner=owner)
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Lead', email='lead@example.com')

    def test_it_mints_a_token_on_first_use(self):
        token = self.contact.ensure_unsubscribe_token()
        self.assertTrue(token)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.unsubscribe_token, token)

    def test_it_returns_the_same_token_on_later_calls(self):
        first = self.contact.ensure_unsubscribe_token()
        self.assertEqual(self.contact.ensure_unsubscribe_token(), first)

    def test_two_callers_holding_their_own_copy_agree_on_one_token(self):
        # Two processes each loaded the contact before either had a token; this is
        # the shape of the 2026-08-25 overlap.
        a = Contact.objects.get(pk=self.contact.pk)
        b = Contact.objects.get(pk=self.contact.pk)

        token_a = a.ensure_unsubscribe_token()
        token_b = b.ensure_unsubscribe_token()

        self.assertEqual(token_a, token_b)

    def test_the_second_caller_does_not_overwrite_the_stored_token(self):
        a = Contact.objects.get(pk=self.contact.pk)
        b = Contact.objects.get(pk=self.contact.pk)

        token_a = a.ensure_unsubscribe_token()
        b.ensure_unsubscribe_token()

        self.contact.refresh_from_db()
        self.assertEqual(self.contact.unsubscribe_token, token_a)

    def test_a_token_already_in_a_sent_email_keeps_resolving(self):
        # What the recipient clicks must still find them afterwards.
        a = Contact.objects.get(pk=self.contact.pk)
        b = Contact.objects.get(pk=self.contact.pk)
        emailed_token = a.ensure_unsubscribe_token()
        b.ensure_unsubscribe_token()

        found = Contact.objects.filter(unsubscribe_token=emailed_token).first()
        self.assertEqual(found, self.contact)
