"""Workspace-wide identity inventory. Flags are research tasks, not verdicts."""
import re
from urllib.parse import urlsplit
from collections import defaultdict, Counter
from django.db.models.functions import Lower, Trim
from django.utils import timezone
from crm.models import Company, Contact


def domain(value):
    if not value:
        return ''
    try:
        parsed = urlsplit(value if '://' in value else 'https://' + value)
        return (parsed.hostname or '').lower().removeprefix('www.').rstrip('.')
    except ValueError:
        return ''


def inventory(workspace_id, save=False):
    contacts = Contact.objects.filter(workspace_id=workspace_id).annotate(key=Lower(Trim('company')))
    names, domains, industries = {}, defaultdict(set), defaultdict(set)
    for key, name, website, industry in contacts.values_list('key', 'company', 'company_domain', 'industry'):
        if not key:
            continue
        names[key] = name.strip()
        if domain(website): domains[key].add(domain(website))
        if industry: industries[key].add(industry)
    profiles = {}
    for c in Company.objects.filter(workspace_id=workspace_id).order_by('-pk'):
        key = c.company_name.strip().lower()
        names[key] = c.company_name
        profiles[key] = c
    rows = []
    for key, name in sorted(names.items()):
        c = profiles.get(key)
        website = domain(c.website) if c else ''
        flags = []
        if c is None: flags.append('profile_not_created')
        if not website and not domains[key]: flags.append('missing_company_domain')
        if len(domains[key]) > 1: flags.append('multiple_contact_company_domains')
        if website and domains[key] and website not in domains[key]: flags.append('website_contact_domain_conflict')
        if c and c.sec_cik: flags.append('sec_identity_requires_independent_review')
        if c and c.gleif_data.get('withdrawn_candidate'): flags.append('known_identity_conflict')
        # Even agreement of website and imported contact domains is brand-level
        # evidence. It does not independently identify a legal employer.
        row = {'company_id': c.pk if c else None, 'name': name, 'domain': website,
               'contact_company_domains': sorted(domains[key]), 'industries': sorted(industries[key]),
               'flags': flags, 'status': 'conflict' if 'known_identity_conflict' in flags or 'website_contact_domain_conflict' in flags else 'pending',
               'sec_name': c.sec_legal_name if c else '', 'sec_cik': c.sec_cik if c else '',
               'checked_at': timezone.now().isoformat()}
        if c and c.gleif_data.get('entities') and row['status'] != 'conflict':
            row['status'] = 'associated_entities_verified'
        rows.append(row)
        if save and c:
            data = dict(c.gleif_data or {})
            data['identity_audit'] = row
            Company.objects.filter(pk=c.pk, workspace_id=workspace_id).update(gleif_data=data)
    return {'workspace_id': workspace_id, 'companies': len(rows), 'profiles': len(profiles),
            'flags': dict(Counter(flag for r in rows for flag in r['flags'])),
            'statuses': dict(Counter(r['status'] for r in rows)), 'rows': rows}
