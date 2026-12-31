import hashlib
import json
import secrets

from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_http_methods

from .models import NewsletterBroadcast, NewsletterList, NewsletterSubscription
from .newsletter_forms import NewsletterBroadcastForm, NewsletterListForm, SignupForm
from .services import newsletters as service
from .views import TEST_SEND_TAG, _is_admin, workspace_required


@csrf_exempt
@require_http_methods(['POST'])
def subscribe(request, public_id):
    audience = get_object_or_404(NewsletterList, public_id=public_id, active=True)
    authorization = request.headers.get('Authorization', '')
    raw = authorization[7:] if authorization.startswith('Bearer ') else ''
    digest = hashlib.sha256(raw.encode()).hexdigest()
    if not raw or not audience.webhook_key_hash or not secrets.compare_digest(digest, audience.webhook_key_hash):
        return JsonResponse({'error': 'Invalid integration key.'}, status=401)
    if request.content_type != 'application/json':
        return JsonResponse({'error': 'Use application/json.'}, status=415)
    if len(request.body) > 32000:
        return JsonResponse({'error': 'Payload exceeds 32 KB.'}, status=413)
    try:
        payload = json.loads(request.body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return JsonResponse({'error': 'Invalid JSON.'}, status=400)
    if not isinstance(payload, dict) or type(payload.get('newsletter_consent')) is not bool:
        return JsonResponse({'error': 'newsletter_consent must be a JSON boolean.'}, status=400)
    form = SignupForm(payload)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
    try:
        contact, created, subscribed = service.capture_signup(audience, form.cleaned_data, payload['newsletter_consent'])
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)
    return JsonResponse({'ok': True, 'contact_id': contact.pk, 'created': created, 'subscribed': subscribed})


@workspace_required
@require_http_methods(['GET', 'POST'])
def index(request, workspace, membership):
    form = NewsletterListForm(request.POST or None, initial={'active': True})
    error = ''
    if request.method == 'POST':
        if not _is_admin(request, membership):
            return HttpResponse('Admin access required.', status=403)
        if form.is_valid():
            audience = form.save(commit=False)
            audience.workspace = workspace
            try:
                with transaction.atomic():
                    audience.save()
            except IntegrityError:
                error = 'A newsletter list with this name already exists.'
            else:
                return redirect('newsletter_list', pk=audience.pk)
    audiences = NewsletterList.objects.filter(workspace=workspace).annotate(
        subscriber_count=Count('subscriptions', filter=Q(subscriptions__status='active', subscriptions__contact__unsubscribed=False,
                                                       subscriptions__contact__email_bounced=False, subscriptions__contact__complained=False)),
    )
    return render(request, 'crm/newsletters/index.html', {'audiences': audiences, 'form': form, 'error': error})


