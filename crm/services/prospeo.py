"""
Prospeo lead search + enrichment.

  search()       — POST /search-person. 25 people per page, no emails.
                   1 credit per page that returns results (repeat searches
                   within 30 days are free).
  suggestions()  — POST /search-suggestions. Free. Location, job title,
                   industry and technology filter values must match
                   Prospeo's own strings exactly, so the UI picks them from here.
  bulk_enrich()  — POST /bulk-enrich-person, up to 50 people per call.
                   10 credits per verified mobile found, including email; no charge on no match.

Raw `requests`, no SDK — same style as services/resend.py.
"""
import logging
import time

import requests

logger = logging.getLogger(__name__)

_BASE        = 'https://api.prospeo.io'
_TIMEOUT     = 30
PER_PAGE     = 25    # fixed by Prospeo
MAX_PAGES    = 1000  # Prospeo hard cap (25,000 results)
ENRICH_BATCH = 50    # Prospeo max for bulk-enrich-person

# Enum filters — values must match https://prospeo.io/api-docs/enum/* exactly
SENIORITY_OPTIONS = [
    'Founder/Owner', 'C-Suite', 'Partner', 'Vice President', 'Head',
    'Director', 'Manager', 'Senior', 'Entry', 'Intern',
]
DEPARTMENT_OPTIONS = [
    'C-Suite', 'Sales', 'Marketing', 'Operations', 'Finance', 'Product',
    'Engineering & Technical', 'Information Technology', 'Human Resources',
    'Legal', 'Design', 'Consulting', 'Education & Coaching', 'Medical & Health',
]
HEADCOUNT_OPTIONS = [
    '1-10', '11-20', '21-50', '51-100', '101-200', '201-500',
    '501-1000', '1001-2000', '2001-5000', '5001-10000', '10000+',
]
FUNDING_OPTIONS = [
    'Pre seed', 'Seed', 'Series A', 'Series B', 'Series C', 'Series D',
    'Series E-J', 'Series unknown', 'Angel', 'Grant', 'Private equity',
    'Debt financing', 'Convertible note', 'Corporate round',
    'Equity crowdfunding', 'Product crowdfunding', 'Non equity assistance',
    'Secondary market', 'Initial coin offering', 'Post IPO equity',
    'Post IPO debt', 'Post IPO secondary', 'Undisclosed',
]

