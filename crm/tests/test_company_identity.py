from unittest.mock import patch
from django.test import TestCase
from crm.services.company_identity import choose, resolve
from crm.services.gleif import normalize
from crm.tests.test_gleif import RECORD
from crm.tests.test_company_directory import CompanyDirectoryTests
from crm.models import Company


class IdentityTests(TestCase):
    setUp = CompanyDirectoryTests.setUp

    def candidate(self, **changes):
        data = normalize(RECORD)
        data.update(registration_number='403201882', **changes)
        return data

    def test_name_alone_and_unrelated_numbers_are_insufficient(self):
        data = self.candidate()
        self.assertIsNone(choose([{**data, 'registration_number': None}], [('https://example.com/legal', 'ACME INC')]))
        self.assertIsNone(choose([data], [('https://example.com/legal', 'ACME INC')]))
        self.assertIsNone(choose([data], [('https://example.com/legal', 'Other business 403201882')]))
        self.assertIsNone(choose([data], [('https://example.com/legal', 'ACME INC 14032018829')]))

    def test_registry_number_and_name_resolve_and_retain_evidence(self):
        data = self.candidate()
        result = choose([data], [('https://example.com/legal', 'ACME INC registered under number 403 201 882')])
        self.assertEqual(result['lei'], data['lei'])
        self.assertEqual(result['match_scope'], 'Website legal entity')
        self.assertIn('403 201 882', result['match_quote'])

    def test_multiple_matching_legal_entities_remain_unresolved(self):
        data = self.candidate()
        other = {**data, 'lei': 'OTHER', 'legal_name': 'OTHER CORP'}
        self.assertIsNone(choose([data, other], [('https://example.com/legal', 'ACME INC 403201882 OTHER CORP 403201882')]))

    @patch('crm.services.company_identity.time.sleep')
    @patch('crm.services.company_identity.gleif.get_json', return_value=[RECORD])
    @patch('crm.services.company_identity.official_pages', return_value=[('https://example.com/legal', 'ACME INC 403201882')])
    def test_confirmed_matches_are_never_overwritten(self, pages, get, sleep):
        c = Company.objects.create(workspace=self.ws, company_name='Acme', lei='existing')
        self.assertEqual(resolve(c), 'already_matched')
        pages.assert_not_called()

    @patch('crm.services.company_identity.time.sleep')
    @patch('crm.services.company_identity.official_pages')
    @patch('crm.services.company_identity.gleif.get_json')
    def test_website_operator_is_candidate_not_crm_identity(self, get, pages, sleep):
        record = {**RECORD, 'attributes': {**RECORD['attributes'], 'entity': {**RECORD['attributes']['entity'], 'registeredAs': '403201882'}}}
        get.return_value = [record]
        pages.return_value = [('https://example.com/legal', 'ACME INC registered 403201882')]
        c = Company.objects.create(workspace=self.ws, company_name='Acme', website='https://example.com', sec_legal_name='Other Acme', hq_location='Texas')
        self.assertEqual(resolve(c), 'needs_review')
        c.refresh_from_db()
        self.assertEqual(c.lei, '')
        self.assertEqual(c.hq_location, 'Texas')
        self.assertEqual(c.sec_legal_name, 'Other Acme')
        self.assertEqual(c.gleif_data['entity_candidates'][0]['legal_name'], 'ACME INC')
        self.assertEqual(c.activities.count(), 0)

    def test_audit_includes_contact_only_companies_and_domain_conflicts(self):
        from crm.services.identity_audit import inventory
        from crm.models import Contact
        Company.objects.create(workspace=self.ws, company_name='Acme', website='https://wrong.example', sec_cik='0001234567')
        Contact.objects.filter(pk=self.employee.pk).update(company_domain='acme.example')
        Contact.objects.create(workspace=self.ws, name='Other', company='Other brand', company_domain='other.example')
        report = inventory(self.ws.pk, save=True)
        self.assertEqual(report['companies'], 2)
        self.assertEqual(report['flags']['website_contact_domain_conflict'], 1)
        self.assertEqual(report['flags']['profile_not_created'], 1)
        company = Company.objects.get(workspace=self.ws)
        self.assertEqual(company.sec_cik, '0001234567')
        self.assertEqual(company.gleif_data['identity_audit']['status'], 'conflict')
