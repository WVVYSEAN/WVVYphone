"""
Tests for the domain warming ramp.

The failure being guarded against has two faces and they pull in opposite
directions. A ramp that advances when it should not burns the client's sending
domain; a ramp that refuses to advance stalls the campaign until somebody turns it
off and sends by hand. So the gate tests come in pairs — one that the limit fires,
one that noise below the sample floor does not fire it.
"""
import json
import secrets
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from crm import warming
from crm.models import (
    DEFAULT_WARMING_LADDER,
    WARMING_DAYS_PER_STAGE,
    WARMING_MIN_SAMPLE,
    Campaign,
    Contact,
    EmailThread,
    EmailVariant,
    HeatSettings,
    VariantSend,
    WarmingEvent,
    WarmingPlan,
    Workspace,
    WorkspaceMembership,
)


def _workspace(name='warm', cap=40):
    owner = User.objects.create_user(f'{name}-owner', f'{name}@example.com', 'pw')
    ws = Workspace.objects.create(name=name, owner=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role='owner')
    cfg = HeatSettings.get_for_workspace(ws)
    cfg.resend_api_key = 're_test'
    cfg.from_email = 'Sender <s@example.com>'
    cfg.cold_lead_emails_per_day = cap
    cfg.save()
    return ws, owner, cfg


def _campaign(ws, name='C'):
    campaign = Campaign.objects.create(workspace=ws, name=name, status='active')
    variant = EmailVariant.objects.create(
        workspace=ws, campaign=campaign, label='v1', subject_line='Hi',
        body='Hello', status='active', step_number=1, track='a',
    )
    return campaign, variant


def _plan(ws, enabled=True, stage=0, ladder=None, **kwargs):
    return WarmingPlan.objects.create(
        workspace=ws,
        enabled=enabled,
        stage=stage,
        ladder=json.dumps(ladder or DEFAULT_WARMING_LADDER),
        **kwargs,
    )


def _contacts(ws, n, prefix='c'):
    """`n` contacts, created in bulk because the volume tests need hundreds."""
    Contact.objects.bulk_create([
        Contact(workspace=ws, name=f'{prefix}-{i}', email=f'{prefix}-{i}@example.com',
                stage='cold_lead')
        for i in range(n)
    ])
    return list(Contact.objects.filter(workspace=ws, name__startswith=f'{prefix}-')
                .order_by('pk'))


def _sends(ws, variant, contacts, on):
    """
    Sends dated `on`, which `sent_at` will not accept directly.

    `sent_at` is auto_now_add, so it always lands on now and has to be rewritten
    afterwards — every window in this module depends on being able to place a send
    in the past.
    """
    VariantSend.objects.bulk_create([
        VariantSend(workspace=ws, variant=variant, contact=c,
                    open_tracking_token=secrets.token_urlsafe(24))
        for c in contacts
    ])
    VariantSend.objects.filter(variant=variant, contact__in=contacts).update(sent_at=on)


def _metrics(sends=1000, bounced=0, complained=0, unsubscribed=0):
    """A metrics dict as `stage_metrics` would return it, for gate tests."""
    def rate(n):
        return (n / sends) if sends else 0.0
    return {
        'sends': sends,
        'bounced': bounced, 'bounce_rate': rate(bounced),
        'complained': complained, 'complaint_rate': rate(complained),
        'unsubscribed': unsubscribed, 'unsubscribe_rate': rate(unsubscribed),
        'judgeable': sends >= WARMING_MIN_SAMPLE,
        'min_sample': WARMING_MIN_SAMPLE,
    }


class LadderTests(TestCase):

    def test_the_cap_is_the_rung_the_plan_is_standing_on(self):
        plan = _plan(_workspace('rung')[0], stage=2)
        self.assertEqual(plan.current_cap(), DEFAULT_WARMING_LADDER[2])

    def test_a_corrupt_ladder_falls_back_rather_than_raising(self):
        """A bad ladder must not stop the day's sending; the default is safe."""
        plan = _plan(_workspace('corrupt')[0])
        plan.ladder = 'not json at all'
        self.assertEqual(plan.get_ladder(), list(DEFAULT_WARMING_LADDER))

    def test_nonsense_rungs_are_dropped(self):
        plan = _plan(_workspace('nonsense')[0])
        plan.ladder = json.dumps([40, 0, -5, 'x', 90])
        self.assertEqual(plan.get_ladder(), [40, 90])

    def test_the_last_rung_is_cruise(self):
        ws = _workspace('cruise')[0]
        self.assertFalse(_plan(ws, stage=0, ladder=[40, 60]).at_cruise())
        plan = WarmingPlan.objects.get(workspace=ws)
        plan.stage = 1
        self.assertTrue(plan.at_cruise())

    def test_a_stage_past_the_end_still_yields_a_cap(self):
        """Shrinking a ladder under a running plan must not crash the senders."""
        plan = _plan(_workspace('short')[0], stage=7, ladder=[40, 60])
        self.assertEqual(plan.current_cap(), 60)