# https://prospeo.io/api-docs/enum/industries (256 values, alphabetised)
INDUSTRY_OPTIONS = [
    "Accommodation Services",
    "Accounting",
    "Administrative and Support Services",
    "Advertising Services",
    "Agriculture, Construction, Mining Machinery Manufacturing",
    "Air, Water, and Waste Program Management",
    "Airlines and Aviation",
    "Alternative Dispute Resolution",
    "Alternative Medicine",
    "Ambulance Services",
    "Amusement Parks and Arcades",
    "Animal Feed Manufacturing",
    "Animation and Post-production",
    "Apparel Manufacturing",
    "Appliances, Electrical, and Electronics Manufacturing",
    "Architecture and Planning",
    "Artists and Writers",
    "Arts and Crafts",
    "Automation Machinery Manufacturing",
    "Automotive",
    "Aviation & Aerospace",
    "Aviation and Aerospace Component Manufacturing",
    "Banking",
    "Biotechnology Research",
    "Blockchain Services",
    "Boilers, Tanks, and Shipping Container Manufacturing",
    "Breweries",
    "Building Equipment Contractors",
    "Building Finishing Contractors",
    "Building Materials",
    "Building Structure and Exterior Contractors",
    "Business Consulting and Services",
    "Business Content",
    "Business Supplies and Equipment",
    "Capital Markets",
    "Chemical Manufacturing",
    "Child Day Care Services",
    "Civic and Social Organizations",
    "Civil Engineering",
    "Claims Adjusting, Actuarial Services",
    "Climate Technology Product Manufacturing",
    "Collection Agencies",
    "Community Services",
    "Computer and Network Security",
    "Computer Games",
    "Computer Hardware",
    "Construction",
    "Construction Hardware Manufacturing",
    "Consumer Goods",
    "Consumer Services",
    "Cosmetics",
    "Credit Intermediation",
    "Dairy Product Manufacturing",
    "Dance Companies",
    "Data Infrastructure and Analytics",
    "Data Security Software Products",
    "Defense and Space Manufacturing",
    "Dentists",
    "Design Services",
    "Digital Accessibility Services",
    "Distilleries",
    "E-Learning",
    "E-Learning Providers",
    "Education Administration Programs",
    "Electric Power Generation",
    "Engineering Services",
    "Engines and Power Transmission Equipment Manufacturing",
    "Entertainment Providers",
    "Environmental Services",
    "Equipment Rental Services",
    "Events Services",
    "Executive Offices",
    "Executive Search Services",
    "Fabricated Metal Products",
    "Facilities Services",
    "Farming",
    "Fashion Accessories Manufacturing",
    "Financial Services",
    "Fire Protection",
    "Food and Beverage Manufacturing",
    "Food and Beverage Retail",
    "Food and Beverage Services",
    "Freight and Package Transportation",
    "Fundraising",
    "Furniture and Home Furnishings Manufacturing",
    "Gambling Facilities and Casinos",
    "General Manufacturing",
    "General Repair and Maintenance",
    "General Retail",
    "General Wholesale",
    "Glass, Ceramics and Concrete Manufacturing",
    "Golf Courses and Country Clubs",
    "Government Administration",
    "Ground Passenger Transportation",
    "Higher Education",
    "Home Health Care Services",
    "Horticulture",
    "Hospitality",
    "Hospitals and Health Care",
    "Household, Laundry and Drycleaning Services",
    "Housing and Community Development",
    "Housing and Socio-Economic Programs",
    "Human Resources",
    "Human Resources Services",
    "HVAC and Refrigeration Equipment Manufacturing",
    "Individual and Family Services",
    "Industrial Machinery Manufacturing",
    "Industry Associations",
    "Information Services",
    "Insurance",
    "Interior Design",
    "International Trade and Development",
    "Internet Marketplace Platforms",
    "Investment Management",
    "Investment, Funds and Trusts",
    "IT Services and IT Consulting",
    "Janitorial Services",
    "Landscaping Services",
    "Law Enforcement",
    "Law Practice",
    "Leather Product Manufacturing",
    "Legal Services",
    "Libraries",
    "Loan Brokers",
    "Luxury Goods and Jewelry",
    "Machinery Manufacturing",
    "Maritime",
    "Maritime Transportation",
    "Market Research",
    "Marketing Services",
    "Mattress and Blinds Manufacturing",
    "Measuring and Control Instrument Manufacturing",
    "Mechanical or Industrial Engineering",
    "Media Production and Publishing",
    "Medical and Diagnostic Laboratories",
    "Medical Equipment Manufacturing",
    "Medical Practices",
    "Mental Health Care",
    "Metal Treatments",
    "Metalworking Machinery Manufacturing",
    "Mobile Food Services",
    "Mobile Gaming Apps",
    "Motor Vehicle Manufacturing",
    "Movies, Videos and Sound",
    "Museums, Historical Sites, and Zoos",
    "Music",
    "Nanotechnology Research",
    "Non-profit Organizations",
    "Office Administration",
    "Oil, Gas, and Mining",
    "Online and Mail Order Retail",
    "Optometrists",
    "Packaging and Containers",
    "Paint, Coating, and Adhesive Manufacturing",
    "Paper and Forest Products",
    "Personal Care Product Manufacturing",
    "Pet Services",
    "Pharmaceutical Manufacturing",
    "Philanthropic Fundraising Services",
    "Philanthropy",
    "Photography",
    "Physical, Occupational and Speech Therapists",
    "Plastics and Rubber Product Manufacturing",
    "Plastics Manufacturing",
    "Political Organizations",
    "Primary and Secondary Education",
    "Primary Metal Manufacturing",
    "Printing Services",
    "Professional Organizations",
    "Professional Services",
    "Professional Training and Coaching",
    "Public Relations and Communications Services",
    "Public Safety",
    "Radio and Television Broadcasting",
    "Railroad Equipment Manufacturing",
    "Ranching and Fisheries",
    "Real Estate",
    "Recreational Facilities",
    "Regenerative Design",
    "Religious Institutions",
    "Renewable Energy",
    "Research Services",
    "Restaurants",
    "Retail Apparel and Fashion",
    "Retail Building Materials and Garden Equipment",
    "Retail Florists",
    "Retail Furniture and Home Furnishings",
    "Retail Groceries",
    "Retail Health and Personal Care Products",
    "Retail Motor Vehicles",
    "Retail Musical Instruments",
    "Retail Office Equipment",
    "Retail Office Supplies and Gifts",
    "Retail Pharmacies",
    "Retail Recyclable Materials & Used Merchandise",
    "Robotics Engineering",
    "Schools",
    "Securities and Commodity Exchanges",
    "Security and Investigations",
    "Semiconductor Manufacturing",
    "Semiconductors",
    "Shipbuilding",
    "Social Networking Platforms",
    "Software Development",
    "Specialty Trade Contractors",
    "Spectator Sports",
    "Sporting Goods Manufacturing",
    "Sports and Recreation Instruction",
    "Sports Teams and Clubs",
    "Staffing and Recruiting",
    "Strategic Management Services",
    "Surveying and Mapping Services",
    "Taxi and Limousine Services",
    "Technology, Information and Internet",
    "Telecommunications",
    "Telephone Call Centers",
    "Textile Manufacturing",
    "Theater Companies",
    "Think Tanks",
    "Tobacco Manufacturing",
    "Translation and Localization",
    "Transportation Equipment Manufacturing",
    "Transportation, Logistics, Supply Chain and Storage",
    "Travel Arrangements",
    "Truck and Railroad Transportation",
    "Turned Products and Fastener Manufacturing",
    "Utilities",
    "Utilities Administration",
    "Utility System Construction",
    "Vehicle Repair and Maintenance",
    "Venture Capital and Private Equity Principals",
    "Veterinary Services",
    "Vocational Rehabilitation Services",
    "Warehousing and Storage",
    "Waste Collection",
    "Waste Treatment and Disposal",
    "Water Supply and Irrigation Systems",
    "Water, Waste, Steam, and Air Conditioning Services",
    "Wellness and Fitness Services",
    "Wholesale Apparel and Sewing Supplies",
    "Wholesale Building Materials",
    "Wholesale Chemical and Allied Products",
    "Wholesale Computer Equipment",
    "Wholesale Drugs and Sundries",
    "Wholesale Food and Beverage",
    "Wholesale Furniture and Home Furnishings",
    "Wholesale Hardware, Plumbing, Heating Equipment",
    "Wholesale Import and Export",
    "Wholesale Machinery",
    "Wholesale Metals and Minerals",
    "Wholesale Motor Vehicles and Parts",
    "Wholesale Recyclable Materials",
    "Wine and Spirits",
    "Wineries",
    "Wireless Services",
    "Wood Product Manufacturing",
]

