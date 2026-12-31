import json

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .models import HeatSettings, ProspeoSchedule
from .services.prospeo_schedules import next_occurrence, schedule_rows, validate_schedule
from .views import _api_workspace_required


@_api_workspace_required
@require_http_methods(['GET', 'POST'])
def schedules(request, workspace, membership):
    if request.method == 'GET':
        return JsonResponse({'schedules': schedule_rows(workspace)})
    if not HeatSettings.get_for_workspace(workspace).prospeo_api_key:
        return JsonResponse({'error': 'Configure a Prospeo key before scheduling imports.'}, status=400)
    try:
        data = json.loads(request.body or '{}')
        fields = validate_schedule(workspace, data)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid schedule request.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    schedule = ProspeoSchedule.objects.create(workspace=workspace, created_by=request.user, **fields)
    return JsonResponse({'ok': True, 'id': schedule.pk, 'schedules': schedule_rows(workspace)}, status=201)


@_api_workspace_required
@require_POST
def schedule_action(request, pk, action, workspace, membership):
    with transaction.atomic():
        schedule = ProspeoSchedule.objects.select_for_update().filter(pk=pk, workspace=workspace).first()
        if schedule is None:
            return JsonResponse({'error': 'Schedule not found.'}, status=404)
        if action == 'delete':
            schedule.delete()
        elif action == 'toggle':
            try:
                enabled = json.loads(request.body or '{}')['enabled']
            except (ValueError, TypeError, KeyError):
                return JsonResponse({'error': 'Specify enabled as true or false.'}, status=400)
            if not isinstance(enabled, bool):
                return JsonResponse({'error': 'Specify enabled as true or false.'}, status=400)
            if enabled and not schedule.enabled:
                schedule.next_run_at = next_occurrence(schedule, timezone.now())
                if schedule.next_run_at is None:
                    return JsonResponse({'error': 'This one-time schedule has passed. Save a new future schedule.'}, status=400)
            schedule.enabled = enabled
            schedule.save(update_fields=['enabled', 'next_run_at'])
        else:
            return JsonResponse({'error': 'Unknown schedule action.'}, status=400)
    return JsonResponse({'ok': True, 'schedules': schedule_rows(workspace)})
