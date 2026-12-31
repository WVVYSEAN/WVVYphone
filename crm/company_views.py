"""Company directory built from workspace company records and contact employers."""
import os
import secrets
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Min, Q
from django.db.models.functions import Lower, Trim
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from urllib.parse import urlencode, urlsplit

from .models import Campaign, Company, CompanyActivity, CompanyFormDFiling, CompanyFormDCandidate, CompanyFormDCoverage, Contact, ContactList, Workspace
from .company_forms import CompanyActivityForm, CompanyProfileForm
from .services import gleif
from .services.sec_edgar import EdgarError, fetch_submissions, sync_company
from .services.acquisitions import ACQUISITION_FORMS
from .services.company_search import CompanySearchError, interpret_search, apply_search, describe_plan, missing_location_count
from .campaign_dashboard import campaign_contacts
from .views import workspace_required


def directory(workspace, contacts=None):
    # Employer names are currently text fields. Combine case/whitespace variants
    # without changing imported contacts or inventing links across workspaces.
    rows = {}
    filtered = contacts is not None
    if contacts is None:
        contacts = Contact.objects.filter(workspace=workspace)
    for row in (contacts
                .annotate(company_key=Lower(Trim('company'))).exclude(company_key='')
                .order_by().values('company_key').annotate(
                    name=Min('company'), employees=Count('pk'),
                    industry=Min('industry', filter=~Q(industry='')),
                    website=Min('company_domain', filter=~Q(company_domain='')))):
        row['name'] = row['name'].strip()
        rows[row['company_key']] = row
    for company in Company.objects.filter(workspace=workspace).order_by('pk'):
        key = company.company_name.strip().lower()
        if not key:
            continue
        if filtered and key not in rows:
            continue
        row = rows.setdefault(key, {'company_key': key, 'name': company.company_name.strip(),
                                   'employees': 0, 'industry': '', 'website': ''})
        row['name'] = company.company_name.strip()
        row['industry'] = row['industry'] or company.industry
        row['website'] = row['website'] or company.website
    return sorted(rows.values(), key=lambda row: row['name'].lower())


@workspace_required
@require_http_methods(['GET', 'POST'])
def companies(request, workspace, membership):
    query = request.GET.get('q', '').strip()[:200]
    searches = request.session.get('company_ai_searches', {})
    token = request.GET.get('ai', '')[:40]
    search = searches.get(f'{workspace.pk}:{token}', {}) if token else {}
    ai_error = ''
    prompt = search.get('prompt', '')
    if token and not search:
        ai_error = 'This search has expired. Please ask again.'
    if request.method == 'POST':
        prompt = request.POST.get('prompt', '').strip()
        try:
            if not 1 <= len(prompt) <= 1000:
                raise CompanySearchError('Enter a message between 1 and 1,000 characters.')
            if not cache.add(f'company-ai:{workspace.pk}:{request.user.pk}', True, timeout=2):
                raise CompanySearchError('Please wait a few seconds before asking again.')
            history = search.get('history', [])[-8:]
            industries = sorted(set(Contact.objects.filter(workspace=workspace).exclude(industry='').values_list('industry', flat=True)) |
                                set(Company.objects.filter(workspace=workspace).exclude(industry='').values_list('industry', flat=True)))[:500]
            plan = interpret_search(prompt, context={'previous_plan': search.get('plan'), 'conversation': history,
                                                     'available_industries': industries})
            message = plan.get('assistant_message') or ('I’ll look for ' + describe_plan(plan) + '.')
            active_plan = search.get('plan') if plan.get('action') == 'clarify' else plan
            if active_plan is None:
                active_plan = {'text': '', 'category': '', 'location': [], 'min_employees': None,
                    'max_employees': None, 'acquired_from': None, 'acquired_before': None, 'unsupported': ''}
            history = (history + [{'role': 'user', 'content': prompt}, {'role': 'assistant', 'content': message}])[-10:]
            token = secrets.token_hex(12)
            searches[f'{workspace.pk}:{token}'] = {'prompt': prompt, 'plan': active_plan,
                'history': history, 'suggestions': plan.get('suggestions', [])}
            request.session['company_ai_searches'] = dict(list(searches.items())[-8:])
            params = request.GET.dict()
            params.pop('page', None)
            params.pop('q', None)
            params['ai'] = token
            return redirect(reverse('companies') + '?' + urlencode(params))
        except CompanySearchError as error:
            ai_error = str(error)
    lists = ContactList.objects.filter(workspace=workspace).order_by(Lower('name'), 'pk')
    campaigns = Campaign.objects.filter(workspace=workspace).order_by(Lower('name'), 'pk')
    selected = {}
    for param, options in (('list', lists), ('campaign', campaigns)):
        raw = request.GET.get(param, '')
        if raw and raw != 'all':
            try:
                selected[param] = options.get(pk=int(raw))
            except (ValueError, OverflowError, ContactList.DoesNotExist, Campaign.DoesNotExist):
                raise Http404('Filter not found')
    contacts = None
    if selected:
        contacts = campaign_contacts(workspace, selected.get('campaign'))
        if 'list' in selected:
            contacts = contacts.filter(pk__in=selected['list'].contacts.values('pk'))
    rows = directory(workspace, contacts)
    location_unknown_count = missing_location_count(rows, workspace) if search.get('plan', {}).get('location') else 0
    if query:
        rows = [row for row in rows if query.lower() in
                ' '.join(str(row.get(key) or '') for key in ('name', 'industry', 'website')).lower()]
    if search and not ai_error:
        rows = apply_search(rows, workspace, search['plan'])
    if ai_error:
        rows = []
    return render(request, 'crm/companies.html', {
        'page_obj': Paginator(rows, 50).get_page(request.GET.get('page')),
        'company_count': len(rows), 'query': query,
        'lists': lists, 'campaigns': campaigns, 'filters_active': bool(selected) or bool(search),
        'selected_list': selected.get('list'), 'selected_campaign': selected.get('campaign'),
        'ai_token': token, 'ai_prompt': prompt, 'ai_error': ai_error,
        'ai_history': search.get('history', []), 'ai_suggestions': search.get('suggestions', []),
        'ai_summary': describe_plan(search['plan']) if search and not ai_error else '',
        'ai_acquisitions': bool(search.get('plan', {}).get('acquired_from')),
        'location_unknown_count': location_unknown_count,
    })


