from datetime import date
from unittest.mock import patch
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from crm.models import Company, CompanyDeal, Contact, ContactList
from crm.services.company_search import apply_search, validate_plan, CompanySearchError
from crm.tests import test_company_directory as directory_tests

PLAN = dict(text='', category='', location=[], min_employees=None, max_employees=None,
            acquired_from=None, acquired_before=None, unsupported='')

class CompanyAISearchTests(TestCase):
    def setUp(self):
        directory_tests.CompanyDirectoryTests.setUp(self)
        cache.clear()

    def test_count_category_and_location_use_workspace_data(self):
        from crm.company_views import directory
        pe = ContactList.objects.create(workspace=self.ws, name='USA PE FIRMS')
        pe.contacts.add(self.employee)
        Company.objects.create(workspace=self.ws, company_name='Acme', hq_location='Austin, TX')
        rows = directory(self.ws)
        plan = {**PLAN, 'category':'pe', 'min_employees':2, 'location':['Texas','TX']}
        self.assertEqual(len(apply_search(rows, self.ws, plan)), 1)
        self.assertEqual(apply_search(rows, self.ws, {**plan, 'min_employees':3}), [])
        Company.objects.filter(workspace=self.ws).update(hq_location='California')
        Contact.objects.filter(pk=self.employee.pk).update(location='Texas')
        self.assertEqual(apply_search(rows, self.ws, plan), [])

    def test_acquisitions_require_completed_deal_and_date_in_range(self):
        from crm.company_views import directory
        c = Company.objects.create(workspace=self.ws, company_name='Acme')
        deal = CompanyDeal.objects.create(company=c, deal_key='example', buyer='Acme', target='Target',
            status='announced', last_filing_date=date(2026,12,10), completed_on=date(2026,12,10))
        plan = {**PLAN, 'acquired_from':'2026-12-01','acquired_before':'2027-01-01'}
        self.assertEqual(apply_search(directory(self.ws), self.ws, plan), [])
        deal.status='completed'; deal.save()
        self.assertEqual(len(apply_search(directory(self.ws), self.ws, plan)), 1)
        deal.completed_on=date(2027,1,1);deal.save()
        self.assertEqual(apply_search(directory(self.ws), self.ws, plan), [])

    @patch('crm.company_views.interpret_search', return_value={**PLAN, 'min_employees':2})
    def test_prompt_redirects_and_filters_persist_without_repeated_ai_calls(self, interpret):
        response = self.client.post(reverse('companies'), {'prompt':'Find companies with 2+ employees'})
        self.assertEqual(response.status_code,302)
        response=self.client.get(response.url)
        self.assertEqual(response.context['company_count'],1)
        self.assertContains(response,'At least 2 employees in CRM')
        self.assertNotContains(response,'id="company-search"')
        self.assertEqual(interpret.call_count,1)
        other=self.client.get(reverse('companies')+'?ai=missing')
        self.assertContains(other,'This search has expired')
        self.assertEqual(other.context['company_count'],0)

    @patch('crm.company_views.interpret_search', side_effect=CompanySearchError('AI search is not configured yet.'))
    def test_provider_failure_is_visible_and_never_shows_unfiltered_results(self, interpret):
        response=self.client.post(reverse('companies'), {'prompt':'Find companies in Texas'})
        self.assertContains(response,'AI search is not configured yet.')
        self.assertEqual(response.context['company_count'],0)

    def test_plan_validation_rejects_code_extra_fields_and_invalid_dates(self):
        for plan in ({**PLAN,'sql':'DROP TABLE'}, {**PLAN,'min_employees':True},
                     {**PLAN,'acquired_from':'yesterday'}, {**PLAN,'unsupported':'Revenue data is unavailable.'}):
            with self.assertRaises(CompanySearchError):validate_plan(plan)

    def test_regional_search_matches_any_state_and_preserves_other_filters(self):
        from crm.services.company_search import location_matches
        self.assertFalse(location_matches('Charleston, West Virginia', ['Virginia', 'VA']))
        self.assertFalse(location_matches('Washington, DC', ['Washington', 'WA']))
        from crm.company_views import directory
        locations=['Maine','ME','New Hampshire','NH','Massachusetts','MA','Rhode Island','RI','Connecticut','CT','New York','NY','New Jersey','NJ','Delaware','DE','Maryland','MD','Virginia','VA','North Carolina','NC','South Carolina','SC','Georgia','GA','Florida','FL','District of Columbia','DC']
        plan=validate_plan({**PLAN,'location':locations,'location_label':'Eastern Seaboard','min_employees':2})
        Company.objects.create(workspace=self.ws,company_name='Acme',hq_location='Boston, MA')
        Company.objects.create(workspace=self.ws,company_name='Western Firm',hq_location='Austin, TX')
        rows=apply_search(directory(self.ws),self.ws,plan)
        self.assertEqual([r['name'] for r in rows],['Acme'])
        Company.objects.filter(workspace=self.ws,company_name='Acme').update(hq_location='Miami, FL')
        self.assertEqual(len(apply_search(directory(self.ws),self.ws,plan)),1)

    @patch('crm.company_views.interpret_search')
    def test_conversation_passes_context_and_clarification_keeps_results(self, interpret):
        interpret.return_value={**PLAN,'min_employees':2,'action':'search',
            'assistant_message':"I'll look for companies with at least two CRM contacts. Want to narrow the location?",'suggestions':['Only Texas']}
        first=self.client.post(reverse('companies'),{'prompt':'Larger companies'})
        self.assertEqual(first.status_code,302)
        page=self.client.get(first.url)
        self.assertContains(page,'Company assistant')
        self.assertContains(page,'Only Texas')
        cache.clear()
        interpret.return_value={**PLAN,'action':'clarify','unsupported':'Revenue is unavailable.',
            'assistant_message':'I do not have revenue data. Would you like to use employee contacts instead?', 'suggestions':['Yes']}
        follow=self.client.post(first.url,{'prompt':'What about revenue?'})
        self.assertEqual(follow.status_code,302)
        self.assertEqual(interpret.call_args.kwargs['context']['previous_plan']['min_employees'],2)
        self.assertEqual(len(interpret.call_args.kwargs['context']['conversation']),2)
        page=self.client.get(follow.url)
        self.assertEqual(page.context['company_count'],1)
        self.assertContains(page,'Would you like to use employee contacts instead?')
        self.assertEqual(len(page.context['ai_history']),4)
        cache.clear()
        interpret.return_value={**PLAN,'min_employees':2,'action':'search','assistant_message':'I will use employee contacts.','suggestions':[]}
        self.assertEqual(self.client.post(follow.url,{'prompt':'Yes'}).status_code,302)

    def test_helpful_clarification_is_not_an_error(self):
        plan=validate_plan({**PLAN,'action':'clarify','unsupported':'No revenue data',
            'assistant_message':'Would you like to use contacts instead?','suggestions':['Yes']})
        self.assertEqual(plan['action'],'clarify')

    def test_industry_matches_records_not_company_names_or_other_workspaces(self):
        from crm.company_views import directory
        Contact.objects.filter(pk=self.employee.pk).update(industry='Aviation and Aerospace Component Manufacturing')
        Company.objects.create(workspace=self.ws,company_name='Aerospace Consulting',industry='Accounting')
        Contact.objects.create(workspace=self.other,company='Aerospace Consulting',industry='Aviation and Aerospace Component Manufacturing')
        plan={**PLAN,'industries':['Aviation and Aerospace Component Manufacturing']}
        self.assertEqual([r['company_key'] for r in apply_search(directory(self.ws),self.ws,plan)],['acme'])
        Company.objects.create(workspace=self.ws,company_name='Spaceworks',industry='Defense and Space Manufacturing')
        plan['industries'].append('Defense and Space Manufacturing')
        self.assertEqual(len(apply_search(directory(self.ws),self.ws,plan)),2)

    @patch('crm.company_views.interpret_search')
    def test_new_industry_search_does_not_merge_previous_location(self, interpret):
        interpret.return_value={**PLAN,'location':['South Carolina','SC'],'action':'search','query_mode':'new','assistant_message':'South Carolina.'}
        first=self.client.post(reverse('companies'),{'prompt':'companies in South Carolina'})
        cache.clear()
        interpret.return_value={**PLAN,'industries':['Design'],'location':[],'action':'search','query_mode':'new','assistant_message':'A new industry search.'}
        second=self.client.post(first.url,{'prompt':'companies in design'})
        response=self.client.get(second.url)
        self.assertContains(response,'Industry: Design')
        self.assertNotIn('South Carolina',response.context['ai_summary'])
        self.assertIn('available_industries',interpret.call_args.kwargs['context'])


