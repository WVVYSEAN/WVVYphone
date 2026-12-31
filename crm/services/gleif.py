"""GLEIF identity enrichment. Matches must be explicitly reviewed before saving."""
import re
import requests
from django.db import transaction
from django.utils import timezone
from crm.models import Company, CompanyActivity, Workspace

BASE = 'https://api.gleif.org/api/v1/lei-records'


class GleifError(Exception):
    pass


def get_json(url, params=None):
    try:
        response = requests.get(url, params=params, timeout=(5, 15), allow_redirects=False,
                                headers={'Accept': 'application/vnd.api+json'})
        if response.status_code == 429:
            raise GleifError('GLEIF is temporarily limiting requests. Please try again later.')
        if response.status_code != 200:
            raise GleifError('GLEIF could not return this record. Please try again later.')
        data = response.json()
        if not isinstance(data, dict) or 'data' not in data:
            raise ValueError()
        return data['data']
    except (requests.RequestException, ValueError, TypeError) as error:
        raise GleifError('Could not read GLEIF data. Please try again later.') from error


def normalize(record):
    try:
        attrs = record['attributes']
        lei = attrs['lei']
        entity = attrs['entity']
        if not re.fullmatch(r'[A-Z0-9]{18}[0-9]{2}', lei) or record['id'] != lei:
            raise ValueError()
        name = entity['legalName']['name']
        if not isinstance(name, str) or not name:
            raise ValueError()
        def address(key):
            value = entity.get(key) or {}
            return ', '.join(str(value.get(k) or '') for k in ('city', 'region', 'postalCode', 'country') if value.get(k))
        relationships = []
        for key, label in [('direct-parent', 'Direct parent'), ('ultimate-parent', 'Ultimate parent'), ('direct-children', 'Direct subsidiaries')]:
            links = record.get('relationships', {}).get(key, {}).get('links', {})
            for kind in ('related', 'reporting-exception'):
                url = links.get(kind, '')
                if isinstance(url, str) and url.startswith(BASE + '/' + lei + '/'):
                    relationships.append({'label': label + (' disclosure exception' if kind == 'reporting-exception' else ''), 'url': url})
        registration = attrs.get('registration') or {}
        legal_form = entity.get('legalForm') or {}
        return {'other_names': [n['name'] for n in entity.get('otherNames', []) if isinstance(n, dict) and n.get('name')],
                'jurisdiction': entity.get('jurisdiction', ''),
                'registry': (entity.get('registeredAt') or {}).get('id', ''),
                'registration_number': entity.get('registeredAs', ''),
                'legal_form': legal_form.get('other') or legal_form.get('id') or '',
                'initial_registration': registration.get('initialRegistrationDate', ''),
                'next_renewal': registration.get('nextRenewalDate', ''),
                'lei': lei, 'legal_name': name, 'headquarters': address('headquartersAddress'),
                'headquarters_country': (entity.get('headquartersAddress') or {}).get('country', ''),
                'legal_address': address('legalAddress'), 'entity_status': entity.get('status', ''),
                'registration_status': attrs.get('registration', {}).get('status', ''),
                'source_updated': attrs.get('registration', {}).get('lastUpdateDate', ''),
                'source_url': BASE + '/' + lei, 'relationships': relationships}
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise GleifError('GLEIF returned an invalid legal entity record.') from error


def search(name):
    records = get_json(BASE, {'filter[entity.legalName]': name[:200], 'page[size]': 10})
    if not isinstance(records, list):
        raise GleifError('GLEIF returned invalid search results.')
    return [normalize(record) for record in records[:10]]


def fetch(lei):
    if not re.fullmatch(r'[A-Z0-9]{18}[0-9]{2}', lei):
        raise GleifError('Choose a valid LEI from the reviewed results.')
    result = normalize(get_json(BASE + '/' + lei))
    if result['lei'] != lei:
        raise GleifError('GLEIF returned a different LEI. Search again.')
    return result


@transaction.atomic
def connect(company, data, user, automatic=False):
    if automatic:
        raise GleifError('Automatic primary legal identity assignment is disabled. Store scoped evidence for review instead.')
    Workspace.objects.select_for_update().get(pk=company.workspace_id)
    existing = Company.objects.filter(workspace=company.workspace, company_name__iexact=company.company_name).order_by('pk').first()
    company = existing or company
    if automatic and company.lei:
        return company
    company.lei = data['lei']
    company.gleif_data = data
    company.gleif_verified_at = timezone.now()
    # Preserve curated and SEC-sourced locations. GLEIF headquarters are distinct
    # from registered/legal addresses, which must never be used as headquarters.
    if not company.hq_location and data['headquarters']:
        company.hq_location = (data['headquarters'] + ' (GLEIF headquarters)')[:200]
    company.save()
    CompanyActivity.objects.create(company=company, created_by=user, title='GLEIF identity enriched',
        summary=f"Legal entity: {data['legal_name']}\nLEI: {data['lei']}\nSource: {data['source_url']}\nMatch evidence: {data.get('match_evidence', 'Manually reviewed')}",
        source_url=data['source_url'])
    return company
