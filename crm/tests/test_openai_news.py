import json
from unittest.mock import Mock, patch
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from crm.models import Company, CompanyNewsFeed
from crm.services.company_news import search_news, refresh, NewsError
from crm.tests.test_company_directory import CompanyDirectoryTests


class OpenAINewsTests(TestCase):
    def setUp(self):
        CompanyDirectoryTests.setUp(self)
        self.company = Company.objects.create(workspace=self.ws, company_name='Acme', website='https://acme.example')

    @patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'})
    @patch('crm.services.company_news.OpenAI')
    def test_requires_web_search_and_rejects_unretrieved_urls(self, client):
        url = 'https://acme.example/news/launch'
        article = {'url': url, 'title': 'Launch', 'published_date': timezone.now().date().isoformat(), 'kind': 'press_release'}
        item = Mock();item.model_dump.return_value = {'type':'web_search_call', 'status':'completed',
            'action':{'sources':[{'url':url}]}}
        response = Mock(status='completed', output=[item], output_text=json.dumps({'articles':[article,dict(article,url='https://invented.example/story')]}))
        client.return_value.responses.create.return_value = response
        data = search_news({'name':'Acme','website':'https://acme.example'})
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['url'],url)
        args = client.return_value.responses.create.call_args.kwargs
        self.assertFalse(args['store'])
        self.assertEqual(args['tools'],[{'type':'web_search'}])
        self.assertEqual(args['tool_choice'],'required')
        response.output=[]
        with self.assertRaises(NewsError): search_news({'name':'Acme'})

    @patch('crm.services.company_news.search_news', return_value=[])
    def test_old_gdelt_cache_is_replaced_and_company_context_is_sent(self, search):
        CompanyNewsFeed.objects.create(company=self.company,query='"Acme"',articles=[{'title':'Old GDELT result'}],checked_at=timezone.now(),attempted_at=timezone.now())
        result=refresh(self.company)
        self.assertEqual(result.articles,[])
        self.assertTrue(result.query.startswith('openai-web-v1:'))
        self.assertEqual(search.call_args.args[0]['website'],'https://acme.example')
        refresh(self.company)
        self.assertEqual(search.call_count,1)

    @patch('crm.services.company_news.search_news')
    def test_no_search_on_profile_or_get_and_csrf_required(self, search):
        profile=self.client.get(reverse('company_profile'),{'name':'Acme'})
        self.assertContains(profile,'Search news')
        self.assertEqual(self.client.get(reverse('company_news',args=[self.company.pk])).status_code,405)
        from django.test import Client
        secure_client=Client(enforce_csrf_checks=True)
        secure_client.force_login(self.user)
        session=secure_client.session;session['active_workspace_id']=self.ws.pk;session.save()
        self.assertEqual(secure_client.post(reverse('company_news',args=[self.company.pk])).status_code,403)
        search.assert_not_called()
