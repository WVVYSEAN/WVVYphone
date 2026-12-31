from unittest.mock import patch
from decimal import Decimal
from django.test import TestCase
from crm.models import Company
from crm.tests.test_company_directory import CompanyDirectoryTests
from crm.services.company_enrichment import amount,verify,enrich,record_attempt


class EnrichmentTests(TestCase):
    def setUp(self):
        CompanyDirectoryTests.setUp(self)
        self.company=Company.objects.create(workspace=self.ws,company_name='Acme',website='https://acme.example',notes='Keep notes')

    def test_exact_amounts(self):
        self.assertEqual(amount('$1.25 billion'),Decimal('1250000000'))
        for text in ('lots','-1 million','100 billion dollars maybe'):
            self.assertIsNone(amount(text))

    @patch('crm.services.company_enrichment.fetch')
    def test_official_quote_and_headquarters_required(self,fetch):
        url='https://acme.example/about';fetch.return_value=(url,'<p>Acme is a private equity firm. London office.</p>')
        facts=[{'field':'industry','value':'private equity','source_url':url,'quote':'Acme is a private equity firm.','scope_confirmed':True},
               {'field':'hq_location','value':'London','source_url':url,'quote':'Acme is a private equity firm. London office.','scope_confirmed':True}]
        accepted,rejected=verify(self.company,{'identity_confirmed':True,'facts':facts},{url})
        self.assertEqual(len(accepted),1);self.assertEqual(len(rejected),1)
        accepted,rejected=verify(self.company,{'identity_confirmed':True,'facts':facts},set())
        self.assertEqual(accepted,[])

    @patch('crm.services.company_enrichment.fetch')
    def test_source_must_really_contain_quote(self,fetch):
        url='https://acme.example/about';fetch.return_value=(url,'<p>Different page</p>')
        fact={'field':'industry','value':'private equity','source_url':url,'quote':'Acme is a private equity firm.','scope_confirmed':True}
        accepted,_=verify(self.company,{'identity_confirmed':True,'facts':[fact]},{url})
        self.assertEqual(accepted,[])

    @patch('crm.services.company_enrichment.research')
    @patch('crm.services.company_enrichment.verify')
    def test_blank_only_preserves_notes_and_existing_identity(self,verify_mock,research):
        self.company.phone='123';self.company.save()
        research.return_value=({'facts':[]},set())
        verify_mock.return_value=([{'field':'phone','value':'999','source_url':'https://acme.example/contact'},
            {'field':'industry','value':'Private equity','source_url':'https://acme.example/about','quote':'Private equity firm'}],[])
        enrich(self.company);self.company.refresh_from_db()
        self.assertEqual(self.company.phone,'123');self.assertEqual(self.company.notes,'Keep notes')
        self.assertEqual(self.company.industry,'Private equity')
        self.assertTrue(self.company.gleif_data['advanced_enrichment']['facts'])

    @patch('crm.services.company_enrichment.fetch')
    def test_linkedin_requires_actual_official_link_not_visible_url(self,fetch):
        url='https://acme.example/contact'
        linkedin='https://www.linkedin.com/company/acme'
        fetch.return_value=(url,f'<a href="{linkedin}">LinkedIn</a>')
        fact={'field':'linkedin','value':linkedin,'source_url':url,'quote':linkedin,'scope_confirmed':True}
        accepted,rejected=verify(self.company,{'identity_confirmed':True,'facts':[fact]},{url})
        self.assertEqual(rejected,[])
        self.assertEqual(accepted[0]['evidence_kind'],'official_website_link')
        fetch.return_value=(url,f'<p>{linkedin}</p>')
        accepted,rejected=verify(self.company,{'identity_confirmed':True,'facts':[fact]},{url})
        self.assertEqual(accepted,[])

    def test_retry_and_error_preserve_prior_evidence(self):
        old={'status':'complete','facts':[{'field':'phone','value':'123'}],
             'review_candidates':[{'field':'size','reason':'Needs evidence'}],'applied_fields':['phone']}
        second=record_attempt(old,pass_name='followup',status='complete',
            accepted=[{'field':'industry','value':'Private equity'}],changed=['industry'])
        failed=record_attempt(second,pass_name='later',status='error',error_type='TimeoutError')
        self.assertEqual(failed['facts'],second['facts'])
        self.assertEqual(failed['applied_fields'],['industry','phone'])
        self.assertEqual(len(failed['attempts']),3)
        self.assertEqual(old['applied_fields'],['phone'])
        self.assertEqual(failed['review_candidates'],old['review_candidates'])

    @patch('crm.management.commands.enrich_company_details.time.sleep')
    @patch('crm.services.company_enrichment.research')
    @patch('crm.services.company_enrichment.verify')
    def test_named_pass_resumes_without_repeating_research(self,verify_mock,research,sleep):
        from django.core.management import call_command
        self.company.gleif_data={'advanced_enrichment':{'status':'complete','facts':[], 'applied_fields':[]},
                                 'identity_audit':{'keep':True}}
        self.company.save()
        research.return_value=({'facts':[]},set())
        verify_mock.return_value=([{'field':'industry','value':'Private equity','source_url':'https://acme.example/about'}],[])
        call_command('enrich_company_details',workspace=self.ws.pk,limit=1,pass_name='followup')
        call_command('enrich_company_details',workspace=self.ws.pk,limit=1,pass_name='followup')
        self.assertEqual(research.call_count,1)
        self.company.refresh_from_db()
        self.assertEqual(self.company.industry,'Private equity')
        self.assertEqual(self.company.gleif_data['identity_audit'],{'keep':True})
