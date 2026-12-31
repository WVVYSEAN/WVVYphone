import json
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from crm.models import ContactList, HeatSettings, ProspeoAllowance, ProspeoSchedule, TaskJob
from crm.services.prospeo_budget import key_digest
from crm.services.prospeo_schedules import next_occurrence, run_due_schedule
from crm.tests.test_prospeo import _make_workspace


class RecurrenceTests(TestCase):
    def schedule(self, start, frequency):
        return ProspeoSchedule(starts_at=start, frequency=frequency, timezone_name='America/Chicago')

    def test_all_day_intervals_keep_local_time_across_dst(self):
        zone = ZoneInfo('America/Chicago')
        start = datetime(2027, 3, 13, 10, tzinfo=zone)
        for days in [1, 2, 3, 4, 5, 6, 7, 14]:
            with self.subTest(days=days):
                schedule = self.schedule(start, f'{days}d')
                result = next_occurrence(schedule, start).astimezone(zone)
                self.assertEqual(result.date(), start.date() + timedelta(days=days))
                self.assertEqual(result.hour, 10)

    def test_monthly_clamps_february_then_returns_to_original_day(self):
        zone = ZoneInfo('America/Chicago')
        start = datetime(2027, 1, 31, 10, tzinfo=zone)
        schedule = self.schedule(start, 'monthly')
        feb = next_occurrence(schedule, start).astimezone(zone)
        self.assertEqual((feb.month, feb.day), (2, 28))
        march = next_occurrence(schedule, feb).astimezone(zone)
        self.assertEqual((march.month, march.day), (3, 31))

    def test_nonexistent_recurrence_time_moves_forward(self):
        zone = ZoneInfo('America/Chicago')
        start = datetime(2027, 3, 13, 2, 30, tzinfo=zone)
        result = next_occurrence(self.schedule(start, '1d'), start).astimezone(zone)
        self.assertEqual((result.day, result.hour, result.minute), (14, 3, 30))

    def test_fall_back_runs_only_once(self):
        zone = ZoneInfo('America/Chicago')
        start = datetime(2027, 11, 6, 1, 30, tzinfo=zone)
        schedule = self.schedule(start, '1d')
        first = next_occurrence(schedule, start)
        second = next_occurrence(schedule, first).astimezone(zone)
        self.assertEqual(second.day, 8)

    def test_missed_runs_are_skipped(self):
        start = datetime(2026, 1, 1, 16, tzinfo=dt_timezone.utc)
        after = datetime(2026, 12, 22, 17, tzinfo=dt_timezone.utc)
        result = next_occurrence(self.schedule(start, '2d'), after)
        self.assertGreater(result, after)
        self.assertLessEqual(result, after + timedelta(days=2))


class ScheduleEndpointTests(TestCase):
    def setUp(self):
        self.ws, self.user = _make_workspace('schedules')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.prospeo_api_key = 'schedule-key'
        cfg.save()
        self.future = (timezone.now() + timedelta(days=1)).replace(tzinfo=None, second=0, microsecond=0)

    def create(self, **changes):
        body = dict(name='US founders', frequency='2d', starts_at=self.future.isoformat(),
                    timezone='UTC', count='max', filters={'person_locations': ['United States']})
        body.update(changes)
        return self.client.post(reverse('prospeo_schedules'), json.dumps(body), content_type='application/json')

    def action(self, pk, action, **body):
        return self.client.post(reverse('prospeo_schedule_action', args=[pk, action]), json.dumps(body), content_type='application/json')

    def test_create_list_toggle_delete(self):
        response = self.create()
        self.assertEqual(response.status_code, 201)
        pk = response.json()['id']
        row = self.client.get(reverse('prospeo_schedules')).json()['schedules'][0]
        self.assertEqual(row['name'], 'US founders')
        self.assertTrue(row['enabled'])
        self.assertEqual(self.action(pk, 'toggle', enabled=False).status_code, 200)
        self.assertFalse(ProspeoSchedule.objects.get(pk=pk).enabled)
        self.assertEqual(self.action(pk, 'toggle', enabled=True).status_code, 200)
        self.assertTrue(ProspeoSchedule.objects.get(pk=pk).enabled)
        self.assertEqual(self.action(pk, 'delete').status_code, 200)
        self.assertFalse(ProspeoSchedule.objects.filter(pk=pk).exists())

    def test_bad_inputs(self):
        for changes in [{'name': ''}, {'frequency': 'bad'}, {'count': '-1'}, {'count': '100000'},
                        {'timezone': 'not-a-zone'}, {'starts_at': 'yesterday'}, {'filters': ['bad']},
                        {'starts_at': '2027-03-14T02:30', 'timezone': 'America/Chicago'}]:
            with self.subTest(changes=changes):
                self.assertEqual(self.create(**changes).status_code, 400)

    def test_workspace_isolation_and_reference_validation(self):
        other, owner = _make_workspace('other-schedule')
        contact_list = ContactList.objects.create(workspace=other, name='Private')
        self.assertEqual(self.create(list_id=contact_list.pk).status_code, 400)
        foreign = ProspeoSchedule.objects.create(workspace=other, created_by=owner, name='Other',
                    frequency='once', starts_at=timezone.now(), next_run_at=timezone.now())
        self.assertEqual(self.action(foreign.pk, 'delete').status_code, 404)
        self.assertEqual(self.action(foreign.pk, 'toggle', enabled=False).status_code, 404)
        self.assertEqual(self.client.get(reverse('prospeo_schedules')).json()['schedules'], [])

    def test_cannot_enable_a_finished_one_time_schedule(self):
        pk = self.create(frequency='once').json()['id']
        ProspeoSchedule.objects.filter(pk=pk).update(enabled=False, starts_at=timezone.now() - timedelta(days=1))
        self.assertEqual(self.action(pk, 'toggle', enabled=True).status_code, 400)

    @mock.patch('crm.views._zerobounce_warning', return_value=None)
    def test_schedule_page_reuses_filters_and_shows_controls(self, warning):
        response = self.client.get(reverse('prospeo_schedule_page'))
        self.assertContains(response, 'id="schedule-form"')
        self.assertContains(response, 'data-key="job_titles"')
        self.assertContains(response, 'id="schedule-list-panel"')
        self.assertContains(response, 'Every 6th day')
        search = self.client.get(reverse('prospeo_search_page'))
        self.assertContains(search, 'Schedule Search')
        self.assertNotContains(search, 'id="schedule-form"')