class CapResolverTests(TestCase):

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('resolve', cap=40)

    def test_without_a_plan_the_settings_field_governs(self):
        self.assertEqual(warming.daily_cap(self.ws), 40)

    def test_a_running_plan_wins_over_the_settings_field(self):
        _plan(self.ws, stage=3)
        self.assertEqual(warming.daily_cap(self.ws), DEFAULT_WARMING_LADDER[3])

    def test_a_disabled_plan_hands_control_back(self):
        _plan(self.ws, enabled=False, stage=3)
        self.assertEqual(warming.daily_cap(self.ws), 40)

    def test_reading_the_cap_does_not_create_a_plan(self):
        """
        Every outreach cycle reads the cap for every workspace. If that created a
        row, every workspace would be opted into a ramp nobody asked for.
        """
        warming.daily_cap(self.ws)
        self.assertFalse(WarmingPlan.objects.exists())


class StageMetricsTests(TestCase):

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('metrics')
        self.campaign, self.variant = _campaign(self.ws)
        self.today = timezone.localdate()
        self.since = self.today - timedelta(days=4)

    def _send_batch(self, n, days_ago=1, prefix='c'):
        contacts = _contacts(self.ws, n, prefix=prefix)
        _sends(self.ws, self.variant, contacts,
               timezone.now() - timedelta(days=days_ago))
        return contacts

    def test_it_counts_sends_in_the_window(self):
        self._send_batch(3)
        self.assertEqual(warming.stage_metrics(self.ws, self.since)['sends'], 3)

    def test_sends_before_the_window_are_not_counted(self):
        self._send_batch(2, days_ago=30)
        self.assertEqual(warming.stage_metrics(self.ws, self.since)['sends'], 0)

    def test_only_permanent_bounces_count(self):
        """
        A full mailbox is not a reputation problem, and VariantSend.bounced is set
        for those too — which is why the count comes off the contact's permanent
        flag instead.
        """
        contacts = self._send_batch(4)
        Contact.objects.filter(pk=contacts[0].pk).update(
            email_bounced=True, email_bounced_at=timezone.now(),
        )
        VariantSend.objects.filter(contact=contacts[1]).update(bounced=True)

        metrics = warming.stage_metrics(self.ws, self.since)
        self.assertEqual(metrics['bounced'], 1)

    def test_a_bounce_from_an_earlier_stage_is_not_charged_to_this_one(self):
        contacts = self._send_batch(4)
        Contact.objects.filter(pk=contacts[0].pk).update(
            email_bounced=True,
            email_bounced_at=timezone.now() - timedelta(days=40),
        )
        self.assertEqual(warming.stage_metrics(self.ws, self.since)['bounced'], 0)

    def test_a_complaint_is_not_also_counted_as_an_opt_out(self):
        """
        The complaint webhook sets `unsubscribed` as well, so counting both would
        make one event trip two gates.
        """
        contacts = self._send_batch(4)
        Contact.objects.filter(pk=contacts[0].pk).update(
            complained=True, complained_at=timezone.now(),
            unsubscribed=True, unsubscribed_at=timezone.now(),
        )
        metrics = warming.stage_metrics(self.ws, self.since)
        self.assertEqual(metrics['complained'], 1)
        self.assertEqual(metrics['unsubscribed'], 0)

    def test_one_dead_address_that_got_two_emails_is_one_bounce(self):
        contact = self._send_batch(1)[0]
        second = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='v2',
            subject_line='Hi again', body='Hello', status='active',
            step_number=2, track='a',
        )
        _sends(self.ws, second, [contact], timezone.now() - timedelta(days=1))
        Contact.objects.filter(pk=contact.pk).update(
            email_bounced=True, email_bounced_at=timezone.now(),
        )

        metrics = warming.stage_metrics(self.ws, self.since)
        self.assertEqual(metrics['sends'], 2)
        self.assertEqual(metrics['bounced'], 1)

    def test_metrics_can_be_scoped_to_one_campaign(self):
        self._send_batch(3, prefix='mine')
        other_campaign, other_variant = _campaign(self.ws, name='Other')
        _sends(self.ws, other_variant, _contacts(self.ws, 5, prefix='theirs'),
               timezone.now() - timedelta(days=1))

        self.assertEqual(warming.stage_metrics(self.ws, self.since)['sends'], 8)
        scoped = warming.stage_metrics(self.ws, self.since, campaign=self.campaign)
        self.assertEqual(scoped['sends'], 3)

    def test_another_workspace_does_not_leak_in(self):
        other_ws = _workspace('intruder')[0]
        _, other_variant = _campaign(other_ws)
        _sends(other_ws, other_variant, _contacts(other_ws, 6, prefix='them'),
               timezone.now() - timedelta(days=1))

        self.assertEqual(warming.stage_metrics(self.ws, self.since)['sends'], 0)

    def test_a_small_window_is_marked_unjudgeable(self):
        self._send_batch(10)
        self.assertFalse(warming.stage_metrics(self.ws, self.since)['judgeable'])

    def test_the_real_sample_floor_flips_it(self):
        """Uses the real constant rather than a patched one, at real volume."""
        self._send_batch(WARMING_MIN_SAMPLE)
        self.assertTrue(warming.stage_metrics(self.ws, self.since)['judgeable'])

    def test_sending_days_counts_distinct_days_not_sends(self):
        for day in range(3):
            _sends(self.ws, self.variant, _contacts(self.ws, 2, prefix=f'd{day}'),
                   timezone.now() - timedelta(days=day))
        self.assertEqual(warming.sending_days(self.ws, self.since), 3)

    def test_a_day_that_sent_nothing_is_not_a_sending_day(self):
        _sends(self.ws, self.variant, _contacts(self.ws, 2, prefix='one'),
               timezone.now() - timedelta(days=1))
        self.assertEqual(warming.sending_days(self.ws, self.since), 1)


