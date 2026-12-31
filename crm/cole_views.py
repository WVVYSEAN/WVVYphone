"""Workspace-scoped actions used by Cole's redesigned contact screen."""
import json

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Contact, ContactLogEntry, ContactTask, STAGE_META
from .views import _api_workspace_required


@_api_workspace_required
@require_POST
def contact_stage(request, pk, workspace, membership):
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)
    try:
        data = json.loads(request.body)
        stage = data.get('stage')
    except (ValueError, AttributeError):
        return JsonResponse({'error': 'Choose a valid stage.'}, status=400)
    labels = {key: label for key, label, _ in STAGE_META}
    if not isinstance(stage, str) or stage not in labels:
        return JsonResponse({'error': 'Choose a valid stage.'}, status=400)
    if contact.stage != stage:
        old = contact.get_stage_display()
        contact.stage = stage
        contact.save(update_fields=['stage'])
        ContactLogEntry.objects.create(workspace=workspace, contact=contact,
            created_by=request.user, entry_type='other', occurred_at=timezone.now(),
            summary=f'Stage changed from {old} to {labels[stage]}.')
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def contact_task(request, pk, workspace, membership):
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if data.get('id'):
        if isinstance(data['id'], bool) or not isinstance(data['id'], int):
            return JsonResponse({'error': 'A valid task is required.'}, status=400)
        task = get_object_or_404(ContactTask, pk=data['id'], contact=contact)
        if not isinstance(data.get('done'), bool):
            return JsonResponse({'error': 'A task status is required.'}, status=400)
        task.done = data['done']
        task.save(update_fields=['done'])
    else:
        title = data.get('title', '')
        if not isinstance(title, str) or not title.strip() or len(title) > 300:
            return JsonResponse({'error': 'Enter a task of up to 300 characters.'}, status=400)
        task = ContactTask.objects.create(contact=contact, title=title.strip(), created_by=request.user)
    return JsonResponse({'ok': True, 'task': {'id': task.pk, 'title': task.title, 'done': task.done}})