class ScheduleExecutionTests(TestCase):
    def setUp(self):
        self.ws, self.user = _make_workspace('runner')
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.prospeo_api_key = 'runner-key'
        cfg.save()
        self.now = timezone.now()
        self.schedule = ProspeoSchedule.objects.create(workspace=self.ws, created_by=self.user,
            name='Daily', filters={}, import_count='2000', frequency='1d',
            starts_at=self.now - timedelta(days=1), next_run_at=self.now - timedelta(minutes=1))

    @mock.patch('crm.tasks.run_prospeo_import')
    def test_claim_once_and_cap_to_allowance(self, run):
        ProspeoAllowance.objects.create(key_digest=key_digest('runner-key'), category='enrich', remaining=17)
        self.assertTrue(run_due_schedule(self.schedule.pk, self.now))
        self.assertFalse(run_due_schedule(self.schedule.pk, self.now))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2], 17)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.last_job.requested_limit, 17)
        self.assertGreater(self.schedule.next_run_at, self.now)

    @mock.patch('crm.tasks.run_prospeo_import')
    def test_once_disables_after_claim(self, run):
        self.schedule.frequency = 'once'
        self.schedule.save()
        run_due_schedule(self.schedule.pk, self.now)
        self.schedule.refresh_from_db()
        self.assertFalse(self.schedule.enabled)
        self.assertIsNone(self.schedule.next_run_at)

    @mock.patch('crm.tasks.run_prospeo_import')
    def test_disabled_deleted_and_busy_schedules_do_not_run(self, run):
        self.schedule.enabled = False
        self.schedule.save()
        self.assertFalse(run_due_schedule(self.schedule.pk, self.now))
        self.schedule.enabled = True
        self.schedule.save()
        TaskJob.objects.create(workspace=self.ws, task_type='prospeo_import')
        self.assertFalse(run_due_schedule(self.schedule.pk, self.now))
        pk = self.schedule.pk
        self.schedule.delete()
        self.assertFalse(run_due_schedule(pk, self.now))
        run.assert_not_called()

    @mock.patch('crm.tasks.run_prospeo_import')
    def test_exhausted_budget_records_skip(self, run):
        ProspeoAllowance.objects.create(key_digest=key_digest('runner-key'), category='enrich', remaining=0)
        self.assertFalse(run_due_schedule(self.schedule.pk, self.now))
        self.schedule.refresh_from_db()
        self.assertIn('allowance', self.schedule.last_result)
        self.assertGreater(self.schedule.next_run_at, self.now)
        run.assert_not_called()

    @mock.patch('crm.tasks.run_prospeo_import')
    def test_revoked_membership_disables_schedule(self, run):
        self.ws.memberships.all().delete()
        self.assertFalse(run_due_schedule(self.schedule.pk, self.now))
        self.schedule.refresh_from_db()
        self.assertFalse(self.schedule.enabled)
        self.assertIn('access', self.schedule.last_result)
        run.assert_not_called()