@workspace_required
def company_detail(request, workspace, membership):
    key = request.GET.get('name', '').strip().lower()[:200]
    if not key:
        raise Http404('Company not found')
    employees = (Contact.objects.filter(workspace=workspace)
                 .annotate(company_key=Lower(Trim('company'))).filter(company_key=key))
    company = (Company.objects.filter(workspace=workspace)
               .annotate(company_key=Lower(Trim('company_name'))).filter(company_key=key).first())
    first = employees.order_by('pk').first()
    if company is None and first is None:
        raise Http404('Company not found')
    name = company.company_name.strip() if company else first.company.strip()
    count = employees.count()
    query = request.GET.get('q', '').strip()[:200]
    if query:
        employees = employees.filter(Q(name__icontains=query) | Q(email__icontains=query) |
                                     Q(role__icontains=query) | Q(location__icontains=query))
    return render(request, 'crm/company_detail.html', {
        'company_name': name, 'company_key': key, 'company': company,
        'employee_count': count, 'query': query,
        'page_obj': Paginator(employees.order_by(Lower('name'), 'pk'), 100).get_page(request.GET.get('page')),
    })


@workspace_required
@require_http_methods(['GET', 'POST'])
def company_profile(request, workspace, membership):
    key = request.GET.get('name', '').strip().lower()[:200]
    if not key:
        raise Http404('Company not found')
    employees = Contact.objects.filter(workspace=workspace).annotate(
        company_key=Lower(Trim('company'))).filter(company_key=key)
    company = Company.objects.filter(workspace=workspace).annotate(
        company_key=Lower(Trim('company_name'))).filter(company_key=key).order_by('pk').first()
    first = employees.order_by('pk').first()
    if company is None and first is None:
        raise Http404('Company not found')
    name = company.company_name.strip() if company else first.company.strip()
    if company is None:
        website = employees.exclude(company_domain='').values_list('company_domain', flat=True).first() or ''
        if website and not website.startswith(('http://', 'https://')):
            website = 'https://' + website
        company = Company(workspace=workspace, company_name=name, website=website,
                          industry=employees.exclude(industry='').values_list('industry', flat=True).first() or '')
    profile_form = CompanyProfileForm(instance=company)
    activity_form = CompanyActivityForm()
    status = 200
    gleif_candidates = []
    gleif_error = ''
    edgar_candidate = None
    edgar_error = ''
    edgar_action = request.POST.get('action', '') if request.method == 'POST' else ''
    if edgar_action.startswith('gleif_'):
        if membership.role not in ('owner', 'admin'):
            return HttpResponseBadRequest('Only workspace admins can manage GLEIF matches.')
        review_key = f'gleif:{workspace.pk}:{key}'
        try:
            if edgar_action == 'gleif_search':
                gleif_candidates = gleif.search(request.POST.get('legal_name', '').strip() or name)
                request.session[review_key] = {'leis': {c['lei']: c['legal_name'] for c in gleif_candidates}, 'at': timezone.now().timestamp()}
            elif edgar_action == 'gleif_connect':
                reviewed = request.session.get(review_key, {})
                lei = request.POST.get('lei', '')
                if lei not in reviewed.get('leis', []) or timezone.now().timestamp() - reviewed.get('at', 0) > 1800 or request.POST.get('confirm_match') != 'yes':
                    raise gleif.GleifError('Search again and confirm the correct legal entity before saving.')
                data = gleif.fetch(lei)
                if data['legal_name'] != reviewed['leis'][lei]:
                    raise gleif.GleifError('The legal name changed. Search and review the match again.')
                company = gleif.connect(company, data, request.user)
                request.session.pop(review_key, None)
                return redirect(reverse('company_profile') + '?' + urlencode({'name': key}))
            elif edgar_action == 'gleif_refresh' and company.pk and company.lei:
                gleif.connect(company, gleif.fetch(company.lei), request.user)
                return redirect(reverse('company_profile') + '?' + urlencode({'name': key}))
            else:
                raise gleif.GleifError('Choose a valid GLEIF action.')
        except gleif.GleifError as error:
            gleif_error = str(error)
            status = 400
    elif edgar_action.startswith('edgar_'):
        if membership.role not in ('owner', 'admin'):
            return HttpResponseBadRequest('Only workspace admins can manage the SEC connection.')
        try:
            if not company.pk or not company.sec_cik:
                raise EdgarError('Save a SEC CIK in company details first.')
            if edgar_action == 'edgar_lookup':
                edgar_candidate = fetch_submissions(company.sec_cik)
            elif edgar_action == 'edgar_connect':
                data = fetch_submissions(company.sec_cik)
                if request.POST.get('reviewed_cik') != company.sec_cik or request.POST.get('reviewed_name') != data['name']:
                    raise EdgarError('Review the current SEC company record before connecting.')
                if request.POST.get('confirm_match') != 'yes':
                    raise EdgarError('Confirm that this is the correct legal entity.')
                company.sec_verified_cik = company.sec_cik
                company.sec_verified_at = timezone.now()
                company.sec_legal_name = data['name'][:250]
                company.sec_sync_enabled = True
                company.save(update_fields=['sec_verified_cik', 'sec_verified_at', 'sec_legal_name', 'sec_sync_enabled'])
                sync_company(company)
                return redirect(reverse('company_profile') + '?' + urlencode({'name': key}))
            elif edgar_action == 'edgar_sync':
                sync_company(company)
                return redirect(reverse('company_profile') + '?' + urlencode({'name': key}))
            elif edgar_action == 'edgar_pause':
                company.sec_sync_enabled = False
                company.save(update_fields=['sec_sync_enabled'])
                return redirect(reverse('company_profile') + '?' + urlencode({'name': key}))
            else:
                raise EdgarError('Choose a valid SEC action.')
        except EdgarError as error:
            edgar_error = str(error)
            status = 400
            if company.pk:
                company.refresh_from_db()
    elif request.method == 'POST':
        action = request.POST.get('action')
        form = CompanyProfileForm(request.POST, instance=company) if action == 'profile' else CompanyActivityForm(request.POST)
        if action not in ('profile', 'activity'):
            return HttpResponseBadRequest('Choose a valid company action.')
        if action == 'profile' and form.is_valid() and membership.role not in ('owner', 'admin'):
            original_cik = Company.objects.filter(pk=company.pk).values_list('sec_cik', flat=True).first() or ''
            if form.cleaned_data['sec_cik'] != original_cik:
                form.add_error('sec_cik', 'Only workspace admins can change the SEC match.')
        if form.is_valid():
            with transaction.atomic():
                # Serialize first saves of contact-derived profiles to avoid duplicates.
                Workspace.objects.select_for_update().get(pk=workspace.pk)
                existing = Company.objects.filter(workspace=workspace).annotate(
                    company_key=Lower(Trim('company_name'))).filter(company_key=key).order_by('pk').first()
                company = existing or company
                if action == 'profile':
                    original_cik = existing.sec_cik if existing else ''
                    for field in form.Meta.fields:
                        setattr(company, field, form.cleaned_data[field])
                    if company.sec_cik != original_cik:
                        company.sec_sync_enabled = False
                        company.sec_verified_cik = ''
                        company.sec_verified_at = None
                        company.sec_legal_name = ''
                        company.sec_last_synced_at = None
                        company.sec_last_checked_at = None
                        company.sec_last_error = ''
                    company.save()
                    CompanyActivity.objects.create(company=company, title='Company profile updated', created_by=request.user)
                else:
                    if not company.pk:
                        company.save()
                    CompanyActivity.objects.create(company=company, created_by=request.user,
                        title=form.cleaned_data['title'], summary=form.cleaned_data['summary'])
            return redirect(reverse('company_profile') + '?' + urlencode({'name': key}))
        status = 400
        if action == 'profile':
            profile_form = form
        else:
            activity_form = form
    website = company.website
    website_url = website if urlsplit(website).scheme in ('http', 'https') else ''
    activities = company.activities.all() if company.pk else CompanyActivity.objects.none()
    analysis = activities.filter(document_form__in=ACQUISITION_FORMS).exclude(document_url='')
    return render(request, 'crm/company_profile.html', {
        'company': company, 'company_name': name, 'company_key': key,
        'employee_count': employees.count(), 'employees': employees.order_by(Lower('name'), 'pk')[:6],
        'website_url': website_url, 'profile_form': profile_form, 'activity_form': activity_form,
        'gleif_candidates': gleif_candidates, 'gleif_error': gleif_error, 'gleif_searched': edgar_action == 'gleif_search',
        'form_d_candidates': CompanyFormDCandidate.objects.filter(company=company, document__status='imported').select_related('document')[:4] if company.pk else [],
        'form_d_coverage': CompanyFormDCoverage.objects.filter(company=company).first() if company.pk else None,
        'form_d_filings': CompanyFormDFiling.objects.filter(activity__company=company).select_related('activity__company')[:4] if company.pk else [],
        'edgar_candidate': edgar_candidate, 'edgar_error': edgar_error,
        'acquisition_count': company.deals.exclude(status='stake').count() if company.pk else 0,
        'analysis_count': analysis.filter(acquisition_checked_at__isnull=False).count(),
        'analysis_pending': analysis.filter(acquisition_checked_at__isnull=True).count(),
        'analysis_errors': analysis.exclude(acquisition_error='').count(),
        'analysis_available': bool(os.environ.get('OPENAI_API_KEY')),
        'activity_page': Paginator(activities.select_related('created_by').prefetch_related('deal_evidence__deal'), 4).get_page(1),
    }, status=status)


