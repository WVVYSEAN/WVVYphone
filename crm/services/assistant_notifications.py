"""Evidence-based suggestions, bounded digests and duplicate suppression."""
import logging
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from crm.models import (AssistantNotification, AssistantPreference, ProspeoSchedule,
                        TaskJob, HeatSettings, Campaign, EmailVariant, VariantSend)
from .assistant_tools import access
from .prospeo_budget import snapshot

logger=logging.getLogger(__name__)


def prepare_suggestion(pref,campaign,reason):
    """At most one durable, tightly scoped draft request per campaign per week."""
    from crm.models import AssistantThread, AssistantRun, Workspace
    if not pref.draft_suggestions: return
    with transaction.atomic():
        Workspace.objects.select_for_update().get(pk=pref.workspace_id)
        if AssistantRun.objects.filter(thread__workspace=pref.workspace,origin='proactive',
                context__campaign_id=campaign.pk,created_at__gte=timezone.now()-timedelta(days=7)).exists(): return
        if AssistantRun.objects.filter(thread__workspace=pref.workspace,origin='proactive',
                created_at__gte=timezone.now()-timedelta(days=1)).count()>=3: return
        thread=AssistantThread.objects.create(workspace=pref.workspace,user=pref.user,title='Suggestion: '+campaign.name[:100])
        AssistantRun.objects.create(thread=thread,origin='proactive',context={'campaign_id':campaign.pk},
            prompt=f'Prepare one paused email draft for campaign #{campaign.pk}. Reason: {reason}. '
            'Read its existing emails and current workspace memory. Preserve approved business claims; '
            'do not invent proof, prices or offers. If there is insufficient business context, explain what is missing instead. '
            'You may only create one paused variant in this campaign. Never activate or send. '
            'Return a concise explanation of the suggestion and a relative campaign link.')
        AssistantNotification.objects.get_or_create(workspace=pref.workspace,user=pref.user,
            key='suggestion:'+str(thread.pk),defaults={'text':f'Preparing a paused draft suggestion for {campaign.name}.',
            'link':'/?assistant_thread='+str(thread.pk)})


