"""Read SEC submission metadata for explicitly reviewed company matches."""
import re
import time
from datetime import date, datetime, time as day_time, timedelta, timezone as dt_timezone

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from crm.models import Company, CompanyActivity
from .locks import exclusive


class EdgarError(Exception):
    pass


FORMS = {
    'DEFM14A': 'Merger proxy', 'PREM14A': 'Preliminary merger proxy',
    'SC TO-T': 'Tender offer', 'SC TO-T/A': 'Tender offer amendment',
    'SC 14D9': 'Tender offer response', 'SC 14D9/A': 'Tender offer response amendment',
    'D': 'Exempt offering notice', 'D/A': 'Exempt offering amendment',
    '13F-HR': 'Quarterly holdings report', '13F-HR/A': 'Holdings report amendment',
    '13F-NT': 'Holdings notice', '13F-NT/A': 'Holdings notice amendment',
    'SC 13D': 'Beneficial ownership filing', 'SC 13D/A': 'Ownership amendment',
    'SC 13G': 'Beneficial ownership filing', 'SC 13G/A': 'Ownership amendment',
    'SCHEDULE 13D': 'Beneficial ownership filing', 'SCHEDULE 13D/A': 'Ownership amendment',
    'SCHEDULE 13G': 'Beneficial ownership filing', 'SCHEDULE 13G/A': 'Ownership amendment',
    '8-K': 'Current report', '8-K/A': 'Current report amendment',
    '10-K': 'Annual report', '10-K/A': 'Annual report amendment',
    '10-Q': 'Quarterly report', '10-Q/A': 'Quarterly report amendment',
}


def normalize_cik(value):
    value = str(value).strip()
    if not re.fullmatch(r'[0-9]{1,10}', value) or int(value) == 0:
        raise EdgarError('Enter a valid SEC CIK using up to 10 digits.')
    return value.zfill(10)


def fetch_submissions(cik):
    cik = normalize_cik(cik)
    agent = settings.SEC_USER_AGENT.strip()
    if not agent or '@' not in agent:
        raise EdgarError('The SEC connection needs a configured contact email.')
    # This lock is shared by cron and web requests. Keep traffic below one request
    # per second per database, including failed responses.
    with exclusive('crm.sec_edgar.request') as acquired:
        if not acquired:
            raise EdgarError('Another SEC request is running. Please try again shortly.')
        try:
            response = requests.get(f'https://data.sec.gov/submissions/CIK{cik}.json',
                headers={'User-Agent': agent, 'Accept': 'application/json', 'Accept-Encoding': 'gzip, deflate'},
                timeout=(5, 25), allow_redirects=False)
            if response.status_code in (403, 429):
                raise EdgarError('SEC access is temporarily limited. Please try again later.')
            if response.status_code == 404:
                raise EdgarError('No SEC filing record was found for this CIK.')
            if response.status_code != 200:
                raise EdgarError(f'SEC returned HTTP {response.status_code}. Please try again later.')
            data = response.json()
            if not isinstance(data, dict) or normalize_cik(data.get('cik', '')) != cik or not data.get('name'):
                raise EdgarError('SEC returned an invalid company record.')
            recent = data.get('filings', {}).get('recent')
            if not isinstance(recent, dict) or not all(isinstance(recent.get(k), list)
                    for k in ('accessionNumber', 'filingDate', 'form')):
                raise EdgarError('SEC returned an invalid filing history.')
            return data
        except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
            raise EdgarError('Could not read SEC data. Please try again later.') from error
        finally:
            time.sleep(1)


def filing_events(data, days=365):
    cik = normalize_cik(data['cik'])
    recent = data['filings']['recent']
    today = timezone.now().date()
    cutoff = today - timedelta(days=days)
    events = []
    for index, (accession, filed, form) in enumerate(zip(recent['accessionNumber'], recent['filingDate'], recent['form'], strict=True)):
        if form not in FORMS or not re.fullmatch(r'[0-9]{10}-[0-9]{2}-[0-9]{6}', str(accession)):
            continue
        try:
            filed_date = date.fromisoformat(filed)
        except (ValueError, TypeError):
            continue
        if not cutoff <= filed_date <= today:
            continue
        documents = recent.get('primaryDocument', [])
        document = documents[index] if index < len(documents) else ''
        document_url = ''
        if isinstance(document, str) and re.fullmatch(r'[A-Za-z0-9_./-]+', document) and '..' not in document:
            document_url = f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace("-", "")}/{document}'
        events.append({
            'external_id': accession, 'title': f'{form}: {FORMS[form]}',
            'summary': f"{data['name']} filed Form {form} on {filed_date:%B %d, %Y}. "
                       'This entry records a filing notice; open the SEC source for its contents.',
            'occurred_at': datetime.combine(filed_date, day_time.min, tzinfo=dt_timezone.utc),
            'filing_date': filed_date,
            'document_form': form, 'document_url': document_url,
            'source_url': f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace("-", "")}/{accession}-index.html',
        })
    return events


