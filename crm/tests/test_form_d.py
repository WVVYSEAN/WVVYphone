from unittest.mock import patch
from django.test import TestCase
from django.urls import reverse
from crm.models import Company, CompanyActivity, CompanyFormDFiling
from crm.services.form_d import parse_form_d, import_activity, raw_url
from crm.services.sec_edgar import EdgarError
from crm.tests.test_company_directory import CompanyDirectoryTests

XML = '''<edgarSubmission><submissionType>D/A</submissionType><primaryIssuer><cik>1882849</cik><entityName>Example Fund LP</entityName><issuerAddress><city>San Francisco</city></issuerAddress></primaryIssuer><offeringData><typeOfFiling><newOrAmendment><previousAccessionNumber>0001882849-25-000002</previousAccessionNumber></newOrAmendment><dateOfFirstSale><value>2021-11-01</value></dateOfFirstSale></typeOfFiling><offeringSalesAmounts><totalOfferingAmount>Indefinite</totalOfferingAmount><totalAmountSold>267589040</totalAmountSold><totalRemaining>Indefinite</totalRemaining></offeringSalesAmounts><minimumInvestmentAccepted>1000000</minimumInvestmentAccepted><investors><totalNumberAlreadyInvested>57</totalNumberAlreadyInvested></investors></offeringData></edgarSubmission>'''


class FormDTests(TestCase):
    def setUp(self):
        CompanyDirectoryTests.setUp(self)
        self.company = Company.objects.create(workspace=self.ws, company_name='Acme', sec_cik='0001882849', hq_location='Texas', valuation=100000000)
        self.activity = CompanyActivity.objects.create(company=self.company, source='sec_edgar', title='D notice',
            external_id='0001882849-26-000001', document_form='D/A', filing_date='2026-09-16',
            document_url='https://www.sec.gov/Archives/edgar/data/1882849/000188284926000001/xslFormDX01/primary_doc.xml')

    def test_amendment_indefinite_amounts_and_investors(self):
        data = parse_form_d(XML, '0001882849')
        self.assertEqual(data['amount_sold'], 267589040)
        self.assertTrue(data['offering_indefinite'])
        self.assertIsNone(data['offering_amount'])
        self.assertEqual(data['investors'], 57)
        self.assertEqual(data['form'], 'D/A')
        self.assertEqual(data['previous_accession'], '0001882849-25-000002')

    def test_invalid_sources_and_xml_fail_closed(self):
        for xml in [XML.replace('1882849', '1234567'), XML.replace('267589040', '-1'), '<!DOCTYPE x>'+XML, '<html>not XML</html>']:
            with self.assertRaises(EdgarError): parse_form_d(xml, '1882849')
        self.activity.document_url = self.activity.document_url.replace('1882849/', '1234567/', 1)
        with self.assertRaises(EdgarError): raw_url(self.activity)

    def test_zero_is_distinct_from_unknown(self):
        data = parse_form_d(XML.replace('267589040', '0').replace('57', '0'), '1882849')
        self.assertEqual(data['amount_sold'], 0)
        self.assertEqual(data['investors'], 0)
        self.assertIsNone(data['remaining_amount'])

    @patch('crm.services.form_d.fetch_filing_document', return_value=XML)
    def test_idempotent_import_preserves_company_facts_and_marks_review(self, fetch):
        filing = import_activity(self.activity)
        import_activity(self.activity)
        self.assertEqual(CompanyFormDFiling.objects.count(), 1)
        self.company.refresh_from_db()
        self.assertEqual(self.company.valuation, 100000000)
        self.assertEqual(self.company.hq_location, 'Texas')
        self.assertFalse(filing.identity_confirmed)
        response = self.client.get(reverse('company_profile') + '?name=acme')
        self.assertContains(response, 'Issuer association under review')
        self.assertContains(response, '267,589,040.00')
        self.company.gleif_data = {'sec_identity_review': {'confirmed': True, 'cik': self.company.sec_cik}}
        self.company.save()
        filing.refresh_from_db()
        self.assertTrue(filing.identity_confirmed)
        self.company.sec_cik='0001111111'; self.company.save()
        filing.refresh_from_db()
        self.assertFalse(filing.identity_confirmed)