def collect(pref):
    workspace=pref.workspace
    def add(key,text,link):
        AssistantNotification.objects.get_or_create(workspace=workspace,user=pref.user,key=key,
            defaults={'text':text,'link':link})
    cutoff=timezone.now()-timedelta(days=7)
    for job in TaskJob.objects.filter(workspace=workspace,status='failed',created_at__gte=cutoff).order_by('-created_at')[:10]:
        add(f'job:{job.pk}',f'An import or task failed after importing {job.leads_imported} contacts. Review its result before retrying.','/leads/search/')
    for schedule in ProspeoSchedule.objects.filter(workspace=workspace,last_run_at__gte=cutoff).exclude(last_result='').order_by('-last_run_at')[:10]:
        add(f'schedule:{schedule.pk}:{schedule.last_run_at.isoformat()}',f'Scheduled search “{schedule.name}” needs attention: {schedule.last_result[:250]}','/leads/schedule/')
    cfg=HeatSettings.objects.filter(workspace=workspace).first()
    if cfg and cfg.prospeo_api_key:
        budget=snapshot(cfg.prospeo_api_key)
        if budget.get('remaining')==0:
            add('budget:'+timezone.localdate().isoformat(),'The last observed Prospeo daily allowance is exhausted. Imports will wait for available allowance.','/leads/search/')
    for campaign in Campaign.objects.filter(workspace=workspace,status='active').order_by('pk')[:30]:
        if not EmailVariant.objects.filter(campaign=campaign,status='active').exists():
            add(f'no-variants:{campaign.pk}:{timezone.localdate().isoformat()}',f'“{campaign.name}” has no active emails. I can help draft and review an email before you activate it.',f'/campaigns/{campaign.pk}/')
            prepare_suggestion(pref,campaign,'This campaign has no active emails.')
        stats=VariantSend.objects.filter(workspace=workspace,variant__campaign=campaign,sent_at__gte=cutoff).aggregate(total=Count('pk'),replies=Count('pk',filter=Q(replied=True)),bounces=Count('pk',filter=Q(bounced=True)),complaints=Count('pk',filter=Q(complained=True)))
        if stats['total']>=100 and (not stats['replies'] or stats['bounces']/stats['total']>=.02 or stats['complaints']):
            add(f'performance:{campaign.pk}:{timezone.localdate().isoformat()}',f'“{campaign.name}” needs a review: {stats["total"]} sends, {stats["replies"]} replies, {stats["bounces"]} bounces, and {stats["complaints"]} complaints in the last seven days. I can help review targeting and draft changes.',f'/campaigns/{campaign.pk}/')
            if not stats['replies'] and not stats['bounces'] and not stats['complaints']:
                prepare_suggestion(pref,campaign,'At least 100 sends and no replies in the last seven days; consider a different opening and clearer question.')
    from crm.models import Contact
    from urllib.parse import urlencode
    segments=(Contact.objects.filter(workspace=workspace,stage='hopper',unsubscribed=False,
              email_bounced=False,complained=False,assigned_campaign__isnull=True).exclude(industry='')
              .values('industry').annotate(total=Count('pk')).filter(total__gte=10).order_by('-total','industry')[:3])
    for segment in segments:
        import hashlib
        key=hashlib.sha256(segment['industry'].encode()).hexdigest()[:20]
        add(f'targeting:{key}:{timezone.localdate().isocalendar()[:2]}',
            f"Targeting opportunity: {segment['total']} queued contacts in {segment['industry']} have no assigned campaign. Review this audience before creating tailored outreach.",
            '/contacts/?'+urlencode({'stage':'hopper','q':segment['industry']}))
    # No model calls needed to notice grounded operational issues.


def digest(pref):
    if not pref.email or not settings.AUTH_RESEND_API_KEY or not settings.OUTBOUND_EMAIL_ENABLED:
        return
    gap=timedelta(hours=1 if pref.email_frequency=='hourly' else 24)
    with transaction.atomic():
        locked=AssistantPreference.objects.select_for_update().get(pk=pref.pk)
        if locked.last_email_at and locked.last_email_at>timezone.now()-gap:
            return
        notes=list(AssistantNotification.objects.select_for_update().filter(workspace=pref.workspace,user=pref.user,email_status='pending',read=False,created_at__gte=timezone.now()-timedelta(days=2)).order_by('created_at')[:10])
        if not notes: return
        # Claim before sending. Unknown delivery must not be automatically replayed.
        ids=[n.pk for n in notes]
        AssistantNotification.objects.filter(pk__in=ids).update(email_status='sending')
        locked.last_email_at=timezone.now()
        locked.save(update_fields=['last_email_at'])
    try:
        access(pref.workspace,pref.user)
        from .resend import send
        text='\n\n'.join(n.text+'\n'+settings.SITE_URL.rstrip('/')+n.link for n in notes)
        text+='\n\nManage assistant email preferences in the assistant pane in WVVYReach.'
        send(settings.AUTH_RESEND_API_KEY,from_addr=settings.AUTH_FROM_EMAIL,to=[pref.user.email],
             subject=f'WVVY assistant — {pref.workspace.name}',text=text)
        AssistantNotification.objects.filter(pk__in=ids).update(email_status='sent')
    except Exception:
        logger.exception('Assistant digest could not confirm delivery for preference %s',pref.pk)
        AssistantNotification.objects.filter(pk__in=ids).update(email_status='uncertain')


def scan():
    for pref in AssistantPreference.objects.filter(proactive=True,user__is_active=True).select_related('workspace','user').iterator():
        try:
            access(pref.workspace,pref.user)
            collect(pref)
            digest(pref)
        except ValueError:
            continue
        except Exception:
            logger.exception('Assistant notification scan failed for preference %s',pref.pk)
