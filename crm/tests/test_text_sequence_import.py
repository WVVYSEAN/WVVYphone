"""
Tests for importing a text-only email sequence.
Run with: python manage.py test crm.tests.test_text_sequence_import
"""
import json
import tempfile
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from crm.models import Campaign, Contact, EmailVariant, Workspace, WorkspaceMembership
from crm import sequences

User = get_user_model()


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _pack(**overrides):
    payload = {
        'campaign': {'name': 'Test Pack'},
        'emails': [
            {'label': '01-a', 'subject': 'Subject A', 'step': 1, 'track': 'A',
             'delay_days': 0, 'text': 'Hi {{first_name}},\n\nBody A\n\nAndy'},
            {'label': '01-b', 'subject': 'Subject B', 'step': 1, 'track': 'B',
             'delay_days': 0, 'text': 'Hi {{first_name}},\n\nBody B\n\nAndy'},
            {'label': '02-a', 'subject': 'Re: Subject A', 'step': 2, 'track': 'A',
             'delay_days': 3, 'text': 'Nudge A'},
            {'label': '02-b', 'subject': 'Re: Subject B', 'step': 2, 'track': 'B',
             'delay_days': 3, 'text': 'Nudge B'},
            {'label': '03', 'subject': 'Last one', 'step': 3, 'track': '',
             'delay_days': 7, 'text': 'Breakup'},
        ],
    }
    payload.update(overrides)
    return payload


def _write(payload):
    path = Path(tempfile.mkdtemp()) / 'pack.json'
    path.write_text(json.dumps(payload), encoding='utf-8')
    return str(path)


class ImportTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('import')

    def _run(self, payload=None, **kwargs):
        out = StringIO()
        call_command('import_text_sequence', _write(payload or _pack()),
                     workspace=self.ws.pk, stdout=out, stderr=StringIO(), **kwargs)
        return out.getvalue()

    def test_it_creates_the_campaign_and_every_email(self):
        self._run()
        campaign = Campaign.objects.get(workspace=self.ws, name='Test Pack')
        self.assertEqual(campaign.variants.count(), 5)

    def test_steps_tracks_and_delays_survive_the_import(self):
        self._run()
        variant = EmailVariant.objects.get(label='02-a')
        self.assertEqual(variant.step_number, 2)
        self.assertEqual(variant.track, 'A')
        self.assertEqual(variant.delay_days, 3)

    def test_the_breakup_is_untracked_so_it_reaches_everyone(self):
        self._run()
        self.assertEqual(EmailVariant.objects.get(label='03').track, '')

    def test_emails_land_paused_by_default(self):
        self._run()
        self.assertEqual(EmailVariant.objects.filter(status='paused').count(), 5)

    def test_active_can_be_asked_for_explicitly(self):
        self._run(status='active')
        self.assertEqual(EmailVariant.objects.filter(status='active').count(), 5)

    def test_merge_fields_are_left_exactly_as_written(self):
        self._run()
        self.assertIn('{{first_name}}', EmailVariant.objects.get(label='01-a').body)

    def test_rerunning_updates_in_place_rather_than_duplicating(self):
        self._run()
        payload = _pack()
        payload['emails'][0]['text'] = 'Hi {{first_name}},\n\nRewritten\n\nAndy'
        self._run(payload)

        self.assertEqual(EmailVariant.objects.count(), 5)
        self.assertIn('Rewritten', EmailVariant.objects.get(label='01-a').body)

    def test_a_rewrite_withdraws_an_earlier_approval(self):
        self._run()
        variant = EmailVariant.objects.get(label='01-a')
        variant.review_status = 'approved'
        variant.save(update_fields=['review_status'])

        payload = _pack()
        payload['emails'][0]['text'] = 'Something else entirely'
        self._run(payload)

        variant.refresh_from_db()
        self.assertEqual(variant.review_status, 'pending')

    def test_an_unchanged_email_keeps_its_approval(self):
        self._run()
        variant = EmailVariant.objects.get(label='01-a')
        variant.review_status = 'approved'
        variant.save(update_fields=['review_status'])

        self._run()

        variant.refresh_from_db()
        self.assertEqual(variant.review_status, 'approved')

    def test_the_printed_schedule_shows_the_real_days(self):
        output = self._run()
        self.assertIn('step 1  day 0', output)
        self.assertIn('step 2  day 3', output)
        self.assertIn('step 3  day 10', output)


