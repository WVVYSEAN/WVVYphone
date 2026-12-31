"""Opt-in lists and durable newsletter delivery, separate from cold outreach."""
import hashlib
import json
import logging
import secrets
import threading
import time

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.text import normalize_newlines

from crm.models import (Contact, ContactLogEntry, HeatSettings, NewsletterBroadcast, NewsletterDelivery,
                        NewsletterList, NewsletterSubscription, Workspace)
from crm.services.locks import exclusive
from crm.services.resend import send

logger = logging.getLogger(__name__)


def rotate_key(newsletter_list):
    raw = secrets.token_urlsafe(32)
    newsletter_list.webhook_key_hash = hashlib.sha256(raw.encode()).hexdigest()
    newsletter_list.save(update_fields=['webhook_key_hash'])
    return raw


def suppressed(workspace_id, email):
    return Contact.objects.filter(workspace_id=workspace_id, email__iexact=email).filter(
        Q(unsubscribed=True) | Q(email_bounced=True) | Q(complained=True),
    ).exists()


@transaction.atomic
def capture_signup(newsletter_list, data, consent):
    # Serialize intake per workspace. Contact.email deliberately isn't unique in
    # this CRM; concurrent form retries must nevertheless reuse the same contact.
    Workspace.objects.select_for_update().get(pk=newsletter_list.workspace_id)
    email = data['email']
    contact = Contact.objects.filter(workspace_id=newsletter_list.workspace_id, email__iexact=email).order_by('pk').first()
    created = contact is None
    if created:
        name = (data['name'] or ' '.join(filter(None, [data['first_name'], data['last_name']])) or email)[:200]
        contact = Contact.objects.create(
            workspace_id=newsletter_list.workspace_id, email=email, name=name,
            source='inbound', stage='parked', ai_managed=False,
            sequence_stopped=True, drip_sequence_stopped=True,
            **{key: data[key] for key in ('phone', 'company', 'role', 'linkedin', 'location', 'industry')},
        )
    # Keep the complete validated form on the contact timeline, including custom
    # fields and submissions without newsletter consent. Exact replays add no log.
    summary = f'Website form: {newsletter_list.name}\n' + json.dumps(
        {**data, 'newsletter_consent': consent}, sort_keys=True, ensure_ascii=False, indent=2,
    )
    ContactLogEntry.objects.get_or_create(
        workspace_id=newsletter_list.workspace_id, contact=contact, entry_type='other',
        summary=summary, defaults={'occurred_at': timezone.now()},
    )
    subscription = None
    if consent:
        if not data['consent_text']:
            raise ValueError('consent_text is required when newsletter_consent is true.')
        blocked = suppressed(newsletter_list.workspace_id, email)
        subscription, _ = NewsletterSubscription.objects.get_or_create(
            newsletter_list=newsletter_list, email=email,
            defaults={'contact': contact, 'consent_at': timezone.now(),
                      'consent_text': data['consent_text'], 'metadata': data['metadata'],
                      'status': 'unsubscribed' if blocked else 'active'},
        )
        # Replays never undo a previous unsubscribe or rewrite its consent record.
    return contact, created, bool(subscription and subscription.status == 'active' and not suppressed(newsletter_list.workspace_id, email))


def base_url():
    return (getattr(settings, 'BASE_URL', '') or settings.SITE_URL).rstrip('/')


def message_payload(broadcast, email, unsubscribe_url, cfg=None):
    audience = broadcast.newsletter_list
    cfg = cfg or HeatSettings.get_for_workspace(audience.workspace)
    text = normalize_newlines(broadcast.body)
    footer = f'\n\n{audience.name}\n{audience.postal_address}\nUnsubscribe: {unsubscribe_url}'
    html = '<html><body><div style="max-width:600px;margin:auto;font:16px/1.6 Arial,sans-serif">'
    html += str(escape(text)).replace('\n', '<br>')
    html += f'<hr><p style="font-size:12px">{escape(audience.name)}<br>{escape(audience.postal_address)}<br><a href="{escape(unsubscribe_url)}">Unsubscribe</a></p></div></body></html>'
    return {'from_addr': cfg.from_email, 'to': [email], 'subject': broadcast.subject,
            'html': html, 'text': text + footer,
            'headers': {'List-Unsubscribe': f'<{unsubscribe_url}>', 'List-Unsubscribe-Post': 'List-Unsubscribe=One-Click'}}


def validate_sender(audience):
    cfg = HeatSettings.get_for_workspace(audience.workspace)
    if not cfg.resend_api_key or not cfg.from_email:
        raise ValueError('Set a Resend API key and verified From address in workspace Settings first.')
    if not audience.postal_address.strip():
        raise ValueError('Add the sender mailing address to this newsletter list first.')
    if not audience.active:
        raise ValueError('This newsletter list is paused.')
    return cfg


