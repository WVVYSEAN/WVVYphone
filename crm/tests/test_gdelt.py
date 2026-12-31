from datetime import timedelta
from unittest.mock import Mock, patch
import requests
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from crm.models import Company, CompanyNewsFeed
from crm.services.gdelt import fetch_news, refresh, query_for, NewsError
from crm.tests.test_company_directory import CompanyDirectoryTests


class NewsTests(TestCase):
    def setUp(self):
        CompanyDirectoryTests.setUp(self)
        self.company = Company.objects.create(workspace=self.ws, company_name='Acme Corporation')

    @patch('crm.services.gdelt.requests.get')
    def test_metadata_deduplicated_and_unsafe_urls_removed(self, get):
        get.return_value = Mock(status_code=200)
        article = {'title': '<script>Headline</script>', 'url': 'https://publisher.example/story#top', 'seendate': '20261218T120000Z'}
        get.return_value.json.return_value = {'articles': [article, article, {'title': 'Bad', 'url': 'javascript:alert(1)'}]}
        data = fetch_news('"Acme"')
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['source'], 'publisher.example')
        self.assertEqual(data[0]['seen_at'], '2026-12-18T12:00:00+00:00')
        self.assertEqual(data[0]['url'], 'https://publisher.example/story')

    @patch('crm.services.company_news.search_news', return_value=[])
    def test_cache_and_workspace_authorization(self, fetch):
        url = reverse('company_news', args=[self.company.pk])
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(fetch.call_count, 1)
        other = Company.objects.create(workspace=self.other, company_name='Private')
        self.assertEqual(self.client.post(reverse('company_news', args=[other.pk])).status_code, 404)
        self.assertEqual(fetch.call_count, 1)

    @patch('crm.services.gdelt.fetch_news', side_effect=NewsError('News temporarily unavailable'))
    def test_failure_preserves_stale_results_and_backs_off(self, fetch):
        CompanyNewsFeed.objects.create(company=self.company, articles=[{'title': 'Old news'}],
            checked_at=timezone.now()-timedelta(days=1))
        result = refresh(self.company)
        self.assertEqual(result.articles[0]['title'], 'Old news')
        self.assertTrue(result.error)
        refresh(self.company)
        self.assertEqual(fetch.call_count, 1)

    @patch('crm.services.gdelt.requests.get', side_effect=requests.Timeout())
    def test_timeout_is_helpful(self, get):
        with self.assertRaises(NewsError): fetch_news('"Acme"')

    def test_company_name_cannot_supply_query_operators(self):
        self.assertEqual(query_for('Acme" OR domain:evil.com'), '"Acme OR domain evil.com"')
        with self.assertRaises(NewsError): query_for('AB')
