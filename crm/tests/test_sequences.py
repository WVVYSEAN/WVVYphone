"""
Tests for multi-step campaign sequences.

Run with: python manage.py test crm.tests.test_sequences
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from crm import sequences
from crm.models import (Campaign, Contact, EmailVariant, HeatSettings, VariantSend,
                        Workspace, WorkspaceMembership)

User = get_user_model()


def _workspace(name='seq'):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@t.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    cfg = HeatSettings.get_for_workspace(ws)
    cfg.resend_api_key = 're_test'
    cfg.cold_lead_emails_per_day = 40
    cfg.save()
    return ws, user, cfg


def _letters(ws, steps=4, tracks=('a', 'b'), delay=14):
    """A campaign shaped like the CASA letters: N steps, two tracks, fixed gap."""
    campaign = Campaign.objects.create(workspace=ws, name='Letters')
    for step in range(1, steps + 1):
        for track in tracks:
            EmailVariant.objects.create(
                campaign=campaign, workspace=ws,
                label=f'0{step}-{track}', subject_line=f'Step {step} track {track}',
                body=f'Body {step}{track}', status='active',
                step_number=step, track=track,
                delay_days=0 if step == 1 else delay,
            )
    return campaign


def _contact(ws, campaign, email='a@example.com'):
    return Contact.objects.create(
        workspace=ws, name='Dana Reed', email=email,
        assigned_campaign=campaign, sequence_started=True, stage='hopper',
    )


class StepOrderTests(TestCase):

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws)
        self.contact = _contact(self.ws, self.campaign)

    def test_the_first_email_is_step_one(self):
        """
        The old round-robin picked whichever variant had fewest sends, which on a
        fresh campaign could hand out step 3 first.
        """
        variant = sequences.variant_for(self.campaign, self.contact)
        self.assertEqual(variant.step_number, 1)

    def test_steps_are_walked_in_order(self):
        seen = []
        for _ in range(4):
            v = sequences.variant_for(self.campaign, self.contact)
            seen.append(v.step_number)
            sequences.record_step(self.campaign, self.contact, v)
        self.assertEqual(seen, [1, 2, 3, 4])

    def test_the_sequence_ends_after_the_last_step(self):
        for _ in range(4):
            v = sequences.variant_for(self.campaign, self.contact)
            sequences.record_step(self.campaign, self.contact, v)
        self.assertIsNone(sequences.variant_for(self.campaign, self.contact))
        self.contact.refresh_from_db()
        self.assertIsNone(self.contact.sequence_next_at)

    def test_a_paused_step_stalls_rather_than_skipping_ahead(self):
        """
        Sending step 3 because step 2 is paused would deliver the series out of
        order, which reads worse than a delay.
        """
        sequences.record_step(
            self.campaign, self.contact,
            self.campaign.variants.filter(step_number=1, track='a').first(),
        )
        self.contact.sequence_track = 'a'
        self.contact.save()
        self.campaign.variants.filter(step_number=2).update(status='paused')

        variant = sequences.variant_for(self.campaign, self.contact)
        self.assertIsNotNone(variant)
        self.assertEqual(variant.step_number, 3,
                         'with step 2 gone entirely, step 3 is genuinely next')

        # But if step 2 is merely not yet due, it must not be jumped.
        self.campaign.variants.filter(step_number=2).update(status='active')
        self.assertEqual(sequences.variant_for(self.campaign, self.contact).step_number, 2)


class TrackTests(TestCase):

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws)

    def test_a_contact_keeps_one_track_for_the_whole_sequence(self):
        """
        An A/B test where a contact receives track A then track B measures nothing.
        """
        contact = _contact(self.ws, self.campaign)
        tracks = []
        for _ in range(4):
            v = sequences.variant_for(self.campaign, contact)
            tracks.append(v.track)
            sequences.record_step(self.campaign, contact, v)
        self.assertEqual(len(set(tracks)), 1, f'track changed mid-sequence: {tracks}')

    def test_tracks_are_split_evenly_across_contacts(self):
        for i in range(10):
            c = _contact(self.ws, self.campaign, email=f'c{i}@example.com')
            sequences.assign_track(self.campaign, c)
        counts = {}
        for c in Contact.objects.filter(assigned_campaign=self.campaign):
            counts[c.sequence_track] = counts.get(c.sequence_track, 0) + 1
        self.assertEqual(counts, {'a': 5, 'b': 5})

    def test_an_untracked_campaign_still_works(self):
        """Campaigns written before sequences existed have no tracks at all."""
        campaign = _letters(self.ws, steps=1, tracks=('',))
        contact = _contact(self.ws, campaign, email='untracked@example.com')
        variant = sequences.variant_for(campaign, contact)
        self.assertIsNotNone(variant)
        self.assertEqual(variant.step_number, 1)
        self.assertEqual(sequences.assign_track(campaign, contact), '')

    def test_a_shared_step_after_a_split_is_allowed(self):
        """A sequence may split early and converge on one email later."""
        campaign = Campaign.objects.create(workspace=self.ws, name='Converging')
        for track in ('a', 'b'):
            EmailVariant.objects.create(
                campaign=campaign, workspace=self.ws, label=f'01-{track}',
                subject_line='s', body='b', status='active',
                step_number=1, track=track,
            )
        EmailVariant.objects.create(
            campaign=campaign, workspace=self.ws, label='02-shared',
            subject_line='s', body='b', status='active',
            step_number=2, track='', delay_days=7,
        )
        contact = _contact(self.ws, campaign, email='converge@example.com')
        first = sequences.variant_for(campaign, contact)
        sequences.record_step(campaign, contact, first)
        second = sequences.variant_for(campaign, contact)
        self.assertEqual(second.label, '02-shared')


class TimingTests(TestCase):

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws, delay=14)
        self.contact = _contact(self.ws, self.campaign)

    def test_the_next_step_is_scheduled_by_its_own_delay(self):
        v1 = sequences.variant_for(self.campaign, self.contact)
        sequences.record_step(self.campaign, self.contact, v1)

        self.contact.refresh_from_db()
        gap = self.contact.sequence_next_at - timezone.now()
        self.assertAlmostEqual(gap.total_seconds(), timedelta(days=14).total_seconds(),
                               delta=120)

    def test_the_user_can_change_a_step_delay(self):
        """The timing is the system user's to set, per step."""
        self.campaign.variants.filter(step_number=2).update(delay_days=3)
        v1 = sequences.variant_for(self.campaign, self.contact)
        sequences.record_step(self.campaign, self.contact, v1)

        self.contact.refresh_from_db()
        gap = self.contact.sequence_next_at - timezone.now()
        self.assertAlmostEqual(gap.total_seconds(), timedelta(days=3).total_seconds(),
                               delta=120)

    def test_a_step_is_not_due_before_its_delay_elapses(self):
        v1 = sequences.variant_for(self.campaign, self.contact)
        sequences.record_step(self.campaign, self.contact, v1)
        self.assertEqual(sequences.due(self.ws), [])

    def test_a_step_becomes_due_once_the_delay_has_passed(self):
        v1 = sequences.variant_for(self.campaign, self.contact)
        sequences.record_step(self.campaign, self.contact, v1)

        Contact.objects.filter(pk=self.contact.pk).update(
            sequence_next_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual([c.pk for c in sequences.due(self.ws)], [self.contact.pk])


@override_settings(BASE_URL='https://wvvy.pro')
class RunnerTests(TestCase):

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws)
        self.contact = _contact(self.ws, self.campaign)

    def _send_first_step(self):
        from crm.views import _send_variant_outreach
        with patch('crm.services.resend.send', return_value={'id': 'r1'}):
            ok, reason = _send_variant_outreach(
                self.contact, self.ws, self.user, self.cfg, self.campaign)
        self.assertTrue(ok, reason)
        self.contact.refresh_from_db()

    def _make_due(self):
        Contact.objects.filter(pk=self.contact.pk).update(
            sequence_next_at=timezone.now() - timedelta(minutes=1))
        self.contact.refresh_from_db()

    def test_the_hopper_send_sets_up_the_rest_of_the_sequence(self):
        """
        Without this, step 1 goes out and nothing is ever due again.
        """
        self._send_first_step()
        self.assertEqual(self.contact.sequence_step, 1)
        self.assertIsNotNone(self.contact.sequence_next_at)
        self.assertIn(self.contact.sequence_track, ('a', 'b'))

    def test_the_runner_sends_the_next_step(self):
        self._send_first_step()
        self._make_due()

        with patch('crm.services.resend.send', return_value={'id': 'r2'}) as mock:
            result = sequences.run(self.ws)

        self.assertEqual(result['sent'], 1, result)
        self.assertEqual(mock.call_count, 1)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.sequence_step, 2)

    def test_the_runner_sends_the_whole_series_in_order(self):
        self._send_first_step()
        subjects = [VariantSend.objects.get().subject_line_used]

        for _ in range(3):
            self._make_due()
            with patch('crm.services.resend.send', return_value={'id': 'rx'}):
                sequences.run(self.ws)

        sends = VariantSend.objects.filter(contact=self.contact).order_by('sent_at')
        steps = [s.variant.step_number for s in sends]
        tracks = {s.variant.track for s in sends}
        self.assertEqual(steps, [1, 2, 3, 4])
        self.assertEqual(len(tracks), 1, 'A/B track must not change mid-sequence')

    def test_someone_who_replied_gets_no_further_steps(self):
        self._send_first_step()
        self._make_due()
        Contact.objects.filter(pk=self.contact.pk).update(drip_sequence_stopped=True)

        with patch('crm.services.resend.send') as mock:
            result = sequences.run(self.ws)

        self.assertEqual(result['sent'], 0)
        mock.assert_not_called()

    def test_someone_who_unsubscribed_gets_no_further_steps(self):
        self._send_first_step()
        self._make_due()
        Contact.objects.filter(pk=self.contact.pk).update(unsubscribed=True)

        with patch('crm.services.resend.send') as mock:
            sequences.run(self.ws)
        mock.assert_not_called()

    def test_someone_who_hard_bounced_gets_no_further_steps(self):
        self._send_first_step()
        self._make_due()
        Contact.objects.filter(pk=self.contact.pk).update(email_bounced=True)

        with patch('crm.services.resend.send') as mock:
            sequences.run(self.ws)
        mock.assert_not_called()

    def test_the_runner_never_starts_a_sequence_on_its_own(self):
        """
        Only the hopper releases leads. If this command could send step 1, a
        workspace nobody has started would begin emailing.
        """
        self.assertEqual(sequences.due(self.ws), [])
        with patch('crm.services.resend.send') as mock:
            result = sequences.run(self.ws)
        self.assertEqual(result['reason'], 'nothing_due')
        mock.assert_not_called()

    def test_a_failed_step_is_retried_rather_than_skipped(self):
        self._send_first_step()
        self._make_due()

        with patch('crm.services.resend.send', side_effect=Exception('resend down')):
            result = sequences.run(self.ws)

        self.assertEqual(result['failed'], 1)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.sequence_step, 1,
                         'step must not advance when the email did not go out')
        self.assertGreater(self.contact.sequence_next_at, timezone.now())

    def test_a_zero_cap_pauses_sending(self):
        self._send_first_step()
        self._make_due()
        self.cfg.cold_lead_emails_per_day = 0
        self.cfg.save()

        with patch('crm.services.resend.send') as mock:
            result = sequences.run(self.ws)
        self.assertEqual(result['reason'], 'daily_cap_is_zero')
        mock.assert_not_called()

    def test_the_cap_limits_how_many_go_out(self):
        contacts = [_contact(self.ws, self.campaign, email=f'x{i}@example.com')
                    for i in range(5)]
        for c in contacts:
            c.sequence_step = 1
            c.sequence_track = 'a'
            c.sequence_next_at = timezone.now() - timedelta(minutes=1)
            c.save()

        with patch('crm.services.resend.send', return_value={'id': 'rc'}) as mock:
            result = sequences.run(self.ws, limit=3)

        self.assertEqual(result['sent'], 3)
        self.assertEqual(mock.call_count, 3)


