from unittest.mock import patch
from django.test import TestCase
from django.urls import reverse
from crm.models import Company
from crm.services import gleif
from crm.tests.test_company_directory import CompanyDirectoryTests

LEI = '254900LMFT1CY9IYB476'
RECORD = {'id': LEI, 'attributes': {'lei': LEI, 'entity': {'legalName': {'name': 'ACME INC'},
    'headquartersAddress': {'city': 'NEW YORK', 'region': 'US-NY', 'country': 'US'},
    'legalAddress': {'city': 'WILMINGTON', 'region': 'US-DE', 'country': 'US'}, 'status': 'ACTIVE'},
    'registration': {'status': 'ISSUED'}}, 'relationships': {'direct-parent': {'links': {'related': 'https://evil.example/'}}}}


class GleifTests(TestCase):
    def setUp(self):
        CompanyDirectoryTests.setUp(self)
        from crm.models import WorkspaceMembership
        WorkspaceMembership.objects.filter(workspace=self.ws, user=self.user).update(role='admin')

    def test_normalization_keeps_legal_and_headquarters_distinct(self):
        data = gleif.normalize(RECORD)
        self.assertIn('NEW YORK', data['headquarters'])
        self.assertIn('WILMINGTON', data['legal_address'])
        self.assertEqual(data['relationships'], [])
        with self.assertRaises(gleif.GleifError):
            gleif.fetch('../../anything')

    def test_save_preserves_curated_location_and_financial_data(self):
        company = Company.objects.create(workspace=self.ws, company_name='Acme', hq_location='Austin, Texas', valuation=100000000)
        saved = gleif.connect(company, gleif.normalize(RECORD), self.user)
        self.assertEqual(saved.hq_location, 'Austin, Texas')
        self.assertEqual(saved.valuation, 100000000)
        self.assertEqual(saved.lei, LEI)
        self.assertEqual(saved.activities.count(), 1)

    @patch('crm.services.gleif.fetch')
    @patch('crm.services.gleif.search', return_value=[gleif.normalize(RECORD)])
    def test_review_required_before_connecting(self, search, fetch):
        url = reverse('company_profile') + '?name=acme'
        response = self.client.post(url, {'action': 'gleif_connect', 'lei': LEI, 'confirm_match': 'yes'})
        self.assertEqual(response.status_code, 400)
        fetch.assert_not_called()
        response = self.client.post(url, {'action': 'gleif_search'})
        self.assertContains(response, 'ACME INC')
        fetch.return_value = gleif.normalize(RECORD)
        response = self.client.post(url, {'action': 'gleif_connect', 'lei': LEI, 'confirm_match': 'yes'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Company.objects.get(workspace=self.ws, company_name__iexact='acme').lei, LEI)

    @patch('crm.services.gleif.search')
    def test_members_cannot_manage_matches(self, search):
        from crm.models import WorkspaceMembership
        WorkspaceMembership.objects.filter(workspace=self.ws, user=self.user).update(role='member')
        self.assertEqual(self.client.post(reverse('company_profile') + '?name=acme', {'action': 'gleif_search'}).status_code, 400)
        search.assert_not_called()

    @patch('crm.services.gleif.requests.get')
    def test_rate_limit_is_reported_without_saving(self, get):
        get.return_value.status_code = 429
        with self.assertRaisesMessage(gleif.GleifError, 'limiting requests'):
            gleif.search('Acme')

    def test_registration_card_is_collapsed_on_initial_profile(self):
        response = self.client.get(reverse('company_profile') + '?name=acme')
        self.assertContains(response, 'Registration Info')
        import re
        tag = re.search(r'<details[^>]*id="gleif"[^>]*>', response.content.decode())
        self.assertIsNotNone(tag)
        self.assertNotIn(' open', tag.group())