@transaction.atomic
def queue_broadcast(broadcast, *, subscription_ids=None):
    broadcast = NewsletterBroadcast.objects.select_for_update().select_related('newsletter_list__workspace').get(pk=broadcast.pk)
    if broadcast.status != 'draft':
        raise ValueError('This newsletter has already been queued.')
    if not broadcast.subject.strip() or not broadcast.body.strip():
        raise ValueError('Save a subject and message before sending.')
    cfg = validate_sender(broadcast.newsletter_list)
    subscriptions = broadcast.newsletter_list.subscriptions.filter(status='active').select_related('contact')
    if subscription_ids is not None:
        subscriptions = subscriptions.filter(pk__in=subscription_ids)
    count = 0
    for subscription in subscriptions.iterator():
        if suppressed(broadcast.newsletter_list.workspace_id, subscription.email):
            continue
        url = base_url() + reverse('newsletter_unsubscribe', args=[subscription.unsubscribe_token])
        payload = message_payload(broadcast, subscription.email, url, cfg=cfg)
        payload['custom_variables'] = {'model_type': 'newsletter', 'object_id': str(subscription.contact_id), 'broadcast_id': str(broadcast.pk)}
        NewsletterDelivery.objects.create(
            broadcast=broadcast, subscription=subscription, email=subscription.email,
            payload=payload,
        )
        count += 1
    if not count:
        raise ValueError('This list has no eligible subscribers.')
    broadcast.status = 'queued'
    broadcast.queued_at = timezone.now()
    broadcast.save(update_fields=['status', 'queued_at'])
    return count


def process_queue(*, broadcast_id=None, workspace_id=None, limit=500):
    """Persist before sending; an ambiguous request is never blindly retried."""
    processed = 0
    with exclusive('crm.newsletters.send') as acquired:
        if not acquired:
            return 0
        broadcasts = NewsletterBroadcast.objects.filter(status='queued').select_related('newsletter_list__workspace')
        if broadcast_id:
            broadcasts = broadcasts.filter(pk=broadcast_id)
        if workspace_id:
            broadcasts = broadcasts.filter(newsletter_list__workspace_id=workspace_id)
        for broadcast in broadcasts.order_by('queued_at'):
            # A previous worker died after claiming these. The provider may have
            # accepted them, so surface them for review rather than double-mail.
            broadcast.deliveries.filter(status='sending').update(status='uncertain', error='Worker interrupted; check the provider before sending again.')
            cfg = HeatSettings.get_for_workspace(broadcast.newsletter_list.workspace)
            for delivery in broadcast.deliveries.filter(status='pending').order_by('pk').iterator():
                if processed >= limit:
                    return processed
                subscription = NewsletterSubscription.objects.filter(pk=delivery.subscription_id).first()
                if (not subscription or subscription.status != 'active' or
                        not NewsletterList.objects.filter(pk=broadcast.newsletter_list_id, active=True).exists() or
                        suppressed(broadcast.newsletter_list.workspace_id, delivery.email)):
                    delivery.status, delivery.error = 'skipped', 'Subscriber opted out, list paused, or address suppressed.'
                    delivery.save(update_fields=['status', 'error'])
                    continue
                if not cfg.resend_api_key:
                    return processed  # Configuration can be restored without losing the queue.
                claimed = NewsletterDelivery.objects.filter(pk=delivery.pk, status='pending').update(status='sending')
                if not claimed:
                    continue
                try:
                    result = send(cfg.resend_api_key, **delivery.payload)
                    delivery.provider_message_id = result['id']
                    delivery.status = 'sent'
                    delivery.sent_at = timezone.now()
                except RuntimeError:
                    logger.exception('Newsletter delivery %s was rejected', delivery.pk)
                    delivery.status = 'failed'
                    delivery.error = 'Provider rejected this send. Check the sender configuration and Resend logs.'
                except Exception:
                    logger.exception('Newsletter delivery %s needs review', delivery.pk)
                    delivery.status = 'uncertain'
                    delivery.error = 'Send did not finish cleanly; check Resend before sending again.'
                delivery.save(update_fields=['status', 'provider_message_id', 'sent_at', 'error'])
                processed += 1
                time.sleep(0.6)  # Stay below the provider's default request rate.
            if not broadcast.deliveries.filter(status='pending').exists():
                broadcast.status = 'sent'
                broadcast.completed_at = timezone.now()
                broadcast.save(update_fields=['status', 'completed_at'])
    return processed


def start_worker(broadcast_id):
    def run():
        close_old_connections()
        try:
            process_queue(broadcast_id=broadcast_id, limit=100000)
        except Exception:
            logger.exception('Newsletter worker stopped; pending deliveries remain in the queue')
        finally:
            close_old_connections()
    threading.Thread(target=run, daemon=True).start()