def sync_company(company):
    if not company.sec_sync_enabled or not company.sec_verified_at or company.sec_verified_cik != company.sec_cik:
        raise EdgarError('Review and confirm this company match before syncing.')
    cik = company.sec_cik
    try:
        data = fetch_submissions(cik)
        events = filing_events(data)
        with transaction.atomic():
            current = Company.objects.select_for_update().get(pk=company.pk)
            if current.sec_cik != cik or current.sec_verified_cik != cik or not current.sec_sync_enabled:
                raise EdgarError('The company match changed. Confirm it before syncing.')
            created = 0
            for event in events:
                activity, added = CompanyActivity.objects.get_or_create(company=current, source='sec_edgar',
                    external_id=event['external_id'], defaults={k: v for k, v in event.items() if k != 'external_id'})
                if not added and event['document_url'] and not activity.document_url:
                    activity.document_url = event['document_url']
                    activity.document_form = event['document_form']
                    activity.save(update_fields=['document_url', 'document_form'])
                created += added
            now = timezone.now()
            Company.objects.filter(pk=current.pk).update(sec_last_synced_at=now, sec_last_checked_at=now,
                sec_last_error='', sec_legal_name=data['name'][:250])
        return created
    except (EdgarError, ValueError, KeyError, TypeError) as error:
        message = str(error) if isinstance(error, EdgarError) else 'SEC returned an invalid filing history.'
        Company.objects.filter(pk=company.pk, sec_cik=cik).update(sec_last_checked_at=timezone.now(), sec_last_error=message[:500])
        raise EdgarError(message) from error


def fetch_filing_document(url):
    if not re.fullmatch(r'https://www\.sec\.gov/Archives/edgar/data/[0-9]+/[0-9]{18}/[A-Za-z0-9_./-]+', url) or '..' in url:
        raise EdgarError('Invalid SEC document URL.')
    agent = settings.SEC_USER_AGENT.strip()
    if not agent or '@' not in agent:
        raise EdgarError('The SEC connection needs a configured contact email.')
    with exclusive('crm.sec_edgar.request') as acquired:
        if not acquired:
            raise EdgarError('Another SEC request is running. Please try again shortly.')
        try:
            with requests.get(url, headers={'User-Agent': agent}, timeout=(5, 30),
                              allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise EdgarError(f'SEC document returned HTTP {response.status_code}.')
                content = bytearray()
                for chunk in response.iter_content(65536):
                    content.extend(chunk)
                    if len(content) > 16 * 1024 * 1024:
                        raise EdgarError('SEC document exceeds the analysis size limit.')
                return bytes(content).decode('utf-8', errors='replace')
        except requests.RequestException as error:
            raise EdgarError('Could not download the SEC filing document.') from error
        finally:
            time.sleep(1)


def search_acquisition_documents(company):
    """Bounded public SEC full-text search, including target filings/exhibits.

    Search results are candidates, never evidence of a transaction themselves.
    The website endpoint is not a versioned API: fail closed on schema changes.
    """
    name = re.sub(r'[^A-Za-z0-9 &.,-]', '', company.company_name).strip()
    if not name or not settings.SEC_USER_AGENT.strip() or '@' not in settings.SEC_USER_AGENT:
        raise EdgarError('The SEC search needs a company name and contact identity.')
    today = timezone.localdate()
    with exclusive('crm.sec_edgar.request') as acquired:
        if not acquired:
            raise EdgarError('Another SEC request is running. Please try again shortly.')
        try:
            response = requests.get('https://efts.sec.gov/LATEST/search-index', params={
                'q': f'"{name}"',
                'dateRange': 'custom', 'startdt': str(today - timedelta(days=365)),
                'enddt': str(today), 'forms': '8-K,DEFM14A,PREM14A,DEFM14C,PREM14C,SC TO-T,SC 14D9',
                'from': 0},
                headers={'User-Agent': settings.SEC_USER_AGENT}, timeout=(5, 30), allow_redirects=False)
            if response.status_code != 200:
                raise EdgarError(f'SEC search returned HTTP {response.status_code}.')
            hits = response.json()['hits']['hits']
            if not isinstance(hits, list):
                raise ValueError('Invalid hits')
            documents = []
            for hit in hits[:100]:
                source = hit['_source']
                accession = source['adsh']
                filename = hit['_id'].split(':', 1)[1]
                cik = normalize_cik(source['ciks'][0])
                filed = date.fromisoformat(source['file_date'])
                if not re.fullmatch(r'[0-9]{10}-[0-9]{2}-[0-9]{6}', accession) or not re.fullmatch(r'[A-Za-z0-9_.-]+', filename) or '..' in filename:
                    continue
                if not today - timedelta(days=365) <= filed <= today:
                    continue
                url = f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace("-", "")}/{filename}'
                documents.append({'url': url, 'filed': filed, 'accession': accession,
                    'form': source['form'], 'filer': ', '.join(source.get('display_names', []))[:250]})
            return documents
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as error:
            raise EdgarError('Could not read SEC full-text search results.') from error
        finally:
            time.sleep(1)
