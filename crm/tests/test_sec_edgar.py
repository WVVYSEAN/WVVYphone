from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from crm.models import Company, CompanyActivity, Workspace, WorkspaceMembership
from crm.services.sec_edgar import EdgarError, fetch_submissions, filing_events, normalize_cik, sync_company


def submissions():
    return {'cik': '12345', 'name': 'Example Capital LLC', 'filings': {'recent': {
        'accessionNumber': ['0000012345-26-000001', '0000012345-26-000002'],
        'filingDate': [timezone.now().date().isoformat()] * 2, 'form': ['13F-HR', 'D/A']}}}


class EdgarSyncTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('sec', 'sec@example.com')
        self.ws = Workspace.objects.create(name='SEC test', owner=self.user)
        WorkspaceMembership.objects.create(user=self.user, workspace=self.ws, role='owner')
        self.company = Company.objects.create(workspace=self.ws, company_name='Example', sec_cik='0000012345',
            sec_verified_cik='0000012345', sec_verified_at=timezone.now(), sec_sync_enabled=True)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        self.url = reverse('company_profile') + '?name=example'

    def test_cik_validation(self):
        self.assertEqual(normalize_cik('12345'), '0000012345')
        for value in ('0', '12345678901', '../123', '１２３', ''):
            with self.assertRaises(EdgarError):
                normalize_cik(value)

    @override_settings(SEC_USER_AGENT='WVVYReach contact@example.com')
    @patch('crm.services.sec_edgar.time.sleep')
    @patch('crm.services.sec_edgar.requests.get')
    def test_fixed_endpoint_identity_timeout_and_throttle(self, get, sleep):
        get.return_value = Mock(status_code=200)
        get.return_value.json.return_value = submissions()
        self.assertEqual(fetch_submissions('12345')['name'], 'Example Capital LLC')
        self.assertEqual(get.call_args.args[0], 'https://data.sec.gov/submissions/CIK0000012345.json')
        self.assertIn('contact@example.com', get.call_args.kwargs['headers']['User-Agent'])
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        sleep.assert_called_once_with(1)
        get.return_value.status_code = 429
        with self.assertRaisesMessage(EdgarError, 'temporarily limited'):
            fetch_submissions('12345')

    @override_settings(SEC_USER_AGENT='')
    @patch('crm.services.sec_edgar.requests.get')
    def test_missing_identity_fails_before_request(self, get):
        with self.assertRaises(EdgarError):
            fetch_submissions('12345')
        get.assert_not_called()

    @patch('crm.services.sec_edgar.fetch_submissions', side_effect=lambda cik: submissions())
    def test_sync_is_idempotent_and_records_source_and_filing_date(self, fetch):
        self.assertEqual(sync_company(self.company), 2)
        self.assertEqual(sync_company(self.company), 0)
        item = CompanyActivity.objects.get(external_id='0000012345-26-000001')
        self.assertEqual(item.filing_date, timezone.now().date())
        self.assertIn('/12345/000001234526000001/', item.source_url)
        self.company.refresh_from_db()
        self.assertIsNotNone(self.company.sec_last_synced_at)
        self.assertEqual(self.company.sec_last_error, '')
        response = self.client.get(self.url)
        self.assertContains(response, 'Connected')
        self.assertContains(response, 'View SEC filing')

    @patch('crm.services.sec_edgar.fetch_submissions', side_effect=EdgarError('SEC temporarily unavailable'))
    def test_failure_keeps_previous_data_and_last_success(self, fetch):
        before = timezone.now() - timedelta(days=1)
        self.company.sec_last_synced_at = before
        self.company.save()
        CompanyActivity.objects.create(company=self.company, title='Previous filing', source='sec_edgar')
        with self.assertRaises(EdgarError):
            sync_company(self.company)
        self.company.refresh_from_db()
        self.assertEqual(self.company.sec_last_synced_at, before)
        self.assertIsNotNone(self.company.sec_last_checked_at)
        self.assertEqual(self.company.activities.count(), 1)

    @patch('crm.services.sec_edgar.fetch_submissions')
    def test_unreviewed_or_changed_matches_never_fetch(self, fetch):
        self.company.sec_verified_cik = '0000099999'
        with self.assertRaises(EdgarError):
            sync_company(self.company)
        fetch.assert_not_called()

    def test_filters_exclude_old_future_unsupported_and_invalid_accessions(self):
        data = submissions()
        recent = data['filings']['recent']
        recent['filingDate'][0] = (timezone.now().date() - timedelta(days=366)).isoformat()
        recent['accessionNumber'][1] = '../../bad'
        self.assertEqual(filing_events(data), [])
        data = submissions()
        data['filings']['recent']['form'] = ['4', '13F-HR']
        self.assertEqual(len(filing_events(data)), 1)
        data['filings']['recent']['filingDate'][1] = (timezone.now().date() + timedelta(days=1)).isoformat()
        self.assertEqual(filing_events(data), [])

    @patch('crm.company_views.fetch_submissions', return_value=submissions())
    @patch('crm.company_views.sync_company', return_value=0)
    def test_connect_requires_review_and_non_admin_cannot_connect(self, sync, fetch):
        response = self.client.post(self.url, {'action': 'edgar_lookup'})
        self.assertContains(response, 'Review the company match')
        self.assertEqual(self.client.post(self.url, {'action': 'edgar_connect'}).status_code, 400)
        sync.assert_not_called()
        data = {'action': 'edgar_connect', 'reviewed_cik': self.company.sec_cik,
                'reviewed_name': 'Example Capital LLC', 'confirm_match': 'yes'}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        sync.assert_called_once()
        WorkspaceMembership.objects.filter(workspace=self.ws).update(role='member')
        self.assertEqual(self.client.post(self.url, data).status_code, 400)

    def test_cik_change_disconnects_and_preserves_history(self):
        CompanyActivity.objects.create(company=self.company, title='Old entity filing', source='sec_edgar')
        self.assertEqual(self.client.post(self.url, {'action': 'profile', 'sec_cik': '54321'}).status_code, 302)
        self.company.refresh_from_db()
        self.assertFalse(self.company.sec_sync_enabled)
        self.assertEqual(self.company.sec_verified_cik, '')
        self.assertIsNone(self.company.sec_verified_at)
        self.assertEqual(self.company.activities.filter(source='sec_edgar').count(), 1)

    def test_other_workspace_match_is_inaccessible(self):
        other = Workspace.objects.create(name='Other', owner=self.user)
        Company.objects.create(workspace=other, company_name='Private SEC company', sec_cik='0000012345')
        self.assertEqual(self.client.post(reverse('company_profile') + '?name=private+sec+company',
                                         {'action': 'edgar_sync'}).status_code, 404)