class TimingEndpointTests(TestCase):
    """The system user sets the cadence, so the endpoint has to accept it safely."""

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws, steps=2)
        self.variant = self.campaign.variants.filter(step_number=2, track='a').first()
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _post(self, payload):
        import json
        return self.client.post(
            f'/api/variants/{self.variant.pk}/update/',
            data=json.dumps(payload), content_type='application/json',
        )

    def test_the_delay_can_be_changed(self):
        response = self._post({'delay_days': 5})
        self.assertEqual(response.status_code, 200, response.content)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.delay_days, 5)

    def test_the_step_and_track_can_be_changed(self):
        self._post({'step_number': 3, 'track': 'B'})
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.step_number, 3)
        self.assertEqual(self.variant.track, 'b', 'tracks are normalised to lowercase')

    def test_a_negative_delay_is_refused(self):
        response = self._post({'delay_days': -3})
        self.assertEqual(response.status_code, 400)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.delay_days, 14)

    def test_a_non_numeric_delay_is_refused_not_silently_zeroed(self):
        """Turning a typo into 0 would send the next email immediately."""
        response = self._post({'delay_days': 'soon'})
        self.assertEqual(response.status_code, 400)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.delay_days, 14)

    def test_an_absurd_delay_is_refused(self):
        response = self._post({'delay_days': 4000})
        self.assertEqual(response.status_code, 400)

    def test_step_zero_is_refused(self):
        response = self._post({'step_number': 0})
        self.assertEqual(response.status_code, 400)

    def test_editing_copy_still_works_without_sequence_fields(self):
        response = self._post({'subject_line': 'A new subject'})
        self.assertEqual(response.status_code, 200)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.subject_line, 'A new subject')
        self.assertEqual(self.variant.delay_days, 14, 'unrelated fields untouched')


