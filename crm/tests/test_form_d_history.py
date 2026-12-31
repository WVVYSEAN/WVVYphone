from datetime import date
from unittest.mock import patch
from django.test import TestCase
from django.urls import reverse
from crm.models import Company, CompanyFormDCoverage, CompanyFormDCandidate, SECFormDDocument
from crm.services.form_d_history import plans, advance, import_document
from crm.services.sec_edgar import EdgarError
from crm.tests.test_company_directory import CompanyDirectoryTests
from crm.tests.test_form_d import XML

HIT = {'_id':'0001882849-26-000001:primary_doc.xml', '_source':{'adsh':'0001882849-26-000001','ciks':['1882849'],'form':'D/A','file_date':'2026-09-16'}}


class FormDHistoryTests(TestCase):
    def setUp(self):
        CompanyDirectoryTests.setUp(self)
        self.company = Company.objects.create(workspace=self.ws, company_name='Acme Capital Management', valuation=123)
        self.coverage = CompanyFormDCoverage.objects.create(company=self.company, query='Acme', start_date=date(2001,1,1), end_date=date(2026,12,18),
            checkpoints=[{'term':'Acme','start':'2001-01-01','end':'2026-12-18','offset':0}])

    def test_brand_and_cik_queries_cover_originals_and_amendments(self):
        self.company.sec_cik='1882849'
        queries=plans(self.company,date(2026,12,18))
        self.assertTrue(any(q.get('term')=='Acme' for q in queries))
        self.assertTrue(any(q.get('cik')=='0001882849' for q in queries))

    @patch('crm.services.form_d_history.search_page')
    def test_pagination_and_repeated_hits_are_checkpointed_without_identity_assignment(self, search):
        search.return_value=(2,[HIT])
        advance(self.coverage)
        self.assertEqual(self.coverage.checkpoints[0]['offset'],1)
        self.assertEqual(self.coverage.status,'running')
        search.return_value=(2,[HIT])
        advance(self.coverage)
        self.assertEqual(self.coverage.status,'complete')
        self.assertEqual(SECFormDDocument.objects.count(),1)
        self.assertEqual(CompanyFormDCandidate.objects.count(),1)
        self.company.refresh_from_db()
        self.assertEqual(self.company.sec_cik,'')
        self.assertEqual(self.company.valuation,123)

    @patch('crm.services.form_d_history.search_page',return_value=(10000,[]))
    def test_large_results_split_date_ranges_instead_of_silently_truncating(self, search):
        advance(self.coverage)
        self.assertEqual(len(self.coverage.checkpoints),2)
        self.assertEqual(self.coverage.checkpoints[0]['start'],'2001-01-01')
        self.assertEqual(self.coverage.checkpoints[1]['end'],'2026-12-18')
        self.assertEqual(self.coverage.status,'running')

    @patch('crm.services.form_d_history.search_page',side_effect=EdgarError('SEC historical search returned HTTP 500.'))
    def test_search_resource_failures_split_and_preserve_coverage(self, search):
        advance(self.coverage)
        self.assertEqual(len(self.coverage.checkpoints),2)
        self.assertEqual(self.coverage.status,'running')

    @patch('crm.services.form_d_history.fetch_filing_document',return_value=XML)
    def test_parsed_search_candidate_is_shown_as_unverified_and_scoped(self, fetch):
        doc=SECFormDDocument.objects.create(accession='0001882849-26-000001',issuer_cik='0001882849',filing_date=date(2026,9,16),source_url='https://www.sec.gov/Archives/edgar/data/1882849/000188284926000001/primary_doc.xml')
        candidate=CompanyFormDCandidate.objects.create(company=self.company,document=doc,query='Acme')
        import_document(doc)
        self.assertEqual(doc.status,'imported')
        self.assertEqual(doc.data['amount_sold'],'267589040')
        self.assertFalse(candidate.display['identity_confirmed'])
        response=self.client.get(reverse('company_form_d'),{'name':self.company.company_name})
        self.assertContains(response,'267,589,040.00')
        self.assertContains(response,'Issuer association under review')
        self.assertEqual(self.client.get(reverse('company_form_d'),{'name':'private-only-company'}).status_code,404)
