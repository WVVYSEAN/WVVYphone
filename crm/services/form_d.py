"""Read source-reported Form D amounts without inferring company financials."""
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree
from django.db import transaction
from crm.models import CompanyActivity, CompanyFormDFiling
from .sec_edgar import EdgarError, normalize_cik, fetch_filing_document


def raw_url(activity):
    url = re.sub(r'/xslFormD[^/]*/', '/', activity.document_url)
    match = re.fullmatch(r'https://www\.sec\.gov/Archives/edgar/data/([0-9]+)/([0-9]{18})/primary_doc\.xml', url)
    if not match or normalize_cik(match[1]) != normalize_cik(activity.company.sec_cik) or match[2] != activity.external_id.replace('-', ''):
        raise EdgarError('Form D source does not match this filing accession and issuer CIK.')
    return url


def parse_form_d(xml, expected_cik):
    if len(xml) > 2_000_000 or re.search(r'<!DOCTYPE|<!ENTITY', xml, re.I):
        raise EdgarError('Unsupported Form D XML.')
    try:
        root = ElementTree.fromstring(xml)
        for node in root.iter():
            node.tag = node.tag.rsplit('}', 1)[-1]
        def text(path):
            return (root.findtext(path) or '').strip()
        cik = normalize_cik(text('primaryIssuer/cik'))
        form = text('submissionType')
        name = text('primaryIssuer/entityName')
        if root.tag != 'edgarSubmission' or form not in ('D', 'D/A') or cik != normalize_cik(expected_cik) or not name:
            raise EdgarError('Form D issuer or filing type does not match the expected source.')
        def amount(path):
            value = text(path)
            if not value or value.casefold() == 'indefinite':
                return None
            if not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,2})?', value):
                raise ValueError('Invalid offering amount')
            result = Decimal(value)
            if result >= Decimal('1e20'):
                raise ValueError('Offering amount exceeds storage range')
            return result
        offering = 'offeringData/offeringSalesAmounts/'
        first_sale = text('offeringData/typeOfFiling/dateOfFirstSale/value')
        investors = text('offeringData/investors/totalNumberAlreadyInvested')
        if investors and (not investors.isdigit() or int(investors) > 2147483647):
            raise ValueError('Invalid investor count')
        address = {k: text('primaryIssuer/issuerAddress/' + k) for k in ('street1', 'street2', 'city', 'stateOrCountry', 'stateOrCountryDescription', 'zipCode')}
        details = {'currency': 'USD', 'issuer_address': address,
            'issuer_phone': text('primaryIssuer/issuerPhoneNumber'),
            'jurisdiction': text('primaryIssuer/jurisdictionOfInc'),
            'entity_type': text('primaryIssuer/entityType'),
            'industry': text('offeringData/industryGroup/industryGroupType'),
            'fund_type': text('offeringData/industryGroup/investmentFundInfo/investmentFundType'),
            'revenue_range': text('offeringData/issuerSize/revenueRange'),
            'net_asset_value_range': text('offeringData/issuerSize/aggregateNetAssetValueRange'),
            'exemptions': [(node.text or '').strip() for node in root.findall('offeringData/federalExemptionsExclusions/item')],
            'sales_clarification': text(offering + 'clarificationOfResponse')}
        previous = text('offeringData/typeOfFiling/newOrAmendment/previousAccessionNumber')
        if previous and not re.fullmatch(r'[0-9]{10}-[0-9]{2}-[0-9]{6}', previous):
            raise ValueError('Invalid previous accession')
        return dict(issuer_cik=cik, issuer_name=name[:250], form=form, previous_accession=previous,
            first_sale=date.fromisoformat(first_sale) if first_sale else None,
            offering_amount=amount(offering+'totalOfferingAmount'), offering_indefinite=text(offering+'totalOfferingAmount').casefold()=='indefinite',
            amount_sold=amount(offering+'totalAmountSold'), remaining_amount=amount(offering+'totalRemaining'),
            remaining_indefinite=text(offering+'totalRemaining').casefold()=='indefinite',
            minimum_investment=amount('offeringData/minimumInvestmentAccepted'),
            investors=int(investors) if investors else None, details=details)
    except (ElementTree.ParseError, ValueError, TypeError, InvalidOperation) as error:
        raise EdgarError('Could not parse the structured Form D filing.') from error


def import_activity(activity):
    if activity.source != 'sec_edgar' or activity.document_form not in ('D', 'D/A'):
        raise EdgarError('Choose a Form D SEC filing.')
    url = raw_url(activity)
    expected = activity.company.sec_cik
    data = parse_form_d(fetch_filing_document(url), expected)
    with transaction.atomic():
        # Recheck after network I/O. Records remain tied to the source issuer;
        # no issuer address, amount, industry, or person overwrites CRM fields.
        current = CompanyActivity.objects.select_for_update().select_related('company').get(pk=activity.pk)
        if current.company.sec_cik != expected or raw_url(current) != url:
            raise EdgarError('The SEC identity changed during import.')
        filing, _ = CompanyFormDFiling.objects.update_or_create(activity=current, defaults={**data, 'source_url': url})
        return filing