# Form key → Prospeo filter that takes {"include": [...]}. Filters are NOT
# all shaped alike (see https://prospeo.io/api-docs/filters-documentation):
# company_headcount_range is a bare list and company_funding is
# {"stage": [...]}, so those two are built separately in build_filters.
_LIST_FILTERS = {
    'job_titles':          'person_job_title',
    'person_locations':    'person_location_search',
    'company_locations':   'company_location_search',
    'industries':          'company_industry',
    'technologies':        'company_technology',
    'seniorities':         'person_seniority',
    'departments':         'person_department',
}

SUGGESTION_KINDS = {
    'location':   ('location_search',   'location_suggestions'),
    'job_title':  ('job_title_search',  'job_title_suggestions'),
    'industry':   ('industry_search',   'industry_suggestions'),
    'technology': ('technology_search', 'technology_suggestions'),
}


class ProspeoError(Exception):
    def __init__(self, message, code='', rate_info=None):
        super().__init__(message)
        self.code = code
        self.rate_info = rate_info or {}


_FRIENDLY_ERRORS = {
    'INVALID_API_KEY':      'Prospeo rejected the API key — check it in Settings → Leads',
    'INSUFFICIENT_CREDITS': 'Your Prospeo account is out of credits — top up at prospeo.io',
    'PLAN_REQUIRED':        "One of these filters isn't included in your Prospeo plan — remove it or upgrade",
    'INVALID_FILTERS':      "Prospeo didn't accept one of the filters",
    'INVALID_REQUEST':      'Prospeo rejected the request',
    'RATE_LIMITED':         'Prospeo is rate-limiting requests — wait a minute and try again',
    'Rate limit exceeded':  'Prospeo is rate-limiting requests — wait a minute and try again',
    'SERVICE_TEMPORARILY_UNAVAILABLE': 'Prospeo is temporarily unavailable — try again shortly',
    'INTERNAL_ERROR':       'Prospeo had an internal error — try again shortly',
}