@workspace_required
@require_http_methods(['GET', 'POST'])
def list_detail(request, pk, workspace, membership):
    audience = get_object_or_404(NewsletterList, pk=pk, workspace=workspace)
    error, integration_key = '', ''
    form = NewsletterListForm(instance=audience)
    if request.method == 'POST':
        if not _is_admin(request, membership):
            return HttpResponse('Admin access required.', status=403)
        action = request.POST.get('action')
        if action == 'rotate_key':
            integration_key = service.rotate_key(audience)
        elif action == 'save_list':
            form = NewsletterListForm(request.POST, instance=audience)
            if form.is_valid():
                try:
                    with transaction.atomic():
                        updated = form.save(commit=False)
                        updated.save(update_fields=['name', 'postal_address', 'active'])
                except IntegrityError:
                    error = 'A newsletter list with this name already exists.'
                else:
                    return redirect('newsletter_list', pk=pk)
        elif action == 'unsubscribe':
            audience.subscriptions.filter(pk=request.POST.get('subscription_id')).update(status='unsubscribed', unsubscribed_at=timezone.now())
            return redirect('newsletter_list', pk=pk)
        elif action == 'create_draft':
            broadcast = NewsletterBroadcast.objects.create(newsletter_list=audience, subject='Untitled newsletter', created_by=request.user)
            return redirect('newsletter_broadcast', pk=broadcast.pk)
        else:
            return HttpResponse('Unknown action.', status=400)
    subscribers = Paginator(audience.subscriptions.select_related('contact'), 50).get_page(request.GET.get('page'))
    response = render(request, 'crm/newsletters/list.html', {
        'audience': audience, 'form': form, 'subscribers': subscribers,
        'broadcasts': audience.broadcasts.all(), 'error': error, 'integration_key': integration_key,
        'endpoint': service.base_url() + reverse('newsletter_subscribe', args=[audience.public_id]),
    })
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@workspace_required
@require_http_methods(['GET', 'POST'])
def broadcast_detail(request, pk, workspace, membership):
    broadcast = get_object_or_404(NewsletterBroadcast.objects.select_related('newsletter_list__workspace'), pk=pk, newsletter_list__workspace=workspace)
    form = NewsletterBroadcastForm(instance=broadcast)
    error, notice = '', ''
    if request.method == 'POST':
        if not _is_admin(request, membership):
            return HttpResponse('Admin access required.', status=403)
        action = request.POST.get('action')
        try:
            if action == 'save':
                with transaction.atomic():
                    locked = NewsletterBroadcast.objects.select_for_update().get(pk=broadcast.pk)
                    if locked.status != 'draft':
                        raise ValueError('A queued newsletter cannot be edited.')
                    form = NewsletterBroadcastForm(request.POST, instance=locked)
                    if form.is_valid():
                        form.save()
                        return redirect('newsletter_broadcast', pk=pk)
            elif action == 'queue':
                if request.POST.get('reviewed') != 'on':
                    raise ValueError('Review the saved draft and confirm before sending.')
                service.queue_broadcast(broadcast)
                transaction.on_commit(lambda: service.start_worker(pk))
                return redirect('newsletter_broadcast', pk=pk)
            elif action == 'test':
                cfg = service.validate_sender(broadcast.newsletter_list)
                if service.suppressed(workspace.pk, request.user.email):
                    raise ValueError('Your email address is suppressed in this workspace.')
                # A preview link never changes a real subscription.
                url = service.base_url() + reverse('newsletter_unsubscribe_test')
                payload = service.message_payload(broadcast, request.user.email, url)
                payload['subject'] = '[TEST] ' + payload['subject']
                payload['custom_variables'] = {'model_type': TEST_SEND_TAG}
                service.send(cfg.resend_api_key, **payload)
                notice = f'Test sent to {request.user.email}.'
            elif action == 'resume' and broadcast.status == 'queued':
                transaction.on_commit(lambda: service.start_worker(pk))
                notice = 'Resuming pending deliveries. Accepted messages and uncertain sends will not be sent again.'
            else:
                raise ValueError('Unknown action.')
        except ValueError as exc:
            error = str(exc)
        except Exception:
            service.logger.exception('Newsletter action failed')
            error = 'The email provider could not complete this request. Check the sender settings and provider logs.'
    return render(request, 'crm/newsletters/broadcast.html', {
        'broadcast': broadcast, 'form': form, 'error': error, 'notice': notice,
        'counts': list(broadcast.deliveries.values('status').annotate(total=Count('pk')).order_by('status')),
        'deliveries': broadcast.deliveries.exclude(status='sent').order_by('pk')[:100],
    })


@workspace_required
@xframe_options_sameorigin
@require_http_methods(['GET'])
def preview(request, pk, workspace, membership):
    broadcast = get_object_or_404(NewsletterBroadcast.objects.select_related('newsletter_list__workspace'), pk=pk, newsletter_list__workspace=workspace)
    payload = service.message_payload(broadcast, request.user.email, '#preview-unsubscribe')
    response = HttpResponse(payload['html'])
    response['Content-Security-Policy'] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"
    response['Cache-Control'] = 'private, no-store'
    return response


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def unsubscribe(request, token):
    subscription = get_object_or_404(NewsletterSubscription.objects.select_related('newsletter_list'), unsubscribe_token=token)
    if request.method == 'POST':
        NewsletterSubscription.objects.filter(pk=subscription.pk, status='active').update(status='unsubscribed', unsubscribed_at=timezone.now())
        subscription.refresh_from_db()
    response = render(request, 'crm/newsletters/unsubscribe.html', {
        'subscription': subscription, 'unsubscribed': subscription.status == 'unsubscribed',
    })
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@require_http_methods(['GET'])
def unsubscribe_test(request):
    return render(request, 'crm/newsletters/unsubscribe.html', {'test': True})