class RejectedPacksTests(TestCase):
    """Shapes that would import cleanly and then quietly never send."""

    def setUp(self):
        self.ws, _ = _make_workspace('rejected')

    def _expect(self, payload, fragment):
        with self.assertRaises(CommandError) as ctx:
            call_command('import_text_sequence', _write(payload),
                         workspace=self.ws.pk, stdout=StringIO(), stderr=StringIO())
        self.assertIn(fragment, str(ctx.exception))

    def test_a_sequence_that_does_not_start_at_step_one(self):
        payload = _pack()
        payload['emails'] = [e for e in payload['emails'] if e['step'] != 1]
        self._expect(payload, 'Step 1 is the first touch')

    def test_a_missing_middle_step(self):
        payload = _pack()
        payload['emails'] = [e for e in payload['emails'] if e['step'] != 2]
        self._expect(payload, 'skips step 2')

    def test_a_step_mixing_tracked_and_untracked_emails(self):
        payload = _pack()
        payload['emails'].append({'label': '01-x', 'subject': 'Everyone', 'step': 1,
                                  'track': '', 'delay_days': 0, 'text': 'Body'})
        self._expect(payload, 'mixes tracked and untracked')

    def test_one_step_carrying_two_different_delays(self):
        payload = _pack()
        payload['emails'][3]['delay_days'] = 5
        self._expect(payload, 'more than one delay')

    def test_an_email_with_no_subject(self):
        payload = _pack()
        payload['emails'][0]['subject'] = ''
        self._expect(payload, 'no subject line')

    def test_an_email_with_no_body(self):
        payload = _pack()
        payload['emails'][0]['text'] = ''
        self._expect(payload, 'no body')

    def test_a_negative_delay(self):
        payload = _pack()
        payload['emails'][2]['delay_days'] = -1
        self._expect(payload, 'cannot be negative')


class TheImportedSequenceRunsTests(TestCase):
    """The point of the import is that the engine can walk what it produced."""

    def setUp(self):
        self.ws, self.user = _make_workspace('runs')
        call_command('import_text_sequence', _write(_pack()), workspace=self.ws.pk,
                     status='active', stdout=StringIO(), stderr=StringIO())
        self.campaign = Campaign.objects.get(workspace=self.ws, name='Test Pack')
        self.contact = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@example.com',
            assigned_campaign=self.campaign,
        )

    def test_a_new_contact_starts_on_a_step_one_email(self):
        variant = sequences.variant_for(self.campaign, self.contact)
        self.assertEqual(variant.step_number, 1)
        self.assertIn(variant.track, ('A', 'B'))

    def test_the_contact_stays_on_its_track_for_the_follow_up(self):
        first = sequences.variant_for(self.campaign, self.contact)
        sequences.record_step(self.campaign, self.contact, first)

        second = sequences.variant_for(self.campaign, self.contact)
        self.assertEqual(second.step_number, 2)
        self.assertEqual(second.track, first.track)
        self.assertEqual(second.subject_line, f'Re: {first.subject_line}')

    def test_the_untracked_breakup_reaches_a_contact_on_any_track(self):
        for step in (1, 2):
            variant = sequences.variant_for(self.campaign, self.contact)
            self.assertEqual(variant.step_number, step)
            sequences.record_step(self.campaign, self.contact, variant)

        third = sequences.variant_for(self.campaign, self.contact)
        self.assertEqual(third.step_number, 3)
        self.assertEqual(third.label, '03')

    def test_the_sequence_ends_after_the_breakup(self):
        for _ in range(3):
            variant = sequences.variant_for(self.campaign, self.contact)
            sequences.record_step(self.campaign, self.contact, variant)

        self.assertIsNone(sequences.variant_for(self.campaign, self.contact))
        self.contact.refresh_from_db()
        self.assertIsNone(self.contact.sequence_next_at)


class RealPackTests(TestCase):
    """The FoundersMatch packs as shipped."""

    PACKS = [
        'crm/data/text_sequences/foundersmatch-founders.json',
        'crm/data/text_sequences/foundersmatch-investors.json',
    ]

    def setUp(self):
        self.ws, _ = _make_workspace('real')

    def test_both_packs_import(self):
        for pack in self.PACKS:
            call_command('import_text_sequence', pack, workspace=self.ws.pk,
                         stdout=StringIO(), stderr=StringIO())

        self.assertEqual(Campaign.objects.filter(workspace=self.ws).count(), 2)
        self.assertEqual(EmailVariant.objects.filter(workspace=self.ws).count(), 14)

    def test_no_placeholder_survives_from_the_source_document(self):
        for pack in self.PACKS:
            call_command('import_text_sequence', pack, workspace=self.ws.pk,
                         stdout=StringIO(), stderr=StringIO())

        for variant in EmailVariant.objects.filter(workspace=self.ws):
            for leftover in ('[Name]', '[Your name]', '[original subject]'):
                self.assertNotIn(leftover, variant.body, f'{variant.label} body')
                self.assertNotIn(leftover, variant.subject_line, f'{variant.label} subject')

    def test_every_first_touch_greets_by_name(self):
        for pack in self.PACKS:
            call_command('import_text_sequence', pack, workspace=self.ws.pk,
                         stdout=StringIO(), stderr=StringIO())

        for variant in EmailVariant.objects.filter(workspace=self.ws, step_number=1):
            self.assertIn('{{first_name}}', variant.body, variant.label)

    def test_each_follow_up_answers_its_own_first_touch(self):
        call_command('import_text_sequence', self.PACKS[0], workspace=self.ws.pk,
                     stdout=StringIO(), stderr=StringIO())
        campaign = Campaign.objects.get(workspace=self.ws)

        for track in ('A', 'B', 'C'):
            first  = campaign.variants.get(step_number=1, track=track)
            follow = campaign.variants.get(step_number=2, track=track)
            self.assertEqual(follow.subject_line, f'Re: {first.subject_line}')