def _error_from(data, status):
    """Build a ProspeoError whose message says what went wrong, including
    Prospeo's own explanation (`filter_error` / `message`) when it sends one."""
    code   = data.get('error_code') or ''
    detail = data.get('filter_error') or data.get('message') or ''
    base   = _FRIENDLY_ERRORS.get(code) or f'Prospeo error {code or status}'
    return ProspeoError(f'{base}: {detail}' if detail else base, code)


_RATE_HEADERS = (
    'x-second-rate-limit', 'x-minute-rate-limit', 'x-minute-request-left', 'x-minute-reset-seconds',
    'x-daily-rate-limit', 'x-daily-request-left', 'x-daily-reset-seconds',
)


def _rate_info(resp):
    """Prospeo's rate-limit headers as ints (missing ones left out)."""
    info = {}
    for h in _RATE_HEADERS:
        try:
            info[h] = int(float(resp.headers.get(h)))
        except (TypeError, ValueError):
            pass
    return info


def _post(token, path, payload, patient=False):
    """
    POST to Prospeo, retrying on 429.

    Interactive calls (search, suggestions) give up after a few short waits so
    the page never hangs. Background imports pass patient=True and wait out
    the window Prospeo reports in its headers, up to ~6 times. An exhausted
    daily allowance is never retried — it can't clear for hours.
    """
    attempts = 5 if patient else 3
    from .prospeo_budget import request_slot, observe
    for attempt in range(attempts):
        try:
            with request_slot(token, path, payload) as allowance:
                resp = requests.post(
                    f'{_BASE}/{path}',
                    json=payload,
                    headers={'X-KEY': token, 'Content-Type': 'application/json'},
                    timeout=_TIMEOUT,
                )
                info = _rate_info(resp)
                if allowance is not None and resp.status_code >= 400 and 'x-daily-request-left' not in info:
                    # Confirmed failures do not consume request allowance.
                    if allowance.remaining is not None:
                        allowance.remaining += len(payload.get('data', [])) if path.startswith('bulk-') else 1
                observe(allowance, info)
        except requests.Timeout:
            raise ProspeoError("Prospeo didn't respond in time — try again", 'TIMEOUT')
        except requests.RequestException as exc:
            raise ProspeoError(f"Couldn't reach Prospeo ({exc.__class__.__name__}) — try again", 'NETWORK')

        if resp.status_code == 429:
            info = _rate_info(resp)
            logger.warning('Prospeo 429 on %s (attempt %s/%s): headers=%s body=%s',
                           path, attempt + 1, attempts, info, resp.text[:200])
            if info.get('x-daily-request-left') == 0:
                hours = max(1, round(info.get('x-daily-reset-seconds', 0) / 3600))
                limit = info.get('x-daily-rate-limit')
                raise ProspeoError(
                    f"You've used today's Prospeo request allowance"
                    f"{f' ({limit:,} per day on your plan)' if limit else ''}. "
                    f"It resets in about {hours} hour{'s' if hours != 1 else ''} — run the import again then.",
                    'DAILY_LIMIT', info)
            if attempt < attempts - 1:
                wait = info.get('x-minute-reset-seconds') if info.get('x-minute-request-left') == 0 else None
                wait = wait or 2 ** (attempt + 1)
                time.sleep(min(wait, 65) + 0.5)
                continue
            raise ProspeoError(_FRIENDLY_ERRORS['RATE_LIMITED'], 'RATE_LIMITED', info)

        try:
            data = resp.json()
        except ValueError:
            logger.warning('Prospeo %s returned non-JSON %s: %s', path, resp.status_code, resp.text[:300])
            raise ProspeoError(f'Prospeo returned an unexpected response (HTTP {resp.status_code})', 'BAD_RESPONSE')
        if resp.status_code >= 400 or data.get('error'):
            err = _error_from(data, resp.status_code)
            if err.code != 'NO_RESULTS':
                logger.warning('Prospeo %s failed: %s', path, err)
            raise err
        return data
    raise ProspeoError(_FRIENDLY_ERRORS['RATE_LIMITED'], 'RATE_LIMITED')


