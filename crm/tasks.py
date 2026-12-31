"""
Background tasks for long-running operations.

Despite the historical filename and prior @shared_task decorators, these are
plain functions invoked directly via threading.Thread from views.py. Do not
re-add Celery decorators or .delay() without provisioning a dedicated worker
service — the gunicorn-thread approach is intentional.

Tasks:
  run_apify_import(run_pk, job_pk)          — Import leads from an Apify dataset
                                              into the hopper. Sends nothing.
  run_backup_outreach_task(workspace_pk, user_pk, job_pk) — Re-send to missed contacts
  run_pdf_email_import(import_pk)           — Convert an uploaded PDF into a
                                              paused email variant
  run_html_email_import(import_pk)          — Make an uploaded HTML mockup
                                              inbox-safe as a paused variant
  run_manual_import(import_pk)              — Turn an uploaded spreadsheet into
                                              hopper leads. Sends nothing.
"""
import logging

import requests
from django.conf import settings
from crm.services.phones import has_phone
from django.utils import timezone

logger = logging.getLogger(__name__)

_PROGRESS_INTERVAL = 50  # write progress to DB every N records

# ZeroBounce answers that mean "I couldn't check this", as opposed to a verdict
# on the address. An exhausted account returns these for everything.
_UNVERIFIABLE_STATUSES = {'unknown', 'error', 'no_key'}
_UNVERIFIABLE_LIMIT    = 25  # consecutive misses before we call it an outage


