"""Named search schedules, with calendar-based recurrence in the user's zone."""
import calendar
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from crm.models import Campaign, ContactList, HeatSettings, ProspeoSchedule, TaskJob, Workspace
from . import prospeo
from .prospeo_budget import snapshot


def next_occurrence(schedule, after):
    """Next strictly future slot, skipping missed slots (no catch-up burst).

    Monthly schedules retain the original day, clamping only short months.
    A spring-forward missing time moves forward by the DST gap; fall-back
    uses the first occurrence. Each slot is stored/claimed as a UTC instant.
    """
    if schedule.frequency == 'once':
        return schedule.starts_at if schedule.starts_at > after else None
    zone = ZoneInfo(schedule.timezone_name)
    anchor = schedule.starts_at.astimezone(zone)
    local_after = after.astimezone(zone)
    if schedule.starts_at > after:
        return schedule.starts_at
    if schedule.frequency == 'monthly':
        step = max(0, (local_after.year - anchor.year) * 12 + local_after.month - anchor.month)
    else:
        days = int(schedule.frequency[:-1])
        step = max(0, (local_after.date() - anchor.date()).days // days)
    while True:
        if schedule.frequency == 'monthly':
            month_index = anchor.year * 12 + anchor.month - 1 + step
            year, month0 = divmod(month_index, 12)
            candidate = anchor.replace(year=year, month=month0 + 1,
                                       day=min(anchor.day, calendar.monthrange(year, month0 + 1)[1]), fold=0)
        else:
            candidate = (anchor + timedelta(days=step * days)).replace(fold=0)
        candidate = candidate.astimezone(dt_timezone.utc)
        if candidate > after:
            return candidate
        step += 1


def validate_schedule(workspace, data):
    if not isinstance(data, dict):
        raise ValidationError('Invalid schedule.')
    name = str(data.get('name') or '').strip()
    if not name or len(name) > 200:
        raise ValidationError('Enter a search name of up to 200 characters.')
    frequency = data.get('frequency')
    if frequency not in dict(ProspeoSchedule.FREQUENCIES):
        raise ValidationError('Choose a supported frequency.')
    zone_name = str(data.get('timezone') or '')
    try:
        zone = ZoneInfo(zone_name)
        local = datetime.fromisoformat(str(data.get('starts_at') or ''))
        if local.tzinfo is not None:
            raise ValueError()
        start = local.replace(tzinfo=zone, fold=0)
        if start.astimezone(dt_timezone.utc).astimezone(zone).replace(tzinfo=None) != local:
            raise ValidationError('That local time does not exist because of daylight saving. Choose another time.')
    except (ValueError, ZoneInfoNotFoundError):
        raise ValidationError('Enter a valid date, time, and IANA timezone (for example America/Chicago).')
    if start <= timezone.now():
        raise ValidationError('Choose a future start date and time.')
    count = str(data.get('count') or '')
    if count not in ('max', 'all'):
        try:
            if not 1 <= int(count) <= 4000:
                raise ValueError()
        except (ValueError, TypeError):
            raise ValidationError('Choose Max, ALL, or a quantity from 1 to 4,000.')
    form = data.get('filters') or {}
    if not isinstance(form, dict):
        raise ValidationError('Invalid search filters.')
    try:
        prospeo.build_filters(form)
        form = prospeo.normalize_form(form)
    except (prospeo.ProspeoError, ValueError, TypeError, AttributeError) as exc:
        raise ValidationError(str(exc) if isinstance(exc, prospeo.ProspeoError) else 'Invalid search filters.')
    refs = {}
    for key, model, field in [('campaign_id', Campaign, 'campaign'), ('list_id', ContactList, 'contact_list')]:
        value = data.get(key)
        obj = None
        if value:
            try:
                obj = model.objects.filter(pk=int(value), workspace=workspace).first()
            except (TypeError, ValueError):
                pass
            if obj is None:
                raise ValidationError(f'The selected {field.replace("_", " ")} is not available in this workspace.')
        refs[field] = obj
    return dict(name=name, filters=form, import_count=count, frequency=frequency,
                timezone_name=zone_name, starts_at=start, next_run_at=start, **refs)


def schedule_rows(workspace):
    rows = []
    for schedule in ProspeoSchedule.objects.filter(workspace=workspace).select_related('last_job'):
        job = schedule.last_job
        result = schedule.last_result
        if job:
            result = f'{job.get_status_display()}: {job.leads_imported} imported, {job.leads_filtered} skipped.'
            if job.error_message or job.result_message:
                result += ' ' + (job.error_message or job.result_message)
        rows.append({
            'id': schedule.pk, 'name': schedule.name, 'filters': schedule.filters,
            'count': schedule.import_count, 'frequency': schedule.get_frequency_display(),
            'timezone': schedule.timezone_name, 'enabled': schedule.enabled,
            'next_run_at': schedule.next_run_at.isoformat() if schedule.enabled and schedule.next_run_at else None,
            'last_run_at': schedule.last_run_at.isoformat() if schedule.last_run_at else None,
            'last_result': result,
        })
    return rows


def run_due_schedule(schedule_pk, now=None):
    """Claim once before executing. Parallel runners cannot claim the same slot."""
    from crm.tasks import run_prospeo_import
    now = now or timezone.now()
    with transaction.atomic():
        schedule = ProspeoSchedule.objects.select_for_update().filter(pk=schedule_pk).first()
        if not schedule or not schedule.enabled or not schedule.next_run_at or schedule.next_run_at > now:
            return False
        workspace = Workspace.objects.select_for_update().get(pk=schedule.workspace_id)
        # Busy workspaces retry on the next scheduler tick, without advancing.
        if TaskJob.objects.filter(workspace=workspace, task_type='prospeo_import',
                                  status__in=['pending', 'running']).exists():
            return False
        token = HeatSettings.get_for_workspace(workspace).prospeo_api_key
        schedule.next_run_at = next_occurrence(schedule, now)
        schedule.enabled = schedule.next_run_at is not None
        schedule.last_run_at = now
        schedule.last_job = None
        schedule.last_result = ''
        try:
            if not token:
                raise prospeo.ProspeoError('No Prospeo key configured.', 'NO_KEY')
            from crm.authflow import is_master
            if not schedule.created_by_id or not schedule.created_by.is_active or not (
                is_master(schedule.created_by.email) or workspace.memberships.filter(user_id=schedule.created_by_id).exists()
            ):
                schedule.enabled = False
                schedule.next_run_at = None
                raise prospeo.ProspeoError('Schedule owner no longer has workspace access.', 'NO_ACCESS')
            if schedule.import_count == 'max':
                count = prospeo.availability(token)['max_contacts']
            else:
                count = prospeo.MAX_PAGES * prospeo.PER_PAGE if schedule.import_count == 'all' else int(schedule.import_count)
            remaining = snapshot(token)['remaining']
            if remaining is not None:
                count = min(count, remaining)
            if not count:
                raise prospeo.ProspeoError('Skipped: no Prospeo allowance or credits available.', 'DAILY_LIMIT')
            job = TaskJob.objects.create(workspace=workspace, task_type='prospeo_import', requested_limit=count)
            schedule.last_job = job
        except prospeo.ProspeoError as exc:
            schedule.last_result = str(exc)[:500]
            schedule.save()
            return False
        schedule.save()
        form, campaign_pk, list_pk = schedule.filters, schedule.campaign_id, schedule.contact_list_id
    # Persistent job/claim first; command executes synchronously, not a web thread.
    run_prospeo_import(job.pk, form, count, campaign_pk=campaign_pk, list_pk=list_pk)
    return True