# Form keys whose values must come from a fixed Prospeo list
_ENUM_FIELDS = {
    'seniorities': ('seniority', SENIORITY_OPTIONS),
    'departments': ('department', DEPARTMENT_OPTIONS),
    'headcounts':  ('company size', HEADCOUNT_OPTIONS),
    'funding':     ('funding stage', FUNDING_OPTIONS),
    'industries':  ('industry', INDUSTRY_OPTIONS),
}


def build_filters(form):
    """Translate the Lead Search form's dict into Prospeo's `filters` object."""
    # Refuse anything outside Prospeo's fixed lists here, rather than paying
    # for a search Prospeo will reject with INVALID_FILTERS.
    for key, (label, allowed) in _ENUM_FIELDS.items():
        unknown = [v for v in (form.get(key) or []) if v and v not in allowed]
        if unknown:
            raise ProspeoError(f"Unknown {label}: {', '.join(unknown)} — pick from the list", 'BAD_INPUT')

    def values(key):
        return [v.strip() for v in (form.get(key) or []) if v and v.strip()]

    filters = {}
    for key, name in _LIST_FILTERS.items():
        if values(key):
            filters[name] = {'include': values(key)}

    if values('headcounts'):
        filters['company_headcount_range'] = values('headcounts')
    if values('funding'):
        filters['company_funding'] = {'stage': values('funding')}

    # Prospeo requires `include` on the job title filter and caps it at 50
    excluded_titles = values('job_titles_exclude')
    if excluded_titles:
        if 'person_job_title' not in filters:
            raise ProspeoError('Excluded job titles only work alongside at least one job title '
                               'to include — add one, or clear the exclusions', 'BAD_INPUT')
        filters['person_job_title']['exclude'] = excluded_titles
    if len(values('job_titles')) > 50:
        raise ProspeoError('Prospeo allows at most 50 job titles per search', 'BAD_INPUT')

    exp_min, exp_max = form.get('experience_min'), form.get('experience_max')
    if exp_min not in (None, '') or exp_max not in (None, ''):
        try:
            lo, hi = int(exp_min or 0), int(exp_max or 60)
        except (TypeError, ValueError):
            raise ProspeoError('Years of experience must be whole numbers', 'BAD_INPUT')
        if lo > hi:
            raise ProspeoError('Years of experience: the minimum is higher than the maximum', 'BAD_INPUT')
        if not (0 <= lo <= 60 and 0 <= hi <= 60):
            raise ProspeoError('Years of experience must be between 0 and 60', 'BAD_INPUT')
        filters['person_year_of_experience'] = {'min': lo, 'max': hi}

    return filters


def search(token, form, page=1, patient=False):
    """One page of search-person. Returns (results, pagination); results are {person, company} dicts.
    Background imports pass patient=True to wait out rate limits."""
    filters = build_filters(form)
    # Prospeo refuses an empty search; catch it before spending a request
    if not filters:
        raise ProspeoError('Add at least one filter to search', 'NO_FILTERS')
    try:
        data = _post(token, 'search-person', {'page': page, 'filters': filters}, patient=patient)
    except ProspeoError as exc:
        if exc.code == 'NO_RESULTS':
            return [], {'current_page': page, 'total_page': 0, 'total_count': 0}
        raise
    return data.get('results') or [], data.get('pagination') or {}


def suggestions(token, kind, query):
    """Free autocomplete for location / job_title / industry / technology filter values."""
    req_key, resp_key = SUGGESTION_KINDS[kind]
    data = _post(token, 'search-suggestions', {req_key: query})
    items = data.get(resp_key) or []
    # Locations come back as {name, type}; the rest as plain strings
    return [i['name'] if isinstance(i, dict) else i for i in items]


def preview_row(result):
    """Shape a search result for the preview table."""
    person  = result.get('person') or {}
    company = result.get('company') or {}
    loc     = person.get('location') or {}
    name = (person.get('full_name') or
            f"{person.get('first_name') or ''} {person.get('last_name') or ''}").strip()
    return {
        'id':       person.get('person_id') or '',
        'name':     name,
        'title':    person.get('current_job_title') or '',
        'company':  company.get('name') or '',
        'location': ', '.join(filter(None, [loc.get('city'), loc.get('state'), loc.get('country')])),
    }


