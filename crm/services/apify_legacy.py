"""
Translate saved Apify searches to the actor's current input schema.

The leads-scraper actor was rebuilt on 2026-08-02 with different enum values and
seven fewer input fields. Searches saved before then still hold the old shape,
and the actor rejects an entire run over a single stale value, so every saved
search is passed through migrate_filters() on its way out.

Where the actor dropped a field outright, the saved intent is preserved if
there's a close equivalent (person location becomes company location, job
function becomes a job-title keyword) rather than silently widening the search.

Unlike apify_schema.py this file is hand-maintained — the mappings encode
judgement about old values, not anything the actor publishes.
"""
from .apify_schema import (
    COMPANY_COUNTRY_OPTIONS,
    COMPANY_SIZE_OPTIONS,
    INDUSTRY_OPTIONS,
    REVENUE_OPTIONS,
    SENIORITY_VALUES,
    match_country,
    match_industry,
)

# Fields the actor no longer accepts and that have no equivalent. Sending any of
# them fails the run with "Input is not valid".
REMOVED_FIELDS = [
    'firstName', 'lastName', 'contactEmailStatus', 'businessModel',
    'includeEmails',
]

# Older forms offered up to 13 job levels; the actor now recognises four.
# Levels below manager (Senior, Junior, Entry, Entry Level) have no equivalent
# and are left out.
LEGACY_SENIORITY = {
    'Founder':        ['c_level'],
    'Chairman':       ['c_level'],
    'President':      ['c_level'],
    'CEO':            ['c_level'],
    'CXO':            ['c_level'],
    'C-Suite':        ['c_level'],
    'Executive':      ['c_level'],
    'Vice President': ['vp_level'],
    'VP':             ['vp_level'],
    'Director':       ['director_level'],
    'Head':           ['director_level'],
    'Manager':        ['manager_level'],
}

# The old employee bands don't line up with the actor's, so a saved band maps to
# every new band it overlaps.
LEGACY_COMPANY_SIZE = {
    '0 - 1':        ['0-9'],
    '2 - 10':       ['0-9'],
    '11 - 50':      ['10-19', '20-49'],
    '51 - 200':     ['50-99', '100-249'],
    '201 - 500':    ['250-499'],
    '501 - 1000':   ['500-999'],
    '1001 - 5000':  ['1000-4999'],
    '5001 - 10000': ['5000-9999'],
    '10000+':       ['10000+'],
    # Compact spellings saved by even older versions
    '0-1':          ['0-9'],
    '2-10':         ['0-9'],
    '11-50':        ['10-19', '20-49'],
    '51-200':       ['50-99', '100-249'],
    '201-500':      ['250-499'],
    '501-1000':     ['500-999'],
    '1001-5000':    ['1000-4999'],
    '5001-10000':   ['5000-9999'],
}

LEGACY_REVENUE = {
    '< 1M':      ['< 500K', '500K-10M'],
    '1M-10M':    ['500K-10M'],
    '11M-100M':  ['10M-50M', '50M-100M'],
    '101M-500M': ['100M-500M'],
    '501M-1B':   ['500M-1B'],
    '1B+':       ['1B+'],
}

