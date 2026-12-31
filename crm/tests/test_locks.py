"""
Tests for the advisory lock that keeps two senders from overlapping.

The failure this prevents is not a crash, it is a duplicate email, so the tests
assert on whether sending was attempted rather than on return codes alone.
"""
import contextlib
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from crm.models import Campaign, Contact, EmailVariant, HeatSettings, Workspace
from crm.services import hopper
from crm.services.locks import OUTREACH, _key, exclusive
from crm import sequences


def held_by_someone_else(name):
    """Stand-in for `exclusive` that reports the lock as already taken."""
    @contextlib.contextmanager
    def cm():
        yield False
    return cm()


class LockKeyTests(TestCase):
    def test_the_key_is_stable_across_calls(self):
        self.assertEqual(_key('crm.outreach.send'), _key('crm.outreach.send'))

    def test_different_names_get_different_keys(self):
        self.assertNotEqual(_key('a'), _key('b'))

    def test_the_key_fits_in_a_signed_64_bit_integer(self):
        # Postgres rejects anything wider.
        for name in ('crm.outreach.send', 'x', 'a much longer lock name than that'):
            self.assertLessEqual(_key(name), 2 ** 63 - 1)
            self.assertGreaterEqual(_key(name), -(2 ** 63))


class LockBehaviourTests(TestCase):
    def test_it_yields_true_when_the_backend_has_no_advisory_locks(self):
        # SQLite under test: the lock is a no-op that must not block anything.
        with exclusive(OUTREACH) as acquired:
            self.assertTrue(acquired)

    def test_it_is_reentrant_so_run_outreach_can_wrap_its_own_calls(self):
        with exclusive(OUTREACH) as outer:
            with exclusive(OUTREACH) as inner:
                self.assertTrue(outer)
                self.assertTrue(inner)

    def test_a_held_lock_reports_false_rather_than_blocking(self):
        with patch('crm.services.locks.connection') as conn:
            conn.vendor = 'postgresql'
            cur = conn.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = (False,)
            with exclusive(OUTREACH) as acquired:
                self.assertFalse(acquired)

    def test_the_lock_is_released_even_when_the_block_raises(self):
        with patch('crm.services.locks.connection') as conn:
            conn.vendor = 'postgresql'
            cur = conn.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = (True,)
            with self.assertRaises(ValueError):
                with exclusive(OUTREACH):
                    raise ValueError('boom')
            calls = [c.args[0] for c in cur.execute.call_args_list]
            self.assertTrue(any('pg_advisory_unlock' in sql for sql in calls))

    def test_a_failure_to_release_does_not_mask_the_callers_work(self):
        with patch('crm.services.locks.connection') as conn:
            conn.vendor = 'postgresql'
            cur = conn.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = (True,)
            cur.execute.side_effect = [None, RuntimeError('connection gone')]
            with exclusive(OUTREACH) as acquired:
                self.assertTrue(acquired)


class SendersRespectTheLockTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('owner', 'owner@example.com', 'pw')
        self.ws = Workspace.objects.create(name='WS', owner=self.owner)
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.resend_api_key = 're_test'
        cfg.cold_lead_emails_per_day = 10
        cfg.save()

        self.campaign = Campaign.objects.create(
            workspace=self.ws, name='C', status='active', is_default=True)
        self.variant = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='v1',
            subject_line='Hi', body='Hello', status='active',
            step_number=1, track='a')

        self.contact = Contact.objects.create(
            workspace=self.ws, name='Lead', email='lead@example.com',
            stage='hopper', sequence_started=True)

    def test_drain_sends_nothing_when_another_run_holds_the_lock(self):
        with patch('crm.services.locks.exclusive', held_by_someone_else), \
             patch('crm.views._send_variant_outreach') as send:
            result = hopper.drain(self.ws)

        self.assertEqual(result['reason'], 'already_running')
        self.assertEqual(result['sent'], 0)
        send.assert_not_called()
        # The lead must still be queued, not promoted out of the hopper.
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.stage, 'hopper')

    def test_sequences_send_nothing_when_another_run_holds_the_lock(self):
        with patch('crm.services.locks.exclusive', held_by_someone_else), \
             patch('crm.views._send_variant_outreach') as send:
            result = sequences.run(self.ws)

        self.assertEqual(result['reason'], 'already_running')
        self.assertEqual(result['sent'], 0)
        send.assert_not_called()

    def test_drain_still_works_normally_when_the_lock_is_free(self):
        with patch('crm.views._send_variant_outreach', return_value=(True, 'sent')):
            result = hopper.drain(self.ws)

        self.assertEqual(result['sent'], 1)
        self.assertIsNone(result['reason'])
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.stage, 'cold_lead')


