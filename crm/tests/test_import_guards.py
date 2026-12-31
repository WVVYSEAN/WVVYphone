"""
Tests for the guards around email validation during an Apify import.

Apify bills on scrape, so an import that silently discards everything costs
real money. These cover refusing to start, stopping mid-run, and re-importing
a dataset that has already been paid for.

Run with: python manage.py test crm.tests.test_import_guards
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from crm.models import (
    ApifyRun, ApifySearch, Contact, HeatSettings, TaskJob,
    Workspace, WorkspaceMembership,
)

User = get_user_model()


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws   = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    HeatSettings.get_for_workspace(ws)
    return ws, user


class CreditBalanceTests(TestCase):

    @override_settings(ZERO_BOUNCE_API_KEY='')
    def test_no_key_reads_as_zero_and_is_unusable(self):
        from crm.services import zerobounce
        self.assertEqual(zerobounce.credit_balance(), 0)
        ok, reason = zerobounce.usable()
        self.assertFalse(ok)
        self.assertIn('not configured', reason)

    @override_settings(ZERO_BOUNCE_API_KEY='k')
    def test_empty_balance_is_unusable(self):
        from crm.services import zerobounce
        with patch('crm.services.zerobounce.credit_balance', return_value=0):
            ok, reason = zerobounce.usable()
        self.assertFalse(ok)
        self.assertIn('0 credits', reason)
        self.assertIn('re-import', reason)

    @override_settings(ZERO_BOUNCE_API_KEY='k')
    def test_a_lookup_failure_does_not_block_the_import(self):
        from crm.services import zerobounce
        with patch('crm.services.zerobounce.credit_balance', return_value=None):
            ok, _ = zerobounce.usable()
        self.assertTrue(ok)

    @override_settings(ZERO_BOUNCE_API_KEY='k')
    def test_invalid_key_reported_as_minus_one_reads_as_zero(self):
        from crm.services import zerobounce
        with patch('crm.services.zerobounce.requests.get') as get:
            get.return_value.json.return_value = {'Credits': '-1'}
            get.return_value.raise_for_status.return_value = None
            self.assertEqual(zerobounce.credit_balance(), 0)


class ImportGuardTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('guard')
        self.search = ApifySearch.objects.create(
            workspace=self.ws, user=self.user, name='S', filters={},
        )
        self.run = ApifyRun.objects.create(
            workspace=self.ws, user=self.user, search=self.search,
            apify_run_id='run-1', apify_dataset_id='ds-1', status='RUNNING',
        )
        self.job = TaskJob.objects.create(workspace=self.ws, apify_run=self.run,
                                          task_type='apify_import')

    def _rows(self, n):
        return [{'fullName': f'Lead {i}', 'email': f'lead{i}@co.com',
                 'organizationName': 'Co', 'phone': '+14155552671'} for i in range(n)]

    def test_import_refuses_to_start_without_credits(self):
        from crm import tasks
        with patch('crm.services.zerobounce.usable', return_value=(False, 'no credits')):
            with patch.object(tasks, '_fetch_dataset_pages') as fetch:
                tasks.run_apify_import(self.run.pk, self.job.pk)

        fetch.assert_not_called()
        self.job.refresh_from_db()
        self.run.refresh_from_db()
        self.assertEqual(self.job.status, 'failed')
        self.assertIn('no credits', self.job.error_message)
        self.assertEqual(self.run.status, 'FAILED')
        self.assertEqual(Contact.objects.count(), 0)

    def test_a_refused_import_keeps_the_dataset_for_a_retry(self):
        from crm import tasks
        with patch('crm.services.zerobounce.usable', return_value=(False, 'no credits')):
            tasks.run_apify_import(self.run.pk, self.job.pk)

        self.run.refresh_from_db()
        self.assertEqual(self.run.apify_dataset_id, 'ds-1')

    def test_import_stops_when_validation_starts_failing_mid_run(self):
        from crm import tasks
        rows = self._rows(200)

        # First 10 validate normally, then the account runs dry.
        answers = [(True, 'valid')] * 10 + [(False, 'unknown')] * 190
        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')):
            with patch.object(tasks, '_fetch_dataset_pages', return_value=iter([rows])):
                with patch('crm.services.zerobounce.is_email_deliverable',
                           side_effect=answers):
                    tasks.run_apify_import(self.run.pk, self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'failed')
        self.assertIn('stopped answering', self.job.error_message)
        # The 10 good leads are kept; the rest are left for a retry rather
        # than being burned through and discarded.
        self.assertEqual(Contact.objects.count(), 10)

    def test_occasional_unknowns_do_not_stop_the_import(self):
        from crm import tasks
        rows = self._rows(60)

        # An 'unknown' every other lead is a verdict, not an outage.
        answers = []
        for i in range(60):
            answers.append((False, 'unknown') if i % 2 else (True, 'valid'))

        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')):
            with patch.object(tasks, '_fetch_dataset_pages', return_value=iter([rows])):
                with patch('crm.services.zerobounce.is_email_deliverable',
                           side_effect=answers):
                    tasks.run_apify_import(self.run.pk, self.job.pk)

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'succeeded')
        self.assertEqual(Contact.objects.count(), 30)


class ReimportTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('reimport')
        self.search = ApifySearch.objects.create(
            workspace=self.ws, user=self.user, name='S', filters={},
        )
        self.run = ApifyRun.objects.create(
            workspace=self.ws, user=self.user, search=self.search,
            apify_run_id='run-1', apify_dataset_id='ds-1', status='FAILED',
            error_message='ZeroBounce has 0 credits left.',
        )
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        self.url = reverse('apify_reimport_run', args=[self.run.pk])

    def test_reimport_restarts_the_job_and_clears_the_error(self):
        with patch('threading.Thread') as thread:
            resp = self.client.post(self.url)

        self.assertEqual(resp.status_code, 200)
        thread.assert_called_once()
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'RUNNING')
        self.assertEqual(self.run.error_message, '')

    def test_reimport_reuses_the_runs_existing_job(self):
        job = TaskJob.objects.create(workspace=self.ws, apify_run=self.run,
                                     task_type='apify_import', status='failed',
                                     error_message='boom', leads_imported=3)

        with patch('threading.Thread'):
            resp = self.client.post(self.url)

        self.assertEqual(TaskJob.objects.count(), 1)
        self.assertEqual(resp.json()['job_id'], job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'pending')
        self.assertEqual(job.error_message, '')
        self.assertEqual(job.leads_imported, 0)

    def test_run_without_a_dataset_cannot_be_reimported(self):
        self.run.apify_dataset_id = ''
        self.run.save()

        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('nothing to import', resp.json()['error'])

    def test_cannot_reimport_another_workspaces_run(self):
        other_ws, other_user = _make_workspace('other')
        theirs = ApifyRun.objects.create(
            workspace=other_ws, user=other_user, apify_run_id='r2',
            apify_dataset_id='ds-2', status='FAILED',
        )
        resp = self.client.post(reverse('apify_reimport_run', args=[theirs.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_running_import_is_not_restarted(self):
        TaskJob.objects.create(workspace=self.ws, apify_run=self.run,
                               task_type='apify_import', status='running')
        with patch('threading.Thread') as thread:
            resp = self.client.post(self.url)

        self.assertEqual(resp.status_code, 400)
        thread.assert_not_called()


@override_settings(APIFY_WEBHOOK_SECRET='test-webhook-secret')
class WebhookDatasetTests(TestCase):
    """An aborted scrape has still been billed — keep its dataset reachable."""

    def setUp(self):
        self.ws, self.user = _make_workspace('webhook')
        self.run = ApifyRun.objects.create(
            workspace=self.ws, user=self.user, apify_run_id='run-9',
            status='RUNNING',
        )

    def _post(self, event_type):
        import json as _json
        return self.client.post(
            '/apify/webhook/?secret=test-webhook-secret',
            data=_json.dumps({
                'eventType': event_type,
                'resource': {'id': 'run-9', 'defaultDatasetId': 'ds-9',
                             'statusMessage': 'stopped'},
            }),
            content_type='application/json',
        )

    def test_aborted_run_keeps_its_dataset(self):
        self._post('ACTOR.RUN.ABORTED')
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'ABORTED')
        self.assertEqual(self.run.apify_dataset_id, 'ds-9')

    def test_failed_run_keeps_its_dataset(self):
        self._post('ACTOR.RUN.FAILED')
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'FAILED')
        self.assertEqual(self.run.apify_dataset_id, 'ds-9')

    def test_an_aborted_run_can_then_be_reimported(self):
        self._post('ACTOR.RUN.ABORTED')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

        with patch('threading.Thread'):
            resp = self.client.post(reverse('apify_reimport_run', args=[self.run.pk]))
        self.assertEqual(resp.status_code, 200)


class CreditWarningBannerTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('banner')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _get(self, credits):
        with patch('crm.services.zerobounce.credit_balance', return_value=credits):
            return self.client.get('/leads/search/')

    def test_empty_balance_is_called_out(self):
        resp = self._get(0)
        self.assertContains(resp, 'no credits left')

    def test_low_balance_is_called_out(self):
        resp = self._get(250)
        self.assertContains(resp, '250 credits left')

    def test_healthy_balance_shows_no_warning(self):
        resp = self._get(50000)
        self.assertNotContains(resp, 'credits left')
