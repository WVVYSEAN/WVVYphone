"""Conservative, source-backed enrichment of reviewed SEC company locations."""
import re
from django.db import transaction
from django.utils import timezone
from crm.models import Company, CompanyActivity
from .sec_edgar import normalize_cik

STATES = dict(pair.split(':') for pair in (
    'AL:Alabama|AK:Alaska|AZ:Arizona|AR:Arkansas|CA:California|CO:Colorado|CT:Connecticut|DE:Delaware|'
    'DC:District of Columbia|FL:Florida|GA:Georgia|HI:Hawaii|ID:Idaho|IL:Illinois|IN:Indiana|IA:Iowa|'
    'KS:Kansas|KY:Kentucky|LA:Louisiana|ME:Maine|MD:Maryland|MA:Massachusetts|MI:Michigan|MN:Minnesota|'
    'MS:Mississippi|MO:Missouri|MT:Montana|NE:Nebraska|NV:Nevada|NH:New Hampshire|NJ:New Jersey|'
    'NM:New Mexico|NY:New York|NC:North Carolina|ND:North Dakota|OH:Ohio|OK:Oklahoma|OR:Oregon|'
    'PA:Pennsylvania|RI:Rhode Island|SC:South Carolina|SD:South Dakota|TN:Tennessee|TX:Texas|UT:Utah|'
    'VT:Vermont|VA:Virginia|WA:Washington|WV:West Virginia|WI:Wisconsin|WY:Wyoming|PR:Puerto Rico|'
    'GU:Guam|VI:US Virgin Islands').split('|'))


def business_location(data):
    address = (data.get('addresses') or {}).get('business') or {}
    city = str(address.get('city') or '').strip()
    state = str(address.get('stateOrCountry') or '').upper().strip()
    streets = ' '.join(str(address.get(k) or '') for k in ('street1', 'street2')).strip()
    if not streets or not city or city.upper() in ('N/A', 'NONE', 'UNKNOWN') or state not in STATES:
        return None
    if re.search(r'\b(?:c\s*/\s*o|care of|registered agent|p\.?\s*o\.?\s+box)\b', streets, re.I):
        return None
    location = f'{city.title()}, {STATES[state]}, United States (SEC business address)'
    if len(location) > 200:
        return None
    return location


def save_business_location(company, data):
    """Never replace existing user data or act on a changed/unreviewed CIK."""
    location = business_location(data)
    if not location or normalize_cik(data.get('cik', '')) != company.sec_cik:
        return False
    with transaction.atomic():
        current = Company.objects.select_for_update().get(pk=company.pk, workspace_id=company.workspace_id)
        if current.hq_location.strip() or not current.sec_verified_at or current.sec_cik != company.sec_cik or current.sec_verified_cik != company.sec_cik:
            return False
        current.hq_location = location
        current.save(update_fields=['hq_location'])
        address = data['addresses']['business']
        quoted = ', '.join(str(address.get(k) or '').strip() for k in
                           ('street1', 'street2', 'city', 'stateOrCountry', 'zipCode') if address.get(k))
        CompanyActivity.objects.update_or_create(company=current, source='sec_edgar',
            external_id=f'location:{current.sec_cik}', defaults={
                'title': 'Company location enriched', 'occurred_at': timezone.now(),
                'summary': f"SEC business address for {data['name']}: {quoted}. "
                           'This is the reviewed filing entity’s reported business address; it is not an independently verified headquarters. Employee locations were not changed.',
                'source_url': f'https://data.sec.gov/submissions/CIK{current.sec_cik}.json'})
    return True