# Bulk enrichment is the efficient path, but some Prospeo accounts have it
# rate-limited to a standstill (seen live: 429s with x-second-rate-limit: 1
# that never clear, even a minute apart). When bulk stays refused, switch to
# the single /enrich-person endpoint, one person per second, for the rest of
# the process. If that is refused too, stop with an explanation.
_use_single_enrich = False


def _refused(exc):
    per_second = exc.rate_info.get('x-second-rate-limit')
    limit = f' (it reports a limit of {per_second} per second)' if per_second else ''
    return ProspeoError(
        f'Prospeo keeps refusing email lookups for this API key{limit}, even after waiting. '
        f'This usually means your Prospeo plan does not include API email lookups, or its '
        f'allowance is used up — check your plan and API usage at app.prospeo.io, then run '
        f'the import again.', 'ENRICH_REFUSED', exc.rate_info)


def _enrich_one(token, pid):
    """One person through /enrich-person. Returns a {person, company} dict or None."""
    try:
        data = _post(token, 'enrich-person', {
            'only_verified_email': True,
            'enrich_mobile': True,
            'only_verified_mobile': True,
            'data': {'person_id': pid},
        }, patient=True)
    except ProspeoError as exc:
        if exc.code == 'NO_MATCH':
            return None  # no verified email — not charged
        raise
    return {'person': data.get('person'), 'company': data.get('company')}


def bulk_enrich(token, person_ids):
    """
    Reveal verified mobiles and emails for up to 50 Prospeo person ids (background use —
    waits out rate limits). Returns (matched, requested) — matched is a list
    of {person, company} dicts.
    """
    global _use_single_enrich
    if not person_ids:
        return [], 0
    ids = person_ids[:ENRICH_BATCH]

    if not _use_single_enrich:
        try:
            data = _post(token, 'bulk-enrich-person', {
                'only_verified_email': True,
                'enrich_mobile': True,
                'only_verified_mobile': True,
                'data': [{'identifier': pid, 'person_id': pid} for pid in ids],
            }, patient=True)
            return data.get('matched') or [], len(ids)
        except ProspeoError as exc:
            if exc.code != 'RATE_LIMITED':
                raise
            logger.warning('Prospeo bulk enrich refused (%s) — switching to one-at-a-time '
                           'enrichment', exc.rate_info)
            _use_single_enrich = True

    matched = []
    for n, pid in enumerate(ids):
        if n:
            time.sleep(1.1)  # stay under the per-second allowance
        try:
            result = _enrich_one(token, pid)
        except ProspeoError as exc:
            if exc.code == 'RATE_LIMITED':
                exc = _refused(exc)
            exc.partial_matches = matched
            exc.partial_requested = n
            raise exc
        if result and result.get('person'):
            matched.append(result)
    return matched, len(ids)


def account_information(token):
    """Free credit balance; daily request allowance is a separate header."""
    try:
        resp = requests.get(f'{_BASE}/account-information', headers={'X-KEY': token}, timeout=_TIMEOUT)
        data = resp.json()
    except requests.RequestException:
        raise ProspeoError('Could not refresh Prospeo availability. Try again.', 'NETWORK')
    except ValueError:
        raise ProspeoError('Prospeo returned an invalid account response.', 'BAD_RESPONSE')
    if resp.status_code >= 400 or data.get('error'):
        raise _error_from(data, resp.status_code)
    account = data.get('response') or {}
    try:
        credits = max(0, int(account['remaining_credits']))
    except (KeyError, TypeError, ValueError):
        raise ProspeoError('Prospeo did not report a credit balance.', 'BAD_RESPONSE')
    return {'remaining_credits': credits, 'current_plan': str(account.get('current_plan') or '').upper()}