class CompanyFinancialTests(TestCase):
    setUp = CompanyAISearchTests.setUp
    def test_financial_search_keeps_metrics_currencies_and_unknowns_separate(self):
        from crm.company_views import directory
        Company.objects.create(workspace=self.ws, company_name='Acme', valuation=100000000, aum=500000000, annual_revenue=10000000)
        base = {**PLAN, 'action': 'search', 'financial_filters': [{'metric': 'valuation', 'minimum': 100000000, 'maximum': None, 'currency': 'USD'}]}
        validate_plan(base)
        self.assertEqual(len(apply_search(directory(self.ws), self.ws, base)), 1)
        base['financial_filters'][0]['metric'] = 'annual_revenue'
        self.assertEqual(apply_search(directory(self.ws), self.ws, base), [])
        base['financial_filters'][0]['metric'] = 'aum'
        base['financial_filters'][0]['currency'] = 'EUR'
        self.assertEqual(apply_search(directory(self.ws), self.ws, base), [])
        base['financial_filters'][0]['minimum'] = True
        with self.assertRaises(CompanySearchError):
            validate_plan(base)

    def test_financial_form_requires_provenance_and_accepts_zero(self):
        from crm.company_forms import CompanyProfileForm
        form = CompanyProfileForm({'valuation': '0'})
        self.assertFalse(form.is_valid())
        self.assertIn('valuation_source', form.errors)
        form = CompanyProfileForm({'valuation': '0', 'valuation_as_of': '2026-12-18', 'valuation_source': 'https://example.com/report'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['valuation_currency'], 'USD')
