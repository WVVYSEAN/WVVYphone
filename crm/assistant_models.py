"""Durable, workspace-scoped assistant state. No provider credentials live here."""
import uuid

from django.conf import settings
from django.db import models


class AssistantThread(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey('crm.Workspace', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    title = models.CharField(max_length=120, default='New conversation')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class AssistantRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    thread = models.ForeignKey(AssistantThread, on_delete=models.CASCADE, related_name='runs')
    request_key = models.UUIDField(default=uuid.uuid4)
    prompt = models.TextField()
    attachment_name = models.CharField(max_length=200, blank=True)
    attachment_text = models.TextField(blank=True)
    page = models.CharField(max_length=250, blank=True)
    context = models.JSONField(default=dict)
    attachment = models.ForeignKey('AssistantAttachment', null=True, blank=True, on_delete=models.SET_NULL)
    origin = models.CharField(max_length=20, default='user')
    duration_ms = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=24, default='queued', db_index=True)
    answer = models.TextField(blank=True)
    # Replayable provider items (including opaque encrypted reasoning), never exposed by APIs.
    state = models.JSONField(default=list)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    model = models.CharField(max_length=100, blank=True)
    cancel_requested = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['thread', 'request_key'], name='assistant_request_once')]


class AssistantAction(models.Model):
    run = models.ForeignKey(AssistantRun, on_delete=models.CASCADE, related_name='actions')
    call_id = models.CharField(max_length=200)
    name = models.CharField(max_length=100)
    arguments = models.JSONField(default=dict)
    preview = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=24, default='pending')
    result = models.JSONField(default=dict)
    undo = models.JSONField(default=dict)
    approved_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['run', 'call_id'], name='assistant_tool_once')]


class AssistantMemory(models.Model):
    workspace = models.ForeignKey('crm.Workspace', on_delete=models.CASCADE)
    # Null means shared workspace knowledge. Private memories always have an owner.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE, related_name='+')
    key = models.CharField(max_length=120)
    content = models.TextField()
    source = models.CharField(max_length=250)
    authoritative = models.BooleanField(default=False)
    explicit = models.BooleanField(default=True)
    revision = models.PositiveIntegerField(default=1)
    embedding = models.JSONField(default=list)
    embedding_model = models.CharField(max_length=100, blank=True)
    embedding_revision = models.PositiveIntegerField(default=0)
    deleted = models.BooleanField(default=False)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)


class AssistantMemoryRevision(models.Model):
    memory = models.ForeignKey(AssistantMemory, on_delete=models.CASCADE, related_name='revisions')
    revision = models.PositiveIntegerField()
    # Deletion erases historical content too; retain only an audit event.
    content = models.TextField(blank=True)
    event = models.CharField(max_length=20)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)


class AssistantPreference(models.Model):
    workspace = models.ForeignKey('crm.Workspace', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    proactive = models.BooleanField(default=True)
    draft_suggestions = models.BooleanField(default=True)
    email = models.BooleanField(default=True)
    email_frequency = models.CharField(max_length=10, default='daily')
    last_email_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user'], name='assistant_preferences_unique')]


class AssistantNotification(models.Model):
    workspace = models.ForeignKey('crm.Workspace', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.CharField(max_length=180)
    text = models.TextField()
    link = models.CharField(max_length=250, default='/')
    read = models.BooleanField(default=False)
    email_status = models.CharField(max_length=20, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user', 'key'], name='assistant_notification_once')]


class AssistantAttachment(models.Model):
    """Private uploads shared through the database by web and worker containers."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey('crm.Workspace', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=20)
    text = models.TextField(blank=True)
    rows = models.JSONField(default=list)
    image_data = models.TextField(blank=True)
    digest = models.CharField(max_length=64)
    manual_import = models.OneToOneField('crm.ManualImport', null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
