"""GDELT article metadata only. A text mention is not a verified entity match."""
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlsplit, urlunsplit
import requests
from django.db import transaction
from django.utils import timezone
from crm.models import CompanyNewsFeed

ENDPOINT = 'https://api.gdeltproject.org/api/v2/doc/doc'


class NewsError(Exception):
    pass


def query_for(name):
    # Strip query operators: CRM company names are text, not GDELT syntax.
    name = re.sub(r'[^\w\s&.,\-\u2019\']', ' ', name, flags=re.UNICODE)
    name = ' '.join(name.split())[:200]
    if len(name) < 3:
        raise NewsError('A more specific company name is needed to search news.')
    return '"' + name + '"'


def safe_url(value):
    if not isinstance(value, str) or len(value) > 2000:
        return ''
    try:
        parts = urlsplit(value)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            return ''
        return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ''))
    except ValueError:
        return ''


def fetch_news(query):
    try:
        response = requests.get(ENDPOINT, params={'query': query, 'mode': 'ArtList',
            'format': 'json', 'maxrecords': 20, 'timespan': '30d', 'sort': 'DateDesc'},
            headers={'Accept': 'application/json'}, timeout=(3, 12), allow_redirects=False)
        if response.status_code == 429:
            raise NewsError('GDELT is busy. Please try again later.')
        if response.status_code != 200:
            raise NewsError('News is temporarily unavailable. Please try again later.')
        data = response.json()
        articles = data.get('articles')
        if not isinstance(articles, list):
            raise ValueError()
        results, seen = [], set()
        for item in articles[:20]:
            url = safe_url(item.get('url'))
            title = item.get('title')
            if not url or url in seen or not isinstance(title, str) or not title.strip():
                continue
            seen.add(url)
            try:
                discovered = datetime.strptime(item.get('seendate', ''), '%Y%m%dT%H%M%SZ').replace(tzinfo=dt_timezone.utc).isoformat()
            except (ValueError, TypeError):
                discovered = ''
            results.append({'url': url, 'title': title.strip()[:600],
                'source': urlsplit(url).hostname, 'seen_at': discovered,
                'language': str(item.get('language') or '')[:50]})
        return results
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        raise NewsError('News is temporarily unavailable. Please try again later.') from None


def refresh(company):
    now = timezone.now()
    with transaction.atomic():
        feed, _ = CompanyNewsFeed.objects.get_or_create(company=company)
        feed = CompanyNewsFeed.objects.select_for_update().get(pk=feed.pk)
        query = query_for(company.company_name)
        if feed.query == query and feed.checked_at and feed.checked_at > now - timedelta(hours=6):
            return feed
        if feed.attempted_at and feed.attempted_at > now - timedelta(minutes=5):
            return feed
        feed.attempted_at = now
        feed.query = query
        feed.save(update_fields=['attempted_at', 'query'])
    try:
        articles = fetch_news(query)
    except NewsError as error:
        feed.error = str(error)
        feed.save(update_fields=['error'])
        return feed
    feed.articles = articles
    feed.checked_at = timezone.now()
    feed.error = ''
    feed.save(update_fields=['articles', 'checked_at', 'error'])
    return feed