@workspace_required
@require_http_methods(['GET'])
def company_activity(request, workspace, membership):
    key = request.GET.get('name', '').strip().lower()[:200]
    if not key:
        raise Http404('Company not found')
    company = Company.objects.filter(workspace=workspace).annotate(
        company_key=Lower(Trim('company_name'))).filter(company_key=key).order_by('pk').first()
    contact = Contact.objects.filter(workspace=workspace).annotate(
        company_key=Lower(Trim('company'))).filter(company_key=key).order_by('pk').first()
    if company is None and contact is None:
        raise Http404('Company not found')
    activities = company.activities.select_related('created_by').prefetch_related('deal_evidence__deal') if company else CompanyActivity.objects.none()
    kind = request.GET.get('type', 'all')
    if kind not in ('all', 'acquisitions', 'stakes'):
        kind = 'all'
    deals = company.deals.prefetch_related('evidence__activity') if company else None
    deal_page = None
    if kind != 'all':
        if deals is None:
            deals = []
        elif kind == 'stakes':
            deals = deals.filter(status='stake')
        else:
            deals = deals.exclude(status='stake')
        deal_page = Paginator(deals, 20).get_page(request.GET.get('page'))
    return render(request, 'crm/company_activity.html', {
        'company_name': company.company_name.strip() if company else contact.company.strip(),
        'company_key': key,
        'kind': kind, 'deal_page': deal_page,
        'analysis_available': bool(os.environ.get('OPENAI_API_KEY')),
        'activity_page': Paginator(activities, 20).get_page(request.GET.get('page')),
    })


@workspace_required
@require_http_methods(['GET'])
def company_form_d(request, workspace, membership):
    key = request.GET.get('name', '').strip().lower()[:200]
    company = Company.objects.filter(workspace=workspace).annotate(key=Lower(Trim('company_name'))).filter(key=key).order_by('pk').first()
    if company is None:
        raise Http404('Company not found')
    candidates = CompanyFormDCandidate.objects.filter(company=company).select_related('document')
    return render(request, 'crm/company_form_d.html', {
        'company': company, 'company_name': company.company_name, 'company_key': key,
        'coverage': CompanyFormDCoverage.objects.filter(company=company).first(),
        'candidate_count': candidates.count(),
        'parsed_count': candidates.filter(document__status='imported').count(),
        'pending_count': candidates.filter(document__status='pending').count(),
        'unsupported_count': candidates.filter(document__status='unsupported').count(),
        'error_count': candidates.filter(document__status='error').count(),
        'page_obj': Paginator(candidates, 20).get_page(request.GET.get('page')),
    })