class VerdictTests(TestCase):
    """
    The gate arithmetic, tested on dicts rather than rows — the interesting cases
    are combinations of rate and volume, and building 300 contacts to express one
    of them would bury what is being asserted.
    """

    def test_a_clean_window_advances(self):
        call, _ = warming.verdict(_metrics(sends=1000))
        self.assertEqual(call, 'advance')

    def test_a_bounce_rate_at_the_hold_line_holds(self):
        call, reason = warming.verdict(_metrics(sends=1000, bounced=10))
        self.assertEqual(call, 'hold')
        self.assertIn('bounce', reason.lower())

    def test_a_bounce_rate_at_the_step_back_line_steps_back(self):
        call, _ = warming.verdict(_metrics(sends=1000, bounced=20))
        self.assertEqual(call, 'back')

    def test_a_complaint_rate_at_the_hold_line_holds(self):
        call, reason = warming.verdict(_metrics(sends=10000, complained=8))
        self.assertEqual(call, 'hold')
        self.assertIn('complaint', reason.lower())

    def test_a_complaint_rate_at_the_step_back_line_steps_back(self):
        call, _ = warming.verdict(_metrics(sends=10000, complained=15))
        self.assertEqual(call, 'back')

    def test_opt_outs_can_hold_but_never_step_back(self):
        """
        A high opt-out rate is a targeting problem worth pausing on, but people
        using the unsubscribe link is the system working. Dropping volume for it
        would punish the one signal that keeps complaints down.
        """
        call, reason = warming.verdict(_metrics(sends=1000, unsubscribed=50))
        self.assertEqual(call, 'hold')
        self.assertIn('unsubscribe', reason.lower())

    def test_the_worse_signal_names_the_reason(self):
        _, reason = warming.verdict(_metrics(sends=1000, bounced=10, complained=5))
        self.assertIn('complaint', reason.lower())

    def test_a_step_back_beats_a_hold_on_a_different_metric(self):
        call, _ = warming.verdict(_metrics(sends=1000, bounced=25, unsubscribed=50))
        self.assertEqual(call, 'back')

    def test_below_the_sample_floor_a_terrible_rate_is_ignored(self):
        """
        One complaint in 40 sends is 2.5%, sixteen times the step-back line, and
        means nothing. Acting on it would freeze the ramp on one bad morning.
        """
        call, _ = warming.verdict(_metrics(sends=40, complained=1))
        self.assertEqual(call, 'advance')

    def test_below_the_sample_floor_an_absolute_count_still_holds(self):
        call, reason = warming.verdict(_metrics(sends=40, complained=2))
        self.assertEqual(call, 'hold')
        self.assertIn('too few', reason.lower())

    def test_below_the_sample_floor_bounces_have_their_own_count(self):
        call, _ = warming.verdict(_metrics(sends=40, bounced=4))
        self.assertEqual(call, 'advance')
        call, _ = warming.verdict(_metrics(sends=40, bounced=5))
        self.assertEqual(call, 'hold')

    def test_above_the_sample_floor_the_absolute_counts_stop_applying(self):
        """
        Two complaints in 5,000 sends is 0.04%, healthy. If the absolute count
        still applied, a warmed domain could never advance again.
        """
        call, _ = warming.verdict(_metrics(sends=5000, complained=2))
        self.assertEqual(call, 'advance')

    def test_an_empty_window_advances_rather_than_dividing_by_zero(self):
        call, _ = warming.verdict(_metrics(sends=0))
        self.assertEqual(call, 'advance')


