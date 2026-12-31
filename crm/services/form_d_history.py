"""Checkpointed EDGAR discovery. Search hits are candidates, never entity proof."""
import json
import re
import time
from datetime import date, timedelta, datetime
from decimal import Decimal
import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from crm.models import CompanyFormDCoverage, CompanyFormDCandidate, SECFormDDocument
from .locks import exclusive
from .sec_edgar import EdgarError, normalize_cik, fetch_filing_document
from .form_d import parse_form_d


def plans(company, end):
    name = re.sub(r'[^\w &.,()/-]', '', company.company_name).strip()[:200]
    terms = [name] if name else []
    stem = re.sub(r'^the\s+', '', name, flags=re.I)
    stem = re.sub(r'\s+(?:(?:global|asset|capital|equity|investment)\s+)*(?:management|partners|group|companies|capital)(?:\s*,?\s*(?:inc|llc|lp)\.?)?$', '', stem, flags=re.I).strip()
    if len(stem) >= 4 and stem.casefold() != name.casefold():
        terms.append(stem)
    result = [{'term': term, 'start': '2001-01-01', 'end': str(end), 'offset': 0} for term in terms]
    if company.sec_cik:
        result.append({'cik': normalize_cik(company.sec_cik), 'start': '2001-01-01', 'end': str(end), 'offset': 0})
    return result


def search_page(window):
    agent = settings.SEC_USER_AGENT.strip()
    if '@' not in agent:
        raise EdgarError('Configure the SEC contact identity before searching.')
    # Root form D includes D/A. D,D/A incorrectly narrows the SEC search.
    params = {'forms': 'D', 'dateRange': 'custom', 'startdt': window['start'],
              'enddt': window['end'], 'from': window['offset'], 'size': 100}
    if window.get('cik'):
        params['ciks'] = window['cik']
    else:
        params['q'] = '"' + window['term'] + '"'
    with exclusive('crm.sec_edgar.request') as acquired:
        if not acquired:
            raise EdgarError('Another SEC request is running. Retry this checkpoint.')
        try:
            response = requests.get('https://efts.sec.gov/LATEST/search-index', params=params,
                headers={'User-Agent': agent}, timeout=(5, 30), allow_redirects=False)
            if response.status_code != 200:
                raise EdgarError(f'SEC historical search returned HTTP {response.status_code}.')
            data = response.json()['hits']
            total = data['total']['value']
            hits = data['hits']
            if type(total) is not int or not isinstance(hits, list):
                raise ValueError()
            return total, hits
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            raise EdgarError('Could not read the SEC historical search response.') from error
        finally:
            time.sleep(1)


def hit_record(hit):
    try:
        source = hit['_source']
        accession = source['adsh']
        filename = hit['_id'].split(':', 1)[1]
        cik = normalize_cik(source['ciks'][0])
        if source['form'] not in ('D', 'D/A') or not re.fullmatch(r'[0-9]{10}-[0-9]{2}-[0-9]{6}', accession):
            raise ValueError()
        # Older filings can be text or PDF. Preserve discovery, report unsupported
        # formats explicitly instead of treating them as absent.
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', filename) or '..' in filename:
            raise ValueError()
        return {'accession': accession, 'issuer_cik': cik, 'filing_date': date.fromisoformat(source['file_date']),
                'source_url': f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace("-", "")}/{filename}'}
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise EdgarError('SEC returned an invalid Form D search hit; coverage is incomplete.') from error


def advance(coverage):
    windows = list(coverage.checkpoints)
    if not windows:
        coverage.status = 'complete'
        coverage.save(update_fields=['status'])
        return
    window = windows[0]
    try:
        total, hits = search_page(window)
    except EdgarError as error:
        # Broad historical queries sometimes exhaust SEC search resources.
        # Split the time window rather than permanently losing that company.
        if not any(code in str(error) for code in ('HTTP 500', 'HTTP 502', 'HTTP 503', 'HTTP 504')):
            raise
        total, hits = 10000, []
    if total >= 10000:
        start, end = date.fromisoformat(window['start']), date.fromisoformat(window['end'])
        if start == end:
            raise EdgarError('SEC result limit reached within one day; coverage requires further review.')
        middle = start + (end-start)//2
        windows[:1] = [{**window, 'end': str(middle), 'offset': 0},
                       {**window, 'start': str(middle+timedelta(days=1)), 'offset': 0}]
    else:
        if not hits and window['offset'] < total:
            raise EdgarError('SEC search returned an incomplete page; checkpoint retained.')
        records = [hit_record(hit) for hit in hits]
        with transaction.atomic():
            for record in records:
                document, _ = SECFormDDocument.objects.get_or_create(accession=record['accession'], defaults={k:v for k,v in record.items() if k!='accession'})
                if document.issuer_cik != record['issuer_cik']:
                    raise EdgarError('Conflicting issuer CIK for an existing accession.')
                CompanyFormDCandidate.objects.get_or_create(company=coverage.company, document=document,
                    defaults={'query': window.get('term') or 'CIK ' + window['cik']})
            offset = window['offset'] + len(hits)
            if offset >= total:
                windows.pop(0)
            else:
                windows[0] = {**window, 'offset': offset}
    coverage.checkpoints = windows
    coverage.discovered = coverage.company.form_d_candidates.count()
    coverage.status = 'running' if windows else 'complete'
    coverage.error = ''
    coverage.checked_at = timezone.now()
    coverage.save()


def import_document(document):
    if document.status == 'imported':
        return
    if not document.source_url.endswith('/primary_doc.xml'):
        document.status = 'unsupported'
        document.error = 'Historical filing is not structured Form D XML; manual extraction is required.'
    else:
        for attempt in range(3):
            try:
                xml = fetch_filing_document(document.source_url)
                break
            except EdgarError as error:
                transient = any(token in str(error) for token in ('HTTP 500', 'HTTP 502', 'HTTP 503', 'HTTP 504', 'Another SEC request', 'Could not download'))
                if not transient or attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
        data = parse_form_d(xml, document.issuer_cik)
        # JSON keeps exact decimal strings; never float-round dollar amounts.
        document.data = json.loads(json.dumps(data, default=lambda v: str(v) if isinstance(v, (Decimal, date, datetime)) else v))
        document.status = 'imported'
        document.error = ''
    document.checked_at = timezone.now()
    document.save()
