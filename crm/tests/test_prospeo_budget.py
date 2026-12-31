from datetime import timedelta
from unittest import mock

import requests
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from crm.models import ProspeoAllowance, TaskJob
from crm.services import prospeo
from crm.services.prospeo_budget import key_digest, snapshot
from crm.tests import test_prospeo as base
from crm.tests.test_prospeo import _enriched, _response


class AllowanceTests(TestCase):
    def setUp(self):
        self.row = ProspeoAllowance.objects.create(
            key_digest=key_digest('shared-key'), category='enrich', remaining=5,
            daily_limit=2000, resets_at=timezone.now() + timedelta(hours=4))

    @mock.patch('crm.services.prospeo.requests.post')
    def test_refuses_batch_larger_than_observed_remaining(self, post):
        with self.assertRaises(prospeo.ProspeoError) as exc:
            prospeo._post('shared-key', 'bulk-enrich-person', {'data': [{}] * 6})
        self.assertEqual(exc.exception.code, 'DAILY_LIMIT')
        post.assert_not_called()

    @mock.patch('crm.services.prospeo.requests.post')
    def test_search_headers_do_not_overwrite_enrichment_allowance(self, post):
        post.return_value = _response(200, {}, {'x-daily-request-left': '999'})
        prospeo._post('shared-key', 'search-person', {})
        self.assertEqual(snapshot('shared-key')['remaining'], 5)
        self.assertEqual(snapshot('shared-key', 'search')['remaining'], 999)

    @mock.patch('crm.services.prospeo.requests.post')
    def test_response_reconciles_reservation_for_shared_key(self, post):
        post.return_value = _response(200, {}, {'x-daily-request-left': '2', 'x-daily-reset-seconds': '3600'})
        prospeo._post('shared-key', 'bulk-enrich-person', {'data': [{}, {}]})
        self.assertEqual(snapshot('shared-key')['remaining'], 2)
        self.assertEqual(ProspeoAllowance.objects.filter(category='enrich').count(), 1)
        self.assertIsNone(snapshot('other-key')['remaining'])

    @mock.patch('crm.services.prospeo.requests.post', side_effect=requests.Timeout)
    def test_ambiguous_timeout_keeps_reservation(self, post):
        with self.assertRaises(prospeo.ProspeoError):
            prospeo._post('shared-key', 'bulk-enrich-person', {'data': [{}, {}]})
        self.assertEqual(snapshot('shared-key')['remaining'], 3)

    def test_expired_rolling_window_does_not_assume_full_allowance(self):
        self.row.resets_at = timezone.now() - timedelta(seconds=1)
        self.row.save()
        self.assertIsNone(snapshot('shared-key')['remaining'])

    @mock.patch('crm.services.prospeo.requests.post')
    def test_confirmed_failure_without_headers_releases_reservation(self, post):
        post.return_value = _response(400, {'error': True, 'error_code': 'NO_MATCH'})
        with self.assertRaises(prospeo.ProspeoError):
            prospeo._post('shared-key', 'enrich-person', {'data': {'person_id': 'missing'}})
        self.assertEqual(snapshot('shared-key')['remaining'], 5)

    @mock.patch.object(prospeo, 'account_information', return_value={'remaining_credits': 300, 'current_plan': 'STARTER'})
    def test_max_is_limited_by_both_credits_and_daily_remaining(self, account):
        data = prospeo.availability('shared-key')
        self.assertEqual(data['max_contacts'], 5)
        self.assertFalse(data['estimated'])
        data = prospeo.availability('unknown-key')
        self.assertEqual(data['max_contacts'], 300)
        self.assertTrue(data['estimated'])


class ImportBudgetTests(TestCase):
    setUp = base.ProspeoImportTaskTests.setUp
    _enrich = base.ProspeoImportTaskTests._enrich
    _run = base.ProspeoImportTaskTests._run

    def test_two_thousand_requested_with_230_skips_imports_1770(self):
        ProspeoAllowance.objects.create(key_digest=key_digest('key'), category='enrich', remaining=2000)
        def enrich(token, ids):
            self.enrich_calls.append(list(ids))
            return [_enriched(pid) for pid in ids if int(pid[2:]) > 230], len(ids)
        prospeo.bulk_enrich.side_effect = enrich
        self._run(2000, person_ids=[f'pp{i}' for i in range(1, 2101)])
        self.assertEqual(self.job.status, 'succeeded')
        self.assertEqual((self.job.leads_total, self.job.leads_filtered, self.job.leads_imported), (2000, 230, 1770))
        self.assertEqual(sum(map(len, self.enrich_calls)), 2000)

    def test_stops_cleanly_when_allowance_is_exhausted(self):
        row = ProspeoAllowance.objects.create(key_digest=key_digest('key'), category='enrich', remaining=2)
        def enrich(token, ids):
            self.enrich_calls.append(list(ids))
            row.remaining -= len(ids)
            row.save()
            return [_enriched(pid) for pid in ids], len(ids)
        prospeo.bulk_enrich.side_effect = enrich
        self._run(10)
        self.assertEqual(self.job.status, 'succeeded')
        self.assertEqual(self.job.leads_imported, 2)
        self.assertIn('allowance', self.job.result_message)
        self.assertEqual(sum(map(len, self.enrich_calls)), 2)

    def test_partial_single_enrichment_results_are_not_lost(self):
        exc = prospeo.ProspeoError('Daily allowance reached', 'DAILY_LIMIT')
        exc.partial_matches = [_enriched('pp1')]
        exc.partial_requested = 1
        prospeo.bulk_enrich.side_effect = exc
        self._run(5)
        self.assertEqual(self.job.leads_imported, 1)
        self.assertEqual(self.job.leads_total, 1)

    def test_repeated_candidate_is_counted_once_per_requested_slot(self):
        self._run(3, person_ids=['pp1', 'pp1', 'pp2', 'pp3'])
        self.assertEqual(self.job.leads_imported, 2)
        self.assertEqual(self.job.leads_filtered, 1)
        self.assertEqual(self.job.leads_total, 3)


class MaxEndpointTests(TestCase):
    setUp = base.ProspeoEndpointTests.setUp
    _set_key = base.ProspeoEndpointTests._set_key
    _import = base.ProspeoEndpointTests._import

    @mock.patch('threading.Thread')
    @mock.patch.object(prospeo, 'availability', return_value={'max_contacts': 123})
    def test_max_uses_server_availability(self, availability, thread):
        self._set_key()
        response = self._import({'count': 'max', 'filters': {}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 123)
        self.assertEqual(TaskJob.objects.get(pk=response.json()['job_id']).requested_limit, 123)

    @mock.patch('threading.Thread')
    def test_numeric_request_is_clamped_to_daily_remaining(self, thread):
        self._set_key()
        ProspeoAllowance.objects.create(key_digest=key_digest('key'), category='enrich', remaining=17)
        response = self._import({'count': 2000})
        self.assertEqual(response.json()['count'], 17)

    @mock.patch('threading.Thread')
    @mock.patch.object(prospeo, 'availability', return_value={'max_contacts': 0})
    def test_no_job_when_max_is_zero(self, availability, thread):
        self._set_key()
        self.assertEqual(self._import({'count': 'max'}).status_code, 400)
        thread.assert_not_called()

    @mock.patch.object(prospeo, 'availability', return_value={'max_contacts': 18, 'estimated': False})
    def test_availability_uses_active_workspace_key(self, availability):
        self._set_key()
        response = self.client.get(reverse('prospeo_availability'))
        self.assertEqual(response.json()['max_contacts'], 18)
        availability.assert_called_once_with('key')