class EvaluateTests(TestCase):

    def test_calendar_experiment_doubles_every_two_days_and_stops_at_ceiling(self):
        start = self.today - timedelta(days=10)
        _plan(self.ws, ladder=[60, 120, 240, 480, 960], days_per_stage=2,
              calendar_days=True, send_weekends=True, stage_started_on=start,
              last_evaluated_on=start)
        for offset, cap in enumerate([60, 120, 120, 240, 240, 480, 480, 960, 960, 960], 1):
            plan = warming.evaluate(self.ws, today=start + timedelta(days=offset))
            self.assertEqual(plan.current_cap(), cap)
        self.assertEqual(plan.status, 'cruising')

    def test_calendar_experiment_still_holds_on_bad_delivery_signals(self):
        from unittest.mock import patch
        _plan(self.ws, ladder=[60, 120], days_per_stage=2, calendar_days=True,
              stage_started_on=self.today - timedelta(days=2))
        with patch('crm.warming.verdict', return_value=('hold', 'Bad delivery')):
            plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.current_cap(), 60)
        self.assertEqual(plan.status, 'holding')

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('evaluate')
        self.campaign, self.variant = _campaign(self.ws)
        self.today = timezone.localdate()

    def _sending_days(self, n, per_day=2, prefix='s'):
        """`n` distinct days of sending, ending yesterday."""
        for day in range(n):
            _sends(self.ws, self.variant,
                   _contacts(self.ws, per_day, prefix=f'{prefix}{day}'),
                   timezone.now() - timedelta(days=day + 1))

    def test_no_plan_is_a_no_op(self):
        self.assertIsNone(warming.evaluate(self.ws, today=self.today))

    def test_a_disabled_plan_is_a_no_op(self):
        _plan(self.ws, enabled=False)
        self.assertIsNone(warming.evaluate(self.ws, today=self.today))
        self.assertFalse(WarmingEvent.objects.exists())

    def test_the_first_evaluation_opens_the_window(self):
        _plan(self.ws)
        plan = warming.evaluate(self.ws, today=self.today)

        self.assertEqual(plan.stage_started_on, self.today)
        self.assertEqual(plan.status, 'ramping')
        self.assertEqual(WarmingEvent.objects.get().kind, 'started')

    def test_it_will_not_advance_before_a_full_week_of_sending(self):
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE - 1)

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, 0)
        self.assertFalse(WarmingEvent.objects.filter(kind='advanced').exists())

    def test_a_clean_week_advances_one_rung(self):
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE)

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, 1)
        self.assertEqual(plan.current_cap(), DEFAULT_WARMING_LADDER[1])
        self.assertEqual(plan.stage_started_on, self.today)
        self.assertEqual(plan.sending_days_at_stage, 0)

        event = WarmingEvent.objects.get(kind='advanced')
        self.assertEqual(event.from_cap, DEFAULT_WARMING_LADDER[0])
        self.assertEqual(event.to_cap, DEFAULT_WARMING_LADDER[1])

    def test_it_never_climbs_more_than_one_rung_at_a_time(self):
        """Ten idle weeks are not nine stages of earned reputation."""
        _plan(self.ws, stage_started_on=self.today - timedelta(days=70),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE * 4)

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, 1)

    def test_a_second_evaluation_the_same_day_changes_nothing(self):
        """
        A manual run_outreach alongside the cron must not advance twice in an
        afternoon.
        """
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE)

        warming.evaluate(self.ws, today=self.today)
        warming.evaluate(self.ws, today=self.today)

        self.assertEqual(WarmingPlan.objects.get(workspace=self.ws).stage, 1)
        self.assertEqual(WarmingEvent.objects.filter(kind='advanced').count(), 1)

    def test_a_bad_window_holds_with_a_reason(self):
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE)
        bad = _contacts(self.ws, 2, prefix='angry')
        _sends(self.ws, self.variant, bad, timezone.now() - timedelta(days=1))
        Contact.objects.filter(pk__in=[c.pk for c in bad]).update(
            complained=True, complained_at=timezone.now(),
        )

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, 0)
        self.assertEqual(plan.status, 'holding')
        self.assertTrue(plan.hold_reason)
        self.assertEqual(WarmingEvent.objects.filter(kind='held').count(), 1)

    def test_the_same_hold_is_not_logged_every_day(self):
        """A daily 'held' row would bury the decisions that matter."""
        _plan(self.ws, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE)
        bad = _contacts(self.ws, 2, prefix='angry')
        _sends(self.ws, self.variant, bad, timezone.now() - timedelta(days=1))
        Contact.objects.filter(pk__in=[c.pk for c in bad]).update(
            complained=True, complained_at=timezone.now(),
        )

        warming.evaluate(self.ws, today=self.today)
        WarmingPlan.objects.filter(workspace=self.ws).update(
            last_evaluated_on=self.today - timedelta(days=1))
        warming.evaluate(self.ws, today=self.today)

        self.assertEqual(WarmingEvent.objects.filter(kind='held').count(), 1)

    def test_a_bad_rate_steps_back_without_waiting_out_the_week(self):
        """
        A domain turning bad on day two should not have to finish the week at a
        volume that is already hurting it.
        """
        _plan(self.ws, stage=3, stage_started_on=self.today - timedelta(days=1),
              last_evaluated_on=self.today - timedelta(days=1))
        contacts = _contacts(self.ws, WARMING_MIN_SAMPLE, prefix='vol')
        _sends(self.ws, self.variant, contacts, timezone.now() - timedelta(days=1))
        Contact.objects.filter(pk__in=[c.pk for c in contacts[:20]]).update(
            email_bounced=True, email_bounced_at=timezone.now(),
        )

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, 2)
        self.assertEqual(plan.status, 'holding')
        event = WarmingEvent.objects.get(kind='stepped_back')
        self.assertEqual(event.from_cap, DEFAULT_WARMING_LADDER[3])
        self.assertEqual(event.to_cap, DEFAULT_WARMING_LADDER[2])

    def test_at_the_bottom_of_the_ladder_it_holds_instead_of_stepping_back(self):
        """
        Dropping below the first rung would read as the ramp having finished
        rather than as something being wrong.
        """
        _plan(self.ws, stage=0, stage_started_on=self.today - timedelta(days=1),
              last_evaluated_on=self.today - timedelta(days=1))
        contacts = _contacts(self.ws, WARMING_MIN_SAMPLE, prefix='vol')
        _sends(self.ws, self.variant, contacts, timezone.now() - timedelta(days=1))
        Contact.objects.filter(pk__in=[c.pk for c in contacts[:20]]).update(
            email_bounced=True, email_bounced_at=timezone.now(),
        )

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, 0)
        self.assertEqual(plan.status, 'holding')
        self.assertFalse(WarmingEvent.objects.filter(kind='stepped_back').exists())

    def test_the_top_of_the_ladder_settles_into_cruise(self):
        last = len(DEFAULT_WARMING_LADDER) - 1
        _plan(self.ws, stage=last, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE)

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.stage, last)
        self.assertEqual(plan.status, 'cruising')
        self.assertEqual(WarmingEvent.objects.filter(kind='cruise').count(), 1)

    def test_cruise_is_announced_once(self):
        last = len(DEFAULT_WARMING_LADDER) - 1
        _plan(self.ws, stage=last, stage_started_on=self.today - timedelta(days=10),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(WARMING_DAYS_PER_STAGE)

        warming.evaluate(self.ws, today=self.today)
        WarmingPlan.objects.filter(workspace=self.ws).update(
            last_evaluated_on=self.today - timedelta(days=1))
        warming.evaluate(self.ws, today=self.today)

        self.assertEqual(WarmingEvent.objects.filter(kind='cruise').count(), 1)

    def test_recovering_from_a_hold_clears_the_reason(self):
        _plan(self.ws, stage=1, status='holding', hold_reason='something bad',
              stage_started_on=self.today - timedelta(days=1),
              last_evaluated_on=self.today - timedelta(days=1))
        self._sending_days(1)

        plan = warming.evaluate(self.ws, today=self.today)
        self.assertEqual(plan.status, 'ramping')
        self.assertEqual(plan.hold_reason, '')


class BudgetTests(TestCase):

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('budget', cap=40)

    def _outbound(self, n, when=None):
        when = when or timezone.now()
        contacts = _contacts(self.ws, n, prefix='sent')
        EmailThread.objects.bulk_create([
            EmailThread(contact=c, direction='outbound', subject='s', body='b')
            for c in contacts
        ])
        EmailThread.objects.filter(contact__in=contacts).update(sent_at=when)

    def test_sent_today_counts_every_outbound_path(self):
        """
        Counted off EmailThread rather than VariantSend because AI replies and drip
        emails leave the same domain and only write the former. Counting campaign
        sends alone would let those two double the day's volume unnoticed.
        """
        self._outbound(7)
        self.assertEqual(warming.sent_today(self.ws), 7)

    def test_inbound_mail_is_not_spending_anything(self):
        contact = _contacts(self.ws, 1, prefix='reply')[0]
        EmailThread.objects.create(contact=contact, direction='inbound',
                                   subject='re', body='b')
        self.assertEqual(warming.sent_today(self.ws), 0)

    def test_yesterdays_sends_do_not_count_against_today(self):
        self._outbound(5, when=timezone.now() - timedelta(days=1))
        self.assertEqual(warming.sent_today(self.ws), 0)

    def test_remaining_is_the_cap_less_what_has_gone_out(self):
        _plan(self.ws, stage=0)
        self._outbound(12)
        self.assertEqual(warming.remaining_today(self.ws),
                         DEFAULT_WARMING_LADDER[0] - 12)

    def test_remaining_never_goes_negative(self):
        _plan(self.ws, stage=0)
        self._outbound(DEFAULT_WARMING_LADDER[0] + 25)
        self.assertEqual(warming.remaining_today(self.ws), 0)

    def test_without_a_plan_the_soft_paths_are_told_they_are_ungoverned(self):
        """
        None, not 0. A cap of 0 is the ordinary off switch for campaign outreach,
        and drip has never consulted it — making it do so unconditionally would
        silently stop drip for every workspace with outreach paused.
        """
        self.cfg.cold_lead_emails_per_day = 0
        self.cfg.save()
        self.assertIsNone(warming.budget_remaining(self.ws))

    def test_a_disabled_plan_is_also_ungoverned(self):
        _plan(self.ws, enabled=False)
        self.assertIsNone(warming.budget_remaining(self.ws))

    def test_a_running_plan_governs_the_soft_paths(self):
        _plan(self.ws, stage=0)
        self._outbound(DEFAULT_WARMING_LADDER[0])
        self.assertEqual(warming.budget_remaining(self.ws), 0)


class SenderIntegrationTests(TestCase):
    """The senders have to read the ramp's number, not the settings field."""

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('senders', cap=5)
        self.campaign, self.variant = _campaign(self.ws)
        self.campaign.is_default = True
        self.campaign.save()

    def test_the_hopper_drains_to_the_ramps_cap(self):
        from unittest.mock import patch

        _plan(self.ws, stage=0)  # 40 a day, versus 5 in settings
        for i in range(45):
            Contact.objects.create(workspace=self.ws, name=f'h{i}',
                                   email=f'h{i}@example.com', stage='hopper',
                                   sequence_started=True)

        from crm.services import hopper
        with patch('crm.views._send_variant_outreach', return_value=(True, 'sent')):
            result = hopper.drain(self.ws)

        self.assertEqual(result['sent'], DEFAULT_WARMING_LADDER[0])

    def test_sequences_run_to_the_ramps_cap(self):
        _plan(self.ws, stage=0)
        from crm import sequences
        # No contacts are due, but the cap must have been read from the plan rather
        # than tripping the paused check on the settings value.
        self.assertEqual(sequences.run(self.ws)['reason'], 'nothing_due')

    def test_a_zero_settings_cap_no_longer_pauses_a_running_ramp(self):
        self.cfg.cold_lead_emails_per_day = 0
        self.cfg.save()
        _plan(self.ws, stage=0)
        self.assertEqual(warming.daily_cap(self.ws), DEFAULT_WARMING_LADDER[0])


class WarmingApiTests(TestCase):

    def test_custom_calendar_cadence_is_scoped_to_the_workspace(self):
        response = self.client.post('/api/warming/update/', json.dumps({
            'action': 'enable', 'ladder': [60, 120, 240, 480, 960],
            'days_per_stage': 2, 'calendar_days': True, 'send_weekends': True,
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['days_per_stage'], 2)
        self.assertTrue(body['calendar_days'])
        self.assertTrue(body['send_weekends'])
        other, _, _ = _workspace('other-cadence')
        other_plan = _plan(other)
        self.assertEqual(other_plan.days_per_stage, WARMING_DAYS_PER_STAGE)
        self.assertFalse(other_plan.calendar_days)
        self.assertFalse(other_plan.send_weekends)

    def test_invalid_cadence_is_rejected_before_creating_a_plan(self):
        for settings in [{'days_per_stage': 0}, {'days_per_stage': True},
                         {'days_per_stage': 2.5}, {'calendar_days': 'false'},
                         {'send_weekends': 1}]:
            with self.subTest(settings=settings):
                response = self.client.post('/api/warming/update/',
                    json.dumps({'action': 'enable', **settings}), content_type='application/json')
                self.assertEqual(response.status_code, 400)
                self.assertFalse(WarmingPlan.objects.exists())

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('api')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_it_describes_the_off_state_without_creating_a_plan(self):
        body = self.client.get('/api/warming/').json()

        self.assertFalse(body['enabled'])
        self.assertEqual(body['ladder'], list(DEFAULT_WARMING_LADDER))
        self.assertFalse(WarmingPlan.objects.exists())

    def test_enabling_starts_the_ramp_and_returns_the_live_state(self):
        body = self.client.post('/api/warming/update/',
                                json.dumps({'action': 'enable'}),
                                content_type='application/json').json()

        self.assertTrue(body['enabled'])
        self.assertEqual(body['cap'], DEFAULT_WARMING_LADDER[0])
        self.assertEqual(body['stage'], 0)
        self.assertIsNotNone(body['stage_started_on'])
        self.assertEqual(body['events'][0]['kind'], 'started')

    def test_disabling_hands_the_cap_back_to_settings(self):
        self.client.post('/api/warming/update/', json.dumps({'action': 'enable'}),
                         content_type='application/json')
        body = self.client.post('/api/warming/update/',
                                json.dumps({'action': 'disable'}),
                                content_type='application/json').json()

        self.assertFalse(body['enabled'])
        self.assertEqual(warming.daily_cap(self.ws), 40)

    def test_a_domain_already_warm_can_start_partway_up(self):
        body = self.client.post(
            '/api/warming/update/',
            json.dumps({'action': 'enable', 'stage': 4}),
            content_type='application/json',
        ).json()
        self.assertEqual(body['cap'], DEFAULT_WARMING_LADDER[4])

    def test_a_custom_ladder_is_accepted(self):
        body = self.client.post(
            '/api/warming/update/',
            json.dumps({'action': 'enable', 'ladder': [10, 20, 30]}),
            content_type='application/json',
        ).json()
        self.assertEqual(body['ladder'], [10, 20, 30])

    def test_a_ladder_that_goes_down_is_refused(self):
        """It would read a decrease as progress."""
        resp = self.client.post(
            '/api/warming/update/',
            json.dumps({'action': 'enable', 'ladder': [100, 40]}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(WarmingPlan.objects.filter(enabled=True).exists())

    def test_a_stage_outside_the_ladder_is_refused(self):
        resp = self.client.post(
            '/api/warming/update/',
            json.dumps({'action': 'enable', 'stage': 99}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_an_unknown_action_is_refused(self):
        resp = self.client.post('/api/warming/update/',
                                json.dumps({'action': 'obliterate'}),
                                content_type='application/json')
        self.assertEqual(resp.status_code, 400)

    def test_a_member_cannot_change_the_sending_volume(self):
        member = User.objects.create_user('member', 'member@example.com', 'pw')
        WorkspaceMembership.objects.create(workspace=self.ws, user=member, role='member')
        self.client.force_login(member)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

        resp = self.client.post('/api/warming/update/',
                                json.dumps({'action': 'enable'}),
                                content_type='application/json')
        self.assertEqual(resp.status_code, 403)

    def test_it_reports_each_campaigns_contribution(self):
        campaign_a, variant_a = _campaign(self.ws, name='Casa')
        campaign_b, variant_b = _campaign(self.ws, name='Arco')
        _plan(self.ws, stage_started_on=timezone.localdate() - timedelta(days=2),
              last_evaluated_on=timezone.localdate())
        _sends(self.ws, variant_a, _contacts(self.ws, 3, prefix='a'),
               timezone.now() - timedelta(days=1))
        _sends(self.ws, variant_b, _contacts(self.ws, 5, prefix='b'),
               timezone.now() - timedelta(days=1))

        body = self.client.get('/api/warming/').json()

        self.assertEqual(body['metrics']['sends'], 8)
        by_name = {c['name']: c for c in body['campaigns']}
        self.assertEqual(by_name['Casa']['sends'], 3)
        self.assertEqual(by_name['Arco']['metrics']['sends'], 5)

    def test_the_projected_date_allows_for_the_last_days_sending(self):
        """
        The run that completes the fifth sending day cannot be the run that sees
        five: the ramp is evaluated before the day's sending, so the move lands on
        the run after. A projection a day early names a date the ramp provably
        cannot move on, and reads as a broken ramp.
        """
        _campaign_, variant = _campaign(self.ws)
        today = timezone.localdate()
        _plan(self.ws, stage_started_on=today - timedelta(days=30),
              last_evaluated_on=today)

        # One short of the stage: the last one still has to be sent.
        for day in range(WARMING_DAYS_PER_STAGE - 1):
            _sends(self.ws, variant, _contacts(self.ws, 1, prefix=f'd{day}'),
                   timezone.now() - timedelta(days=day + 1))

        body = self.client.get('/api/warming/').json()
        self.assertEqual(body['sending_days_at_stage'], WARMING_DAYS_PER_STAGE - 1)

        expected, weekdays = today, 0
        while weekdays < 2:                       # the fifth sending day, then the move
            expected += timedelta(days=1)
            if expected.weekday() < 5:
                weekdays += 1
        self.assertEqual(body['next_advance_on'], expected.isoformat())

    def test_a_holding_plan_projects_no_next_date(self):
        _plan(self.ws, status='holding', hold_reason='too many complaints',
              stage_started_on=timezone.localdate(),
              last_evaluated_on=timezone.localdate())

        body = self.client.get('/api/warming/').json()
        self.assertIsNone(body['next_advance_on'])
        self.assertEqual(body['hold_reason'], 'too many complaints')

    def test_it_needs_a_workspace(self):
        session = self.client.session
        del session['active_workspace_id']
        session.save()
        self.assertEqual(self.client.get('/api/warming/').status_code, 403)


class SettingsCapTests(TestCase):
    """
    Two editable fields both claiming to be the daily cap is how a ramp gets
    silently overridden, so while one is running the settings field is inert.
    """

    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('settings', cap=40)
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _save(self, value):
        return self.client.post('/api/settings/',
                                json.dumps({'cold_lead_emails_per_day': value}),
                                content_type='application/json')

    def test_without_a_ramp_the_field_still_saves(self):
        self._save(75)
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.cold_lead_emails_per_day, 75)

    def test_a_running_ramp_makes_the_field_inert(self):
        _plan(self.ws, stage=2)
        self._save(9999)

        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.cold_lead_emails_per_day, 40)
        self.assertEqual(warming.daily_cap(self.ws), DEFAULT_WARMING_LADDER[2])

    def test_the_page_shows_the_ramps_number_and_disables_the_input(self):
        _plan(self.ws, stage=2)
        html = self.client.get('/settings/').content.decode()

        self.assertIn(f'value="{DEFAULT_WARMING_LADDER[2]}"', html)
        self.assertIn('disabled', html)
        self.assertIn('Domain Warming', html)


class WarmingPageTests(TestCase):
    def setUp(self):
        self.ws, self.owner, self.cfg = _workspace('render')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_dedicated_page_has_dashboard_and_scoped_data(self):
        response = self.client.get('/warming/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<h1>Domain Warming</h1>')
        self.assertContains(response, 'Sending health')
        self.assertContains(response, 'Recent decisions')
        self.assertContains(response, 'warming-data')
        self.assertContains(response, 'warming-toggle')
        self.assertNotContains(response, 'Workspace overview')
        self.assertIn('csrftoken', response.cookies)

    def test_old_workspace_page_redirects(self):
        self.assertRedirects(self.client.get('/overview/workspace/'), '/warming/')

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get('/warming/').status_code, 302)

    def test_paused_plan_preserves_resume_stage_in_preview(self):
        from crm.models import WarmingPlan
        plan = WarmingPlan.objects.create(workspace=self.ws, enabled=False, stage=2)
        payload = self.client.get('/api/warming/').json()
        self.assertEqual(payload['stage'], 2)
        self.assertEqual(payload['ladder'], plan.get_ladder())
