"""Resolve a website's legal operator using independently published registry IDs.

No fuzzy name, brand, or employee-location match is enough to assign an LEI.
"""
import re
import time
import requests
from urllib.parse import urlsplit, urljoin
from urllib.robotparser import RobotFileParser
from django.utils import timezone
from crm.services import gleif
from crm.services.social_discovery import fetch, Links, AGENT


def compact(value):
    return re.sub(r'[^a-z0-9]', '', str(value or '').casefold())


def official_pages(website, try_www=True):
    if not website:
        return []
    if '://' not in website:
        website = 'https://' + website
    root = urlsplit(website)
    host = (root.hostname or '').removeprefix('www.')
    robots = RobotFileParser()
    try:
        _, text = fetch(urljoin(website, '/robots.txt'))
        robots.parse(text.splitlines())
    except requests.HTTPError as error:
        if error.response.status_code != 404:
            return []
        robots.parse([])
    except (requests.RequestException, ValueError, OSError):
        if try_www and root.hostname and not root.hostname.startswith('www.') and root.port is None:
            return official_pages('https://www.' + root.hostname, try_www=False)
        return []
    pages = []
    if not robots.can_fetch(AGENT, website):
        return []
    final, html = fetch(website)
    if (urlsplit(final).hostname or '').removeprefix('www.') != host:
        return []
    legal = []
    for href in Links(html).links:
        url = urljoin(final, href).split('#')[0]
        if (urlsplit(url).hostname or '').removeprefix('www.') == host and re.search(r'legal|impressum|terms|mentions', urlsplit(url).path, re.I):
            if url not in legal:
                legal.append(url)
    for url in legal[:4]:
        if not robots.can_fetch(AGENT, url):
            continue
        try:
            final, html = fetch(url)
            if (urlsplit(final).hostname or '').removeprefix('www.') != host or not robots.can_fetch(AGENT, final):
                continue
            from html import unescape
            html = re.sub(r'<(script|style)\b[^>]*>.*?</\1>', ' ', html, flags=re.I | re.S)
            text = unescape(re.sub(r'<[^>]+>', ' ', html))
            pages.append((final, re.sub(r'\s+', ' ', text)))
        except Exception:
            continue
    return pages


def choose(candidates, pages):
    matches = {}
    for candidate in candidates:
        # Short identifiers and matching names alone are not sufficient evidence.
        number = compact(candidate.get('registration_number', ''))
        name = compact(candidate['legal_name'])
        if len(number) < 8 or len(name) < 5 or candidate.get('entity_status') != 'ACTIVE':
            continue
        for url, text in pages:
            normalized = compact(text)
            if name not in normalized:
                continue
            # Permit printed spaces/hyphens between registry ID characters, but
            # require token boundaries so an ID cannot match part of a VAT ID.
            pattern = r'(?<![A-Za-z0-9])' + r'[\s.\-]*'.join(re.escape(c) for c in number) + r'(?![A-Za-z0-9])'
            found = re.search(pattern, text, re.I)
            if not found:
                continue
            # The registry number and name must appear in the same disclosure.
            around = compact(text[max(0, found.start()-1200):found.end()+1200])
            if name not in around:
                continue
            data = dict(candidate)
            data.update(match_method='official_registry_number', match_scope='Website legal entity',
                        match_source=url, match_evidence=f"Official website legal name and registry number {candidate['registration_number']} match GLEIF.",
                        match_quote=text[max(0, found.start()-300):found.end()+300])
            matches[data['lei']] = data
    return next(iter(matches.values())) if len(matches) == 1 else None


def resolve(company):
    if company.lei:
        return 'already_matched'
    try:
        pages = official_pages(company.website)
        if not pages:
            reason = 'No accessible official legal disclosure was found.'
        else:
            records = gleif.get_json(gleif.BASE, {'filter[entity.legalName]': company.company_name[:200], 'page[size]': 100})
            candidates = [gleif.normalize(r) for r in records] if isinstance(records, list) else []
            data = choose(candidates, pages)
            if data:
                # A website operator is an associated entity, not proof of the
                # CRM company's legal identity or a contact's employer.
                state = dict(company.gleif_data or {})
                state.update(resolution_status='needs_review',
                    resolution_reason='An official website entity was found. Its relationship to this CRM company still requires verification.',
                    entity_candidates=[data], checked_at=timezone.now().isoformat())
                type(company).objects.filter(pk=company.pk, lei='').update(gleif_data=state)
                return 'needs_review'
            reason = 'No unique legal name and registration number match was established from the official website.'
        state = dict(company.gleif_data or {})
        state.update(resolution_status='unresolved', resolution_reason=reason, checked_at=timezone.now().isoformat())
        type(company).objects.filter(pk=company.pk, lei='').update(gleif_data=state)
        return 'unresolved'
    except Exception:
        state = dict(company.gleif_data or {})
        state.update(resolution_status='error', resolution_reason='Identity research could not complete. A later research pass can retry it.', checked_at=timezone.now().isoformat())
        type(company).objects.filter(pk=company.pk, lei='').update(gleif_data=state)
        return 'error'
    finally:
        time.sleep(.5)