# The actor wants two-letter codes for companyState.
STATE_CODES = {
    'alabama': 'AL', 'alaska': 'AK', 'arizona': 'AZ', 'arkansas': 'AR',
    'california': 'CA', 'colorado': 'CO', 'connecticut': 'CT', 'delaware': 'DE',
    'district of columbia': 'DC', 'florida': 'FL', 'georgia': 'GA',
    'hawaii': 'HI', 'idaho': 'ID', 'illinois': 'IL', 'indiana': 'IN',
    'iowa': 'IA', 'kansas': 'KS', 'kentucky': 'KY', 'louisiana': 'LA',
    'maine': 'ME', 'maryland': 'MD', 'massachusetts': 'MA', 'michigan': 'MI',
    'minnesota': 'MN', 'mississippi': 'MS', 'missouri': 'MO', 'montana': 'MT',
    'nebraska': 'NE', 'nevada': 'NV', 'new hampshire': 'NH', 'new jersey': 'NJ',
    'new mexico': 'NM', 'new york': 'NY', 'north carolina': 'NC',
    'north dakota': 'ND', 'ohio': 'OH', 'oklahoma': 'OK', 'oregon': 'OR',
    'pennsylvania': 'PA', 'puerto rico': 'PR', 'rhode island': 'RI',
    'south carolina': 'SC', 'south dakota': 'SD', 'tennessee': 'TN',
    'texas': 'TX', 'utah': 'UT', 'vermont': 'VT', 'virginia': 'VA',
    'washington': 'WA', 'west virginia': 'WV', 'wisconsin': 'WI',
    'wyoming': 'WY',
    'alberta': 'AB', 'british columbia': 'BC', 'manitoba': 'MB',
    'new brunswick': 'NB', 'newfoundland and labrador': 'NL',
    'nova scotia': 'NS', 'ontario': 'ON', 'prince edward island': 'PE',
    'quebec': 'QC', 'saskatchewan': 'SK',
}


def normalize_state(value):
    """'Texas' -> 'TX'. Values already in code form are passed through."""
    text = str(value or '').strip()
    return STATE_CODES.get(text.lower(), text.upper())


def resolve_industry(value):
    """
    Best-effort match of a free-text industry to the actor's enum.

    Saved searches predate the enum and hold keywords like "marketing", which
    has no exact counterpart but does prefix "Marketing Services". Falling back
    to a prefix match keeps the filter rather than dropping it, which would
    quietly widen the search. Only used for migration — the form itself offers
    the official values.
    """
    exact = match_industry(value)
    if exact:
        return [exact]
    term = str(value or '').strip().lower()
    if len(term) < 3:
        return []
    return [opt for opt in INDUSTRY_OPTIONS if opt.lower().startswith(term)]


def _expand(values, mapping, allowed):
    """Map saved values through a legacy table, dropping unknowns."""
    out = []
    for value in values or []:
        mapped = [value] if value in allowed else mapping.get(value, [])
        for item in mapped:
            if item in allowed and item not in out:
                out.append(item)
    return out


def _extend(target, values):
    for value in values:
        if value and value not in target:
            target.append(value)


def migrate_filters(filters):
    """Return a copy of a saved search that the current actor will accept."""
    f = dict(filters or {})

    for field in REMOVED_FIELDS:
        f.pop(field, None)

    for field, mapping, allowed in (
        ('seniority',           LEGACY_SENIORITY,    SENIORITY_VALUES),
        ('companyEmployeeSize', LEGACY_COMPANY_SIZE, COMPANY_SIZE_OPTIONS),
        ('revenue',             LEGACY_REVENUE,      REVENUE_OPTIONS),
    ):
        values = _expand(f.get(field), mapping, allowed)
        if values:
            f[field] = values
        else:
            f.pop(field, None)

    # The strict `industry` enum replaced the free-text industryKeywords field.
    industries = []
    for value in list(f.get('industry') or []) + list(f.pop('industryKeywords', None) or []):
        _extend(industries, resolve_industry(value))
    if industries:
        f['industry'] = industries
    else:
        f.pop('industry', None)

    # Person-level location filters are gone; company location is the closest
    # remaining equivalent.
    countries = []
    for value in list(f.get('companyCountry') or []) + list(f.pop('personCountry', None) or []):
        _extend(countries, [match_country(value)])
    if countries:
        f['companyCountry'] = countries
    else:
        f.pop('companyCountry', None)

    states = []
    for value in list(f.get('companyState') or []) + list(f.pop('personState', None) or []):
        _extend(states, [normalize_state(value)])
    if states:
        f['companyState'] = states
    else:
        f.pop('companyState', None)

    # `functional` is gone, but the actor matches job titles as free text, so a
    # department like "Marketing" still works as a title keyword.
    titles = list(f.get('personTitle') or [])
    _extend(titles, [str(v).strip() for v in (f.pop('functional', None) or [])])
    if titles:
        f['personTitle'] = titles

    return f