def _fail_import(run_pk, job_pk, message, found=0, filtered=0, imported=0):
    """
    Stop an import with a visible reason, leaving the dataset re-importable.

    The Apify dataset id stays on the run on purpose: the leads have been paid
    for, so the user must be able to retry once the underlying problem is
    fixed rather than losing the run.
    """
    from crm.models import ApifyRun, TaskJob

    now = timezone.now()
    TaskJob.objects.filter(pk=job_pk).update(
        status='failed',
        phase='',
        error_message=message[:500],
        leads_total=found,
        leads_filtered=filtered,
        leads_imported=imported,
        completed_at=now,
    )
    ApifyRun.objects.filter(pk=run_pk).update(
        status='FAILED',
        error_message=message[:500],
        leads_total=found,
        leads_filtered=filtered,
        leads_imported=imported,
        completed_at=now,
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _parse_item_to_contact_kwargs(item, workspace):
    """Convert a raw Apify dataset item dict to Contact.objects.create kwargs."""
    first   = (item.get('firstName') or '').strip()
    last    = (item.get('lastName')  or '').strip()
    name    = (f"{first} {last}".strip()
               or (item.get('fullName') or '').strip()
               or (item.get('name')     or '').strip())
    email   = (item.get('email') or '').strip().lower()
    company = (item.get('organizationName') or item.get('companyName') or '').strip()

    location = ', '.join(filter(None, [
        (item.get('city')    or '').strip(),
        (item.get('state')   or '').strip(),
        (item.get('country') or '').strip(),
    ]))

    _phone = item.get('phone_numbers') or item.get('phone') or ''
    if isinstance(_phone, list):
        _first = _phone[0] if _phone else ''
        if isinstance(_first, dict):
            _phone = _first.get('sanitizedNumber') or _first.get('number') or ''
        else:
            _phone = _first
    if not isinstance(_phone, str):
        _phone = ''

    return dict(
        workspace = workspace,
        name      = name[:200],
        email     = email[:254],
        phone     = _phone.strip()[:50],
        role      = (item.get('position') or item.get('title') or '').strip()[:200],
        company   = company[:200],
        linkedin  = (item.get('linkedinUrl') or '').strip()[:200],
        location  = location[:200],
        industry  = (item.get('organizationIndustry') or item.get('industry') or '').strip()[:200],
        source    = 'apify_advanced_search',
        stage     = 'cold_lead',
    ), name, email, company


def _fetch_dataset_pages(dataset_id, token):
    """Generator: yield lists of items from the Apify dataset, page by page."""
    offset = 0
    limit  = 1000
    while True:
        try:
            resp = requests.get(
                f'https://api.apify.com/v2/datasets/{dataset_id}/items',
                params={'format': 'json', 'clean': 'true',
                        'offset': offset, 'limit': limit},
                headers={'Authorization': f'Bearer {token}'},
                timeout=60,
            )
            resp.raise_for_status()
            items = resp.json()
        except Exception as exc:
            logger.error('Error fetching Apify dataset %s at offset %s: %s',
                         dataset_id, offset, exc)
            return

        if not items:
            return

        yield items

        if len(items) < limit:
            return
        offset += limit


# ── Tasks ─────────────────────────────────────────────────────────────────────

def run_apify_import(run_pk, job_pk):
    """
    Fetch Apify dataset items and create Contact records in the hopper.

    Sending is not part of this — imported leads wait until someone starts
    their sequence. Progress is written to TaskJob every _PROGRESS_INTERVAL
    records.
    """
    from crm.models import ApifyRun, Contact, TaskJob

    try:
        TaskJob.objects.filter(pk=job_pk).update(status='running', phase='importing')

        run = ApifyRun.objects.get(pk=run_pk)
        workspace = run.workspace

        token      = getattr(settings, 'APIFY_API_TOKEN', '')
        dataset_id = run.apify_dataset_id

        existing_contacts = {
            email.lower(): pk for email, pk in
            Contact.objects
            .filter(workspace=workspace, email__gt='')
            .values_list('email', 'pk')
        }
        existing_emails = set(existing_contacts)

        # Every import lands in the hopper and waits there. Emails only go out
        # once someone presses "Start Sequence" on the Hopper page, so this
        # task never sends anything. The campaign chosen for the search is
        # recorded now so the drain knows what to send later.
        assigned_campaign = run.campaign

        # ── Import ───────────────────────────────────────────────────────────
        from crm.services import zerobounce
        from crm.services.apify import is_lead_record, matches_industry, wanted_industries
        from crm.services.zerobounce import is_email_deliverable

        # Email validation fails closed, so an unusable ZeroBounce account
        # doesn't error — it quietly rejects every lead in a run that has
        # already been paid for. Refuse to start instead. The dataset stays on
        # the run, so the import can be retried once credits are topped up.
        ok, reason = zerobounce.usable()
        if not ok:
            logger.error('Import %s stopped before it started: %s', run_pk, reason)
            _fail_import(run_pk, job_pk, reason)
            return

        # The actor ignores the industry filter, so it is applied here instead.
        # Leads are billed on fetch either way — this only decides what gets
        # imported. See CLAUDE.md for why the filter isn't sent to the actor.
        industries = wanted_industries(run.search)

        # Optional per-search cap: stop importing once we hit this number,
        # regardless of how many rows Apify returned. Lets the user keep
        # daily send volume low even when Apify's floor is 1000.
        import_cap = run.search.import_cap if run.search else None

        found    = 0   # total rows seen in the Apify dataset
        filtered = 0   # skipped (cap / dedup / no-name / industry / ZeroBounce reject)
        imported = 0   # contacts actually created
        invalid_emails   = 0  # subset of `filtered` rejected by ZeroBounce
        wrong_industry   = 0  # subset of `filtered` outside the chosen industries
        unverifiable     = 0  # consecutive leads ZeroBounce couldn't answer for

        for page in _fetch_dataset_pages(dataset_id, token):
            for item in page:
                found += 1

                kwargs, name, email, company = _parse_item_to_contact_kwargs(item, workspace)
                if not has_phone(kwargs.get('phone')):
                    filtered += 1
                    continue
                if not name:
                    filtered += 1
                    continue

                # The actor delivers operational messages as fake rows — keep
                # them out of Contact.
                if not is_lead_record(item):
                    logger.warning('Skipping non-lead record in dataset %s: %r',
                                   dataset_id, name[:150])
                    filtered += 1
                    continue

                if not matches_industry(item, industries):
                    filtered += 1
                    wrong_industry += 1
                    continue

                if email and email in existing_emails:
                    if run.contact_list_id:
                        run.contact_list.contacts.add(existing_contacts[email])
                    filtered += 1
                    continue
                if not email:
                    existing_contact = Contact.objects.filter(
                        workspace=workspace, name=name, company=company,
                    ).first()
                    if existing_contact:
                        if run.contact_list_id:
                            run.contact_list.contacts.add(existing_contact)
                        filtered += 1
                        continue

                # The cap limits new contacts, not list membership for contacts
                # already in this workspace. Resolve duplicates before skipping.
                if import_cap is not None and imported >= import_cap:
                    filtered += 1
                    continue

                # ZeroBounce check — drop leads with un-deliverable emails
                # before they touch the DB or the outreach queue.
                if email:
                    deliverable, zb_status = is_email_deliverable(email)

                    # Credits can run out mid-import, at which point every
                    # remaining lead comes back unanswerable and would be
                    # thrown away. A run of these means the service is down or
                    # exhausted, not that the leads are bad — stop and keep
                    # what's left of the dataset for a retry.
                    if zb_status in _UNVERIFIABLE_STATUSES:
                        unverifiable += 1
                        if unverifiable >= _UNVERIFIABLE_LIMIT:
                            msg = (
                                f'Email validation stopped answering after {imported} '
                                f'leads — {unverifiable} in a row came back "{zb_status}". '
                                f'The import was stopped so the rest of the leads are not '
                                f'discarded. Check your ZeroBounce credits and re-import.'
                            )
                            logger.error('Import %s aborted: %s', run_pk, msg)
                            _fail_import(run_pk, job_pk, msg,
                                         found=found, filtered=filtered, imported=imported)
                            return
                    else:
                        unverifiable = 0

                    if not deliverable:
                        filtered += 1
                        invalid_emails += 1
                        logger.info('ZeroBounce skip: %s (%s)', email, zb_status)
                        continue

                kwargs['stage'] = 'hopper'
                if assigned_campaign:
                    kwargs['assigned_campaign'] = assigned_campaign

                contact = Contact.objects.create(**kwargs)
                if run.contact_list_id:
                    run.contact_list.contacts.add(contact)
                if email:
                    existing_emails.add(email)
                    existing_contacts[email] = contact.pk
                imported += 1

                if (imported + filtered) % _PROGRESS_INTERVAL == 0:
                    TaskJob.objects.filter(pk=job_pk).update(
                        leads_imported=imported,
                        leads_filtered=filtered,
                        leads_total=found,
                    )

        if invalid_emails:
            logger.info('ZeroBounce rejected %s emails for run %s', invalid_emails, run_pk)
        if wrong_industry:
            logger.info('Run %s: skipped %s leads outside the requested industries %s',
                        run_pk, wrong_industry, industries)

        # No emails go out here. The leads sit in the hopper until someone
        # presses "Start Sequence", so the job is finished once they're written.
        now = timezone.now()
        TaskJob.objects.filter(pk=job_pk).update(
            leads_total=found,
            leads_filtered=filtered,
            leads_imported=imported,
            emails_total=0,
            status='succeeded',
            phase='',
            completed_at=now,
        )
        run.leads_total    = found
        run.leads_filtered = filtered
        run.leads_imported = imported
        run.status         = 'SUCCEEDED'
        run.completed_at   = now
        run.save(update_fields=['leads_total', 'leads_filtered', 'leads_imported',
                                'status', 'completed_at'])
        logger.info('Run %s: %s contacts queued in the hopper for workspace %s',
                    run_pk, imported, workspace.pk)

    except Exception as exc:
        logger.exception('run_apify_import failed for run %s', run_pk)
        now = timezone.now()
        TaskJob.objects.filter(pk=job_pk).update(
            status='failed',
            error_message=str(exc)[:500],
            completed_at=now,
        )
        ApifyRun.objects.filter(pk=run_pk).update(
            status='FAILED',
            error_message=str(exc)[:500],
            completed_at=now,
        )


def run_prospeo_import(job_pk, form, count, person_ids=None, campaign_pk=None, list_pk=None):
    """
    Find `count` Prospeo leads (or the given `person_ids`), reveal their
    verified mobiles and emails, validate email with ZeroBounce, and create them in the hopper.

    Like every import, nothing is sent here — leads wait in the hopper until
    someone presses "Start Sequence".

    Search pages cost 1 Prospeo credit each and verified mobile reveals 10 credits each,
    so people already in the workspace (by prospeo_id) are skipped before
    enrichment. The requested count includes skipped candidates; replacements
    are never fetched to reach a successful-import target.
    """
    import time
    from crm.models import Campaign, Contact, ContactList, HeatSettings, TaskJob
    from crm.services import prospeo, zerobounce
    from crm.services.zerobounce import is_email_deliverable
    from crm.views import _location_to_timezone  # lazy to avoid circular import

    def fail(message, **counts):
        TaskJob.objects.filter(pk=job_pk).update(
            status='failed', phase='', error_message=message[:500],
            completed_at=timezone.now(), **counts,
        )

    try:
        TaskJob.objects.filter(pk=job_pk).update(status='running', phase='importing')

        job       = TaskJob.objects.get(pk=job_pk)
        workspace = job.workspace
        token     = HeatSettings.get_for_workspace(workspace).prospeo_api_key
        campaign  = (Campaign.objects.filter(pk=campaign_pk, workspace=workspace).first()
                     if campaign_pk else None)
        contact_list = (ContactList.objects.filter(pk=list_pk, workspace=workspace).first()
                        if list_pk else None)

        # Validation fails closed: an unusable ZeroBounce account would reject
        # every lead after we've paid Prospeo to reveal it. Refuse to start.
        ok, reason = zerobounce.usable()
        if not ok:
            logger.error('Prospeo import %s stopped before it started: %s', job_pk, reason)
            fail(reason)
            return

        existing_ids = dict(
            Contact.objects.filter(workspace=workspace, prospeo_id__gt='')
            .values_list('prospeo_id', 'pk')
        )
        existing_contacts = {
            email.lower(): pk for email, pk in
            Contact.objects.filter(workspace=workspace, email__gt='').values_list('email', 'pk')
        }

        from itertools import islice
        from crm.services.prospeo_budget import snapshot
        requested = filtered = imported = 0
        result_message = ''

        def candidates():
            """Yield raw candidates so duplicates and invalid rows consume slots too."""
            if person_ids:
                for pid in person_ids:
                    yield pid
                return
            for page in range(1, prospeo.MAX_PAGES + 1):
                if page > 1:
                    time.sleep(1.1)  # Starter plan: 1 search request/second
                results, pagination = prospeo.search(token, form, page, patient=True)
                for r in results:
                    pid = (r.get('person') or {}).get('person_id')
                    yield pid
                if not results or page >= int(pagination.get('total_page') or 0):
                    return

        unverifiable = 0                      # consecutive ZeroBounce non-answers

        class _Stop(Exception):
            pass

        def process(batch_ids):
            nonlocal requested, filtered, imported, unverifiable
            pending_error = None
            try:
                matches, sent = prospeo.bulk_enrich(token, batch_ids)
            except prospeo.ProspeoError as exc:
                matches = getattr(exc, 'partial_matches', [])
                sent = getattr(exc, 'partial_requested', 0)
                pending_error = exc
            requested += sent
            filtered  += sent - len(matches)  # no verified email found
            for result in matches:
                kwargs = prospeo.contact_kwargs(result)
                email  = kwargs['email']
                if not kwargs['name'] or not email or not has_phone(kwargs.get('phone')):
                    filtered += 1
                    continue
                if email in existing_contacts:
                    if contact_list:
                        contact_list.contacts.add(existing_contacts[email])
                    filtered += 1
                    continue
                if imported >= count:
                    filtered += 1
                    continue

                deliverable, zb_status = is_email_deliverable(email)
                if zb_status in _UNVERIFIABLE_STATUSES:
                    unverifiable += 1
                    if unverifiable >= _UNVERIFIABLE_LIMIT:
                        raise _Stop(
                            f'Email validation stopped answering after {imported} leads — '
                            f'{unverifiable} in a row came back "{zb_status}". The import was '
                            f'stopped. Check your ZeroBounce credits and run it again.'
                        )
                else:
                    unverifiable = 0
                if not deliverable:
                    filtered += 1
                    logger.info('ZeroBounce skip: %s (%s)', email, zb_status)
                    continue

                kwargs.update(
                    workspace = workspace,
                    stage     = 'hopper',
                    timezone  = _location_to_timezone(kwargs['location']),
                )
                if campaign:
                    kwargs['assigned_campaign'] = campaign
                contact = Contact.objects.create(**kwargs)
                if contact_list:
                    contact_list.contacts.add(contact)
                existing_contacts[email] = contact.pk
                existing_ids[kwargs['prospeo_id']] = contact.pk
                imported += 1
            TaskJob.objects.filter(pk=job_pk).update(
                leads_total=requested, leads_filtered=filtered, leads_imported=imported,
            )
            if pending_error:
                raise pending_error

        def flush(batch_ids):
            # Refresh before every batch; another worker may share this key.
            while batch_ids:
                remaining = snapshot(token)['remaining']
                if remaining == 0:
                    raise prospeo.ProspeoError('Daily Prospeo allowance reached. No replacement contacts were requested.', 'DAILY_LIMIT')
                # Learn the actual allowance with one record when no current
                # header is available, rather than assuming the plan is unused.
                size = min(len(batch_ids), prospeo.ENRICH_BATCH, remaining if remaining is not None else 1)
                process(batch_ids[:size])
                del batch_ids[:size]

        batch = []
        try:
            seen_ids = set()
            for pid in islice(candidates(), count):
                if not pid or pid in existing_ids or pid in seen_ids:
                    requested += 1
                    filtered += 1
                    if contact_list and pid in existing_ids:
                        contact_list.contacts.add(existing_ids[pid])
                    continue
                seen_ids.add(pid)
                batch.append(pid)
                if len(batch) >= prospeo.ENRICH_BATCH:
                    flush(batch)
                    batch = []
            if batch:
                flush(batch)
        except prospeo.ProspeoError as exc:
            if exc.code != 'DAILY_LIMIT':
                fail(str(exc), leads_total=requested, leads_filtered=filtered, leads_imported=imported)
                return
            result_message = str(exc)
        except _Stop as stop:
            logger.error('Prospeo import %s aborted: %s', job_pk, stop)
            fail(str(stop), leads_total=requested, leads_filtered=requested - imported, leads_imported=imported)
            return

        TaskJob.objects.filter(pk=job_pk).update(
            leads_total=requested,
            leads_filtered=filtered,
            leads_imported=imported,
            emails_total=0,
            status='succeeded',
            result_message=result_message,
            phase='',
            completed_at=timezone.now(),
        )
        logger.info('Prospeo import %s: %s contacts queued in the hopper for workspace %s',
                    job_pk, imported, workspace.pk)

    except Exception as exc:
        logger.exception('run_prospeo_import failed for job %s', job_pk)
        fail(str(exc))


def recalculate_heat(workspace_pk):
    """
    Recompute auto heat for every non-overridden contact and company in a
    workspace after its scoring settings change. Runs in a thread because a
    large workspace takes longer than gunicorn's request timeout; only rows
    whose heat actually changed are written, in batches.
    """
    from crm.models import Company, Contact, HeatSettings, Workspace, auto_heat

    try:
        workspace = Workspace.objects.get(pk=workspace_pk)
        cfg = HeatSettings.get_for_workspace(workspace)
        for model in (Contact, Company):
            changed = []
            for obj in model.objects.filter(workspace=workspace, heat_override=False).iterator():
                heat = auto_heat(obj, cfg)
                if heat != obj.heat:
                    obj.heat = heat
                    changed.append(obj)
            model.objects.bulk_update(changed, ['heat'], batch_size=500)
            logger.info('Heat recalculated for workspace %s: %s %s rows changed',
                        workspace_pk, len(changed), model.__name__)
    except Exception:
        logger.exception('recalculate_heat failed for workspace %s', workspace_pk)


def run_backup_outreach_task(workspace_pk, user_pk, job_pk):
    """
    Send outreach to contacts from the last Apify import that were missed
    (imported but never received an outbound email).
    """
    from crm.models import TaskJob, Contact, EmailThread, HeatSettings, ApifyRun
    from crm.views import _maybe_send_outreach  # lazy to avoid circular import
    from django.contrib.auth import get_user_model

    try:
        TaskJob.objects.filter(pk=job_pk).update(status='running', phase='emailing')

        User      = get_user_model()
        job       = TaskJob.objects.get(pk=job_pk)
        workspace = job.workspace
        user      = User.objects.get(pk=user_pk)

        last_run = (
            ApifyRun.objects
            .filter(workspace=workspace, status='SUCCEEDED')
            .order_by('-started_at')
            .first()
        )
        if not last_run:
            TaskJob.objects.filter(pk=job_pk).update(
                status='failed',
                error_message='No completed Advanced Search found.',
                completed_at=timezone.now(),
            )
            return

        emailed_ids = set(
            EmailThread.objects
            .filter(contact__workspace=workspace, direction='outbound')
            .values_list('contact_id', flat=True)
        )
        candidates = list(
            Contact.objects.filter(
                workspace=workspace,
                source='apify_advanced_search',
                stage='cold_lead',
                email__gt='',
                created_at__gte=last_run.started_at,
            ).exclude(pk__in=emailed_ids)
        )
        TaskJob.objects.filter(pk=job_pk).update(emails_total=len(candidates))

        cfg  = HeatSettings.get_for_workspace(workspace)
        sent = skipped = 0

        for contact in candidates:
            try:
                ok, _ = _maybe_send_outreach(contact, workspace, user, cfg)
            except Exception as exc:
                logger.warning('Outreach failed for contact %s: %s', contact.pk, exc)
                ok = False
            if ok:
                sent += 1
            else:
                skipped += 1

            if (sent + skipped) % _PROGRESS_INTERVAL == 0:
                TaskJob.objects.filter(pk=job_pk).update(
                    emails_sent=sent, emails_skipped=skipped,
                )

        TaskJob.objects.filter(pk=job_pk).update(
            emails_sent=sent,
            emails_skipped=skipped,
            status='succeeded',
            phase='',
            completed_at=timezone.now(),
        )

    except Exception as exc:
        logger.exception('run_backup_outreach_task failed for job %s', job_pk)
        TaskJob.objects.filter(pk=job_pk).update(
            status='failed',
            error_message=str(exc)[:500],
            completed_at=timezone.now(),
        )


# ── PDF → email variant ───────────────────────────────────────────────────────

def run_pdf_email_import(import_pk):
    """Convert an uploaded PDF into a paused, unreviewed variant on its campaign.

    Paused and pending review on purpose, the same as the designed-email import
    command: a machine reading of a client's artwork is a draft, and nothing that
    hasn't been looked at should be able to walk into the send rotation.
    """
    from django.core.files.base import ContentFile

    from crm.models import EmailImage, EmailVariant, PdfEmailImport
    from crm.services import pdf_email

    try:
        job = PdfEmailImport.objects.select_related('campaign', 'workspace').get(pk=import_pk)
    except PdfEmailImport.DoesNotExist:
        logger.warning('run_pdf_email_import: no import %s', import_pk)
        return

    def fail(message):
        PdfEmailImport.objects.filter(pk=import_pk).update(
            status='failed', error=message[:1000], completed_at=timezone.now(),
        )

    try:
        PdfEmailImport.objects.filter(pk=import_pk).update(status='running')

        with job.pdf.open('rb') as fh:
            pdf_bytes = fh.read()

        pages, text_layer = pdf_email.inspect(pdf_bytes)

        def host(images, default_kind):
            for image in images:
                record = EmailImage.objects.create(
                    workspace=job.workspace,
                    name=f'{job.filename or "email"} — {image["name"]}'[:200],
                )
                record.image.save(image['name'], ContentFile(image['data']), save=True)
                hosted.append({**image, 'kind': image.get('kind') or default_kind,
                               'url': _absolute(record.image.url)})

        hosted = []
        host(pdf_email.extract_images(pdf_bytes), 'extracted')

        # A flattened export is one page-sized picture, so there is nothing to lift:
        # the photos in it exist only as pixels. Cut each one out of a render so the
        # email gets its hero, product shots and logo as separate images between live
        # text. Hosting the whole page is the last resort — it gives the converter a
        # screenshot or nothing, and it usually chose nothing.
        if not hosted:
            host(pdf_email.extract_regions(pdf_bytes), 'region')
        if not hosted:
            host(pdf_email.render_pages(pdf_bytes), 'page_render')

        PdfEmailImport.objects.filter(pk=import_pk).update(
            pages=pages, images_found=len(hosted),
        )

        result = pdf_email.convert(
            pdf_bytes,
            text_layer=text_layer,
            images=hosted,
            links=pdf_email.extract_links(pdf_bytes),
            merge_tags=_merge_tags(),
        )

        label   = _variant_label(job)
        variant = EmailVariant.objects.create(
            workspace    = job.workspace,
            campaign     = job.campaign,
            label        = label,
            subject_line = result['subject'][:500],
            body         = result['text'],
            body_html    = result['html'],
            preheader    = result['preheader'][:255],
            status       = 'paused',
        )

        PdfEmailImport.objects.filter(pk=import_pk).update(
            status='done', variant=variant, error=result['notes'][:1000],
            completed_at=timezone.now(),
        )

    except pdf_email.ConversionError as exc:
        logger.warning('run_pdf_email_import %s: %s', import_pk, exc)
        fail(str(exc))
    except Exception as exc:
        logger.exception('run_pdf_email_import failed for %s', import_pk)
        fail(f'The conversion hit an unexpected error: {exc}')


def run_html_email_import(import_pk):
    """Turn an uploaded HTML mockup into a paused, unreviewed variant.

    Shares PdfEmailImport with the PDF path, so the upload box, the polling and
    the stale-job cleanup are the same for both. Embedded images are hosted first:
    a mockup's pictures travel as data: URIs, which inboxes refuse to show.
    """
    from django.core.files.base import ContentFile

    from crm.models import EmailImage, EmailVariant, PdfEmailImport
    from crm.services import html_email, pdf_email

    try:
        job = PdfEmailImport.objects.select_related('campaign', 'workspace').get(pk=import_pk)
    except PdfEmailImport.DoesNotExist:
        logger.warning('run_html_email_import: no import %s', import_pk)
        return

    def fail(message):
        PdfEmailImport.objects.filter(pk=import_pk).update(
            status='failed', error=message[:1000], completed_at=timezone.now(),
        )

    try:
        PdfEmailImport.objects.filter(pk=import_pk).update(status='running')

        with job.pdf.open('rb') as fh:
            html = html_email.decode(fh.read())

        html, images = html_email.lift_images(html)
        urls = []
        for image in images:
            record = EmailImage.objects.create(
                workspace=job.workspace,
                name=f'{job.filename or "email"} — {image["name"]}'[:200],
            )
            record.image.save(image['name'], ContentFile(image['data']), save=True)
            urls.append(_absolute(record.image.url))
        html = html_email.place_images(html, urls)

        PdfEmailImport.objects.filter(pk=import_pk).update(pages=1, images_found=len(urls))

        result = html_email.convert(html)

        variant = EmailVariant.objects.create(
            workspace    = job.workspace,
            campaign     = job.campaign,
            label        = _variant_label(job),
            subject_line = result['subject'][:500],
            body         = result['text'],
            body_html    = result['html'],
            preheader    = result['preheader'][:255],
            status       = 'paused',
        )

        PdfEmailImport.objects.filter(pk=import_pk).update(
            status='done', variant=variant, error=result['notes'][:1000],
            completed_at=timezone.now(),
        )

    except pdf_email.ConversionError as exc:
        logger.warning('run_html_email_import %s: %s', import_pk, exc)
        fail(str(exc))
    except Exception as exc:
        logger.exception('run_html_email_import failed for %s', import_pk)
        fail(f'The conversion hit an unexpected error: {exc}')


# ── Manual spreadsheet load ───────────────────────────────────────────────────

def run_manual_import(import_pk, *, rows_override=None):
    """
    Turn an uploaded spreadsheet into hopper leads under a chosen mapping.

    Deliberately the same shape as the Apify import: same deduplication, same
    fail-closed ZeroBounce rule, same landing place. A list somebody assembled by
    hand is if anything more likely to be stale than a freshly scraped one, and a
    second route into the hopper with looser rules would be a way to undo the
    ramp by uploading a file.

    What the upload does control is position. `queue_mode='skip'` sets the
    priority the hopper drain orders by and starts the sequence, so those leads
    go out in the next send instead of behind whatever is already waiting. It
    does not raise the daily cap or send anything itself.
    """
    from crm.models import Contact, ManualImport
    from crm.services import tabular, zerobounce
    from crm.services.zerobounce import is_email_deliverable

    try:
        record = ManualImport.objects.select_related(
            'workspace', 'campaign', 'contact_list',
        ).get(pk=import_pk)
    except ManualImport.DoesNotExist:
        logger.warning('run_manual_import: no import %s', import_pk)
        return

    def fail(message):
        ManualImport.objects.filter(pk=import_pk).update(
            status='failed', error=message[:1000], completed_at=timezone.now(),
        )

    workspace = record.workspace
    mapping   = record.mapping or {}

    try:
        ManualImport.objects.filter(pk=import_pk).update(status='importing')

        # The same pre-flight the scraped import runs, and the reason nothing
        # below needs to ask whether validation is available: past here there is
        # a key and credits behind it. An exhausted account answers every address
        # with "unknown", which fails closed and would discard the whole file.
        ok, reason = zerobounce.usable()
        if not ok:
            fail(reason)
            return

        if rows_override is None:
            with record.upload.open('rb') as fh:
                rows = tabular.read(fh)
        else:
            rows = rows_override
        _, _, total = tabular.describe(rows, has_header=record.has_header)
        body = rows[1:] if record.has_header else rows

        ManualImport.objects.filter(pk=import_pk).update(rows_total=total)

        existing_contacts = {
            email.lower(): pk for email, pk in
            Contact.objects
            .filter(workspace=workspace, email__gt='')
            .values_list('email', 'pk')
        }
        existing_emails = set(existing_contacts)

        skip_queue = record.queue_mode == 'skip'
        now        = timezone.now()

        seen = imported = dupes = bad_email = no_name = no_phone = 0
        unverifiable = 0

        def publish_progress():
            ManualImport.objects.filter(pk=import_pk).update(
                rows_seen=seen, imported=imported, skipped_dupe=dupes,
                skipped_email=bad_email, skipped_no_name=no_name, skipped_phone=no_phone,
            )

        for row in body:
            seen += 1
            fields = tabular.apply_mapping(row, mapping)
            if not has_phone((fields.get('phone') or '')[:50]):
                no_phone += 1
                publish_progress()
                continue

            name  = (fields.get('name') or '').strip()
            email = (fields.get('email') or '').strip().lower()
            if not name:
                no_name += 1
                publish_progress()
                continue

            company = (fields.get('company') or '').strip()
            if not email or len(email) > 254:
                bad_email += 1
                publish_progress()
                continue
            if email in existing_emails:
                if record.contact_list_id:
                    record.contact_list.contacts.add(existing_contacts[email])
                dupes += 1
                publish_progress()
                continue

            deliverable, zb_status = is_email_deliverable(email)

            if zb_status in _UNVERIFIABLE_STATUSES:
                unverifiable += 1
                if unverifiable >= _UNVERIFIABLE_LIMIT:
                    fail(
                        f'Email validation stopped answering after {imported} '
                        f'rows — {unverifiable} in a row came back "{zb_status}". '
                        f'The import was stopped so the rest of the file is not '
                        f'discarded. Check your ZeroBounce credits and upload again.'
                    )
                    return
            else:
                unverifiable = 0

            if not deliverable:
                bad_email += 1
                publish_progress()
                continue

            contact = Contact.objects.create(
                workspace         = workspace,
                name              = name[:200],
                email             = email[:254],
                phone             = (fields.get('phone') or '')[:50],
                company           = company[:200],
                company_domain    = (fields.get('company_domain') or '')[:200],
                role              = (fields.get('role') or '')[:200],
                location          = (fields.get('location') or '')[:200],
                industry          = (fields.get('industry') or '')[:200],
                linkedin          = (fields.get('linkedin') or '')[:200],
                relationship_owner= (fields.get('relationship_owner') or '')[:200],
                notes             = fields.get('notes') or '',
                source            = 'manual_upload',
                import_name       = record.import_name,
                stage             = 'hopper',
                assigned_campaign = record.campaign,
                skip_default_campaign = record.campaign is None,
                sequence_started  = skip_queue,
                sequence_started_at = now if skip_queue else None,
                queue_priority    = 1 if skip_queue else 0,
            )
            if record.contact_list_id:
                record.contact_list.contacts.add(contact)
            existing_emails.add(email)
            existing_contacts[email] = contact.pk
            imported += 1
            publish_progress()

        ManualImport.objects.filter(pk=import_pk).update(
            status='done', rows_seen=seen, imported=imported, skipped_dupe=dupes,
            skipped_email=bad_email, skipped_no_name=no_name, skipped_phone=no_phone,
            completed_at=timezone.now(),
        )
        logger.info('Manual import %s: %s contacts queued for workspace %s (%s)',
                    import_pk, imported, workspace.pk, record.queue_mode)

    except tabular.UnreadableFile as exc:
        logger.warning('run_manual_import %s: %s', import_pk, exc)
        fail(str(exc))
    except Exception as exc:
        logger.exception('run_manual_import failed for %s', import_pk)
        fail(f'The import hit an unexpected error: {exc}')


def _absolute(url):
    base = (getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    return f'{base}{url}' if url.startswith('/') else url


def _merge_tags():
    # Mirrors the chips on the campaign editor, so the model can only reach for
    # a tag the send path actually substitutes.
    return ['{{name}}', '{{first_name}}', '{{company}}', '{{title}}',
            '{{industry}}', '{{location}}', '{{meeting_link}}', '{{signature}}']


def _variant_label(job):
    """Name the variant after the PDF, keeping labels unique within the campaign."""
    import os as _os

    stem = _os.path.splitext(job.filename or '')[0].strip() or 'Imported email'
    label, n = stem[:100], 2
    while job.campaign.variants.filter(label=label).exists():
        suffix = f' ({n})'
        label  = stem[:100 - len(suffix)] + suffix
        n     += 1
    return label
