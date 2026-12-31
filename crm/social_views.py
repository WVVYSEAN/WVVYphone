import threading
from datetime import timedelta

from django.db import transaction
from django.db.models.functions import Lower, Trim
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Company, Contact, ContactList, SocialScan
from .services.social_discovery import run_scan
from .views import workspace_required


def company_target(workspace, name):
    key = name.strip().lower()
    company = Company.objects.filter(workspace=workspace).annotate(key=Lower(Trim('company_name'))).filter(key=key).first()
    employees = Contact.objects.filter(workspace=workspace).annotate(key=Lower(Trim('company'))).filter(key=key)
    if not company and not employees.exists():
        raise Http404
    return {'kind': 'company', 'name': company.company_name if company else name.strip(),
            'website': (company.website if company else '') or employees.exclude(company_domain='').values_list('company_domain', flat=True).first() or ''}


@workspace_required
@require_POST
def start(request, workspace, membership):
    kind = request.POST.get('kind')
    if kind == 'contact':
        contact = get_object_or_404(Contact, workspace=workspace, pk=request.POST.get('pk'))
        website = contact.company_domain
        if not website and contact.company.strip():
            website = company_target(workspace, contact.company)['website']
        targets = [{'kind': 'contact', 'pk': contact.pk, 'name': contact.name, 'website': website}]
    elif kind == 'company':
        targets = [company_target(workspace, request.POST.get('name', ''))]
    elif kind == 'list':
        listing = get_object_or_404(ContactList, workspace=workspace, pk=request.POST.get('pk'))
        names = listing.contacts.filter(workspace=workspace).annotate(key=Lower(Trim('company'))).exclude(key='').order_by().values_list('key', flat=True).distinct()
        targets = [company_target(workspace, name) for name in names]
    else:
        return HttpResponseBadRequest('Unknown scan type.')
    # Reuse active work rather than allowing double-clicks to spawn more crawlers.
    active = SocialScan.objects.filter(workspace=workspace, status__in=['queued', 'running'], created_at__gte=timezone.now()-timedelta(hours=1)).first()
    if active:
        return redirect('social_scan', pk=active.pk)
    scan = SocialScan.objects.create(workspace=workspace, targets=targets)
    transaction.on_commit(lambda: threading.Thread(target=run_scan, args=(scan.pk,), daemon=True).start())
    return redirect('social_scan', pk=scan.pk)


@workspace_required
def detail(request, pk, workspace, membership):
    scan = get_object_or_404(SocialScan, pk=pk, workspace=workspace)
    if scan.status in ('queued', 'running') and scan.created_at < timezone.now()-timedelta(hours=1):
        scan.status = 'failed'
        scan.error = 'Scan timed out or was interrupted. Please retry from the original record.'
        scan.save(update_fields=['status', 'error'])
    return render(request, 'crm/social_scan.html', {'scan': scan})


@workspace_required
@require_POST
@transaction.atomic
def accept(request, pk, workspace, membership):
    scan = get_object_or_404(SocialScan.objects.select_for_update(), pk=pk, workspace=workspace)
    if scan.status != 'complete':
        return HttpResponseBadRequest('Wait until the scan completes.')
    try:
        ri, ci = int(request.POST['result']), int(request.POST['candidate'])
        if ri < 0 or ci < 0:
            raise ValueError
        result = scan.results[ri]
        candidate = result['candidates'][ci]
    except (KeyError, ValueError, IndexError):
        return HttpResponseBadRequest('Invalid suggestion.')
    target = result['target']
    if target['kind'] == 'contact':
        record = get_object_or_404(Contact.objects.select_for_update(), pk=target['pk'], workspace=workspace)
    else:
        record = Company.objects.filter(workspace=workspace).annotate(key=Lower(Trim('company_name'))).filter(key=target['name'].strip().lower()).first()
        if record is None:
            record = Company.objects.create(workspace=workspace, company_name=target['name'], website=target['website'])
    field = candidate['network']
    if getattr(record, field) and getattr(record, field) != candidate['url']:
        return HttpResponseBadRequest('A different link is already saved. Existing social links are preserved.')
    # Conditional update also preserves links saved concurrently from another scan.
    type(record).objects.filter(pk=record.pk, **{field: ''}).update(**{field: candidate['url']})
    candidate['saved'] = True
    scan.save(update_fields=['results'])
    return redirect('social_scan', pk=scan.pk)


@workspace_required
def history(request, workspace, membership):
    return render(request, 'crm/social_scans.html', {
        'scans': SocialScan.objects.filter(workspace=workspace).order_by('-created_at')[:100],
    })