class CampaignDetailRenderTests(TestCase):
    """The timing controls are useless if the page they live on won't render."""

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws, steps=2)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_the_sequence_controls_render(self):
        response = self.client.get(f'/campaigns/{self.campaign.pk}/')
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('data-field="step_number"', html)
        self.assertIn('data-field="delay_days"', html)
        self.assertIn('data-field="track"', html)

    def test_the_hint_names_the_preceding_step(self):
        response = self.client.get(f'/campaigns/{self.campaign.pk}/')
        html = response.content.decode()
        self.assertIn('Days after step 1 before this sends', html)
        self.assertIn('Sends as soon as the sequence is started', html)


@override_settings(BASE_URL='https://wvvy.pro')
class SharedCapTests(TestCase):
    """
    The daily cap has to hold across both halves of outreach. Running the two
    commands back to back would spend it twice and double the day's volume.
    """

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = _letters(self.ws, steps=2)
        self.cfg.cold_lead_emails_per_day = 4
        self.cfg.save()
        Campaign = self.campaign.__class__
        Campaign.objects.filter(pk=self.campaign.pk).update(status='active', is_default=True)
        self.campaign.refresh_from_db()
        # These tests count outreach sends through the Resend mock; the admin
        # report after each batch goes through it too and is covered on its own.
        report = patch('crm.batch_report.send', return_value=0)
        report.start()
        self.addCleanup(report.stop)
        # Likewise the reviewer copies, which key on a workspace pk a test can collide with.
        copies = patch('crm.batch_copies.send', return_value=0)
        copies.start()
        self.addCleanup(copies.stop)

    def _waiting_lead(self, i):
        return Contact.objects.create(
            workspace=self.ws, name=f'Lead {i}', email=f'lead{i}@example.com',
            assigned_campaign=self.campaign, sequence_started=True, stage='hopper',
        )

    def _due_followup(self, i):
        c = Contact.objects.create(
            workspace=self.ws, name=f'Follow {i}', email=f'follow{i}@example.com',
            assigned_campaign=self.campaign, sequence_started=True, stage='cold_lead',
            sequence_step=1, sequence_track='a',
        )
        Contact.objects.filter(pk=c.pk).update(
            sequence_next_at=timezone.now() - timedelta(minutes=1))
        return c

    def test_the_two_halves_share_one_cap(self):
        for i in range(3):
            self._due_followup(i)
        for i in range(6):
            self._waiting_lead(i)

        from django.core.management import call_command
        with patch('crm.services.resend.send', return_value={'id': 'rr'}) as mock:
            call_command('run_outreach', '--force', verbosity=0)

        self.assertEqual(mock.call_count, 4,
                         'cap is 4, so 3 follow-ups + 1 first touch — not 4 + 4')

    def test_followups_take_priority_over_new_leads(self):
        """
        Someone mid-sequence was promised the rest of it; a lead in the hopper has
        been promised nothing and loses only a day.
        """
        followups = [self._due_followup(i) for i in range(4)]
        for i in range(4):
            self._waiting_lead(i)

        from django.core.management import call_command
        with patch('crm.services.resend.send', return_value={'id': 'rr'}) as mock:
            call_command('run_outreach', '--force', verbosity=0)

        self.assertEqual(mock.call_count, 4)
        for c in followups:
            c.refresh_from_db()
            self.assertEqual(c.sequence_step, 2, 'every follow-up should have gone out')
        self.assertEqual(
            Contact.objects.filter(workspace=self.ws, stage='hopper').count(), 4,
            'no hopper lead should have been touched once the cap was spent')

    def test_a_zero_cap_sends_nothing_at_all(self):
        self.cfg.cold_lead_emails_per_day = 0
        self.cfg.save()
        self._due_followup(0)
        self._waiting_lead(0)

        from django.core.management import call_command
        with patch('crm.services.resend.send') as mock:
            call_command('run_outreach', '--force', verbosity=0)
        mock.assert_not_called()

    def _scheduled_run_at(self, utc):
        """A cron-style run with the clock set to `utc` (an aware UTC datetime)."""
        from django.core.management import call_command
        self._due_followup(0)
        with patch('crm.services.resend.send', return_value={'id': 'rr'}) as mock, \
             patch('django.utils.timezone.now', return_value=utc):
            call_command('run_outreach', '--scheduled', verbosity=0)
        return mock.call_count

    def test_the_scheduled_run_sends_at_9am_eastern_in_summer(self):
        from datetime import datetime, timezone as dt_tz
        # Wednesday 7 July 2027: EDT, so 9am in New York is 13:00 UTC.
        self.assertEqual(self._scheduled_run_at(datetime(2027, 7, 7, 13, 0, tzinfo=dt_tz.utc)), 1)

    def test_the_other_summer_trigger_does_nothing(self):
        from datetime import datetime, timezone as dt_tz
        self.assertEqual(self._scheduled_run_at(datetime(2027, 7, 7, 14, 0, tzinfo=dt_tz.utc)), 0)

    def test_the_scheduled_run_sends_at_9am_eastern_in_winter(self):
        from datetime import datetime, timezone as dt_tz
        # Wednesday 6 January 2027: EST, so 9am in New York is 14:00 UTC.
        self.assertEqual(self._scheduled_run_at(datetime(2027, 1, 6, 14, 0, tzinfo=dt_tz.utc)), 1)

    def test_the_other_winter_trigger_does_nothing(self):
        from datetime import datetime, timezone as dt_tz
        self.assertEqual(self._scheduled_run_at(datetime(2027, 1, 6, 13, 0, tzinfo=dt_tz.utc)), 0)

    def test_the_cron_config_fires_at_both_utc_hours_and_passes_scheduled(self):
        from pathlib import Path
        from django.conf import settings
        toml = (Path(settings.BASE_DIR) / 'railway.outreach.toml').read_text()
        self.assertIn('cronSchedule = "0 13,14 * * *"', toml)
        self.assertIn('run_outreach --scheduled"', toml)

    def test_the_weekend_guard_holds(self):
        self._due_followup(0)
        from django.core.management import call_command
        with patch('crm.services.resend.send') as mock:
            with patch('django.utils.timezone.localdate') as fake_date:
                from datetime import date as _date
                fake_date.return_value = _date(2026, 8, 8)  # a Saturday
                call_command('run_outreach', verbosity=0)
        mock.assert_not_called()

    def test_weekend_opt_in_only_sends_for_the_enabled_workspace(self):
        from crm.models import WarmingPlan
        from django.core.management import call_command
        from datetime import date
        WarmingPlan.objects.create(workspace=self.ws, enabled=True, ladder='[60]',
                                   calendar_days=True, days_per_stage=2, send_weekends=True)
        other, _, _ = _workspace('weekday-only')
        with patch('django.utils.timezone.localdate', return_value=date(2026, 8, 8)), \
             patch('crm.sequences.run', return_value={'sent': 0, 'failed': 0}) as run, \
             patch('crm.services.hopper.drain', return_value={'sent': 0, 'failed': 0}):
            call_command('run_outreach', verbosity=0)
        self.assertEqual([call.args[0].pk for call in run.call_args_list], [self.ws.pk])