def availability(token):
    from .prospeo_budget import snapshot
    account = account_information(token)
    daily = snapshot(token)
    # Only an estimate until the first enrichment response supplies live headers.
    plan_limit = {'FREE': 50, 'STARTER': 2000, 'GROWTH': 5000, 'PRO': 500000}.get(account['current_plan'])
    remaining = daily['remaining']
    ceiling = remaining if remaining is not None else plan_limit
    # Verified mobile enrichment costs 10 credits; search pages cost extra.
    maximum = min(account['remaining_credits'] // 10, MAX_PAGES * PER_PAGE)
    if ceiling is not None:
        maximum = min(maximum, ceiling)
    while maximum and maximum * 10 + (maximum + PER_PAGE - 1) // PER_PAGE > account['remaining_credits']:
        maximum -= 1
    return {**account, **daily, 'max_contacts': maximum, 'estimated': remaining is None}


def contact_kwargs(result):
    """Map an enriched {person, company} record to Contact.objects.create kwargs (minus workspace/stage)."""
    person  = result.get('person') or {}
    company = result.get('company') or {}
    loc     = person.get('location') or {}
    email   = person.get('email') or {}
    if isinstance(email, str):
        email = {'email': email}
    mobile = person.get('mobile') or {}
    # Never treat an unverified provider number as a verified mobile.
    phone = ''
    if isinstance(mobile, dict) and mobile.get('status') == 'VERIFIED' and mobile.get('revealed') is True:
        candidate = mobile.get('mobile')
        if isinstance(candidate, str) and '*' not in candidate:
            phone = candidate
    name = (person.get('full_name') or
            f"{person.get('first_name') or ''} {person.get('last_name') or ''}").strip()
    location = ', '.join(filter(None, [
        (loc.get('city') or '').strip(),
        (loc.get('state') or '').strip(),
        (loc.get('country') or '').strip(),
    ]))
    return dict(
        name           = name[:200],
        email          = (email.get('email') or '').strip().lower()[:254],
        email_status   = (email.get('status') or '')[:100],
        phone          = phone.strip()[:50],
        role           = (person.get('current_job_title') or '').strip()[:200],
        company        = (company.get('name') or '').strip()[:200],
        company_domain = (company.get('domain') or '').strip()[:200],
        linkedin       = (person.get('linkedin_url') or '').strip()[:200],
        location       = location[:200],
        industry       = (company.get('industry') or '').strip()[:200],
        prospeo_id     = (person.get('person_id') or '')[:64],
        source         = 'prospeo',
    )


# ── Saved searches ────────────────────────────────────────────────────────────

_FORM_LIST_KEYS = ('job_titles', 'job_titles_exclude', 'person_locations', 'company_locations',
                   'industries', 'technologies', 'seniorities', 'departments', 'headcounts', 'funding')


def normalize_form(form):
    """The Lead Search form with blanks dropped and lists de-duplicated, so two
    searches with the same filters compare equal regardless of tick order."""
    out = {}
    for key in _FORM_LIST_KEYS:
        values = sorted({str(v).strip() for v in (form.get(key) or []) if v and str(v).strip()})
        if values:
            out[key] = values
    for key in ('experience_min', 'experience_max'):
        if form.get(key) not in (None, ''):
            out[key] = str(form[key])
    return out


def form_hash(form):
    import hashlib
    import json
    blob = json.dumps(normalize_form(form), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _few(values, n=2):
    return ', '.join(values[:n]) + (f' +{len(values) - n}' if len(values) > n else '')


def summarize_form(form):
    """A short human name for a search, e.g. 'United States · Sales, Marketing · 1–100 employees'."""
    f = normalize_form(form)
    parts = []
    if f.get('person_locations'):
        parts.append(_few(f['person_locations']))
    if f.get('job_titles'):
        parts.append(_few(f['job_titles']))
    if f.get('departments'):
        parts.append(_few(f['departments']))
    if f.get('seniorities'):
        parts.append(_few(f['seniorities']))
    if f.get('industries'):
        parts.append(_few(f['industries']))
    if f.get('headcounts'):
        ranks = sorted(f['headcounts'], key=HEADCOUNT_OPTIONS.index)
        lo = ranks[0].split('-')[0].rstrip('+')
        hi = ranks[-1].split('-')[-1]
        size = f'{int(lo):,}+' if hi.endswith('+') or hi == lo else f'{int(lo):,}–{int(hi):,}'
        parts.append(f'{size} employees')
    if f.get('company_locations'):
        parts.append('HQ ' + _few(f['company_locations']))
    if f.get('funding'):
        parts.append(_few(f['funding']))
    if f.get('technologies'):
        parts.append('uses ' + _few(f['technologies']))
    if f.get('experience_min') or f.get('experience_max'):
        parts.append(f"{f.get('experience_min', '0')}–{f.get('experience_max', '60')} yrs exp")
    return (' · '.join(parts) or 'Lead search')[:200]