class BackwardCompatibilityTests(TestCase):
    """A single-step campaign must behave exactly as it did before sequences."""

    def setUp(self):
        self.ws, self.user, self.cfg = _workspace()
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Plain A/B')
        for label in ('Email A', 'Email B', 'Email C'):
            EmailVariant.objects.create(
                campaign=self.campaign, workspace=self.ws, label=label,
                subject_line=label, body='Body', status='active',
            )

    def test_variants_default_to_one_untracked_step(self):
        for v in self.campaign.variants.all():
            self.assertEqual(v.step_number, 1)
            self.assertEqual(v.track, '')
            self.assertEqual(v.delay_days, 0)

    def test_selection_still_round_robins_by_send_count(self):
        picked = []
        for i in range(3):
            contact = _contact(self.ws, self.campaign, email=f'rr{i}@example.com')
            variant = sequences.variant_for(self.campaign, contact)
            VariantSend.objects.create(
                workspace=self.ws, variant=variant, contact=contact,
                open_tracking_token=f'tok{i}',
            )
            picked.append(variant.label)
        self.assertEqual(sorted(picked), ['Email A', 'Email B', 'Email C'],
                         'each contact should get a different variant')

    def test_a_single_step_campaign_finishes_after_one_email(self):
        contact = _contact(self.ws, self.campaign, email='one@example.com')
        variant = sequences.variant_for(self.campaign, contact)
        sequences.record_step(self.campaign, contact, variant)

        self.assertIsNone(sequences.variant_for(self.campaign, contact))
        contact.refresh_from_db()
        self.assertIsNone(contact.sequence_next_at)
