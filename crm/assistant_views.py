import json
import uuid
from datetime import timedelta

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .models import (AssistantThread, AssistantRun, AssistantAction, AssistantPreference,
                     AssistantNotification)
from .views import _api_workspace_required
from .services import assistant_memory, assistant_tools
from .services.assistant import ACTIVE


def body(request):
    if len(request.body)>80000: raise ValueError('Request is too large.')
    data=json.loads(request.body or '{}')
    if not isinstance(data,dict): raise ValueError('Expected a JSON object.')
    return data


def thread_for(request,workspace,pk):
    return get_object_or_404(AssistantThread,pk=pk,workspace=workspace,user=request.user)


def serialize_run(run):
    return {'id':str(run.pk),'prompt':run.prompt,'attachment':run.attachment_name,'status':run.status,
            'answer':run.answer,'created_at':run.created_at.isoformat(),
            'actions':[{'id':a.pk,'name':a.arguments.get('action',a.name),'status':a.status,
                        'preview':a.preview,'result':a.result if a.name=='app_action' else {},
                        'can_undo':bool(a.undo),
                        'approved_at':a.approved_at.isoformat() if a.approved_at else None}
                       for a in run.actions.all()]}


@_api_workspace_required
@require_http_methods(['GET','POST'])
def threads(request,workspace,membership):
    if request.method=='POST':
        obj=AssistantThread.objects.create(workspace=workspace,user=request.user)
        return JsonResponse({'id':str(obj.pk)},status=201)
    return JsonResponse({'threads':list(AssistantThread.objects.filter(workspace=workspace,user=request.user).order_by('-updated_at').values('id','title','updated_at')[:40])})


@_api_workspace_required
@require_http_methods(['GET','POST'])
def conversation(request,pk,workspace,membership):
    thread=thread_for(request,workspace,pk)
    if request.method=='GET':
        runs=list(thread.runs.order_by('-created_at').prefetch_related('actions')[:60])
        return JsonResponse({'id':str(thread.pk),'runs':[serialize_run(r) for r in reversed(runs)]})
    try:
        data=body(request)
        prompt=data.get('message','')
        if not isinstance(prompt,str) or not prompt.strip() or len(prompt)>12000:
            raise ValueError('Enter a message of up to 12,000 characters.')
        request_key=uuid.UUID(str(data.get('request_key')))
        page=data.get('page','')
        if not isinstance(page,str) or not page.startswith('/') or page.startswith('//') or len(page)>250:
            page='/'
        attachment_name=str(data.get('attachment_name',''))[:200]
        attachment_text=data.get('attachment_text','')
        if not isinstance(attachment_text,str) or len(attachment_text)>40000:
            raise ValueError('Attachment text exceeds 40,000 characters.')
        attachment=None
        if data.get('attachment_id'):
            from .services.assistant_files import owned
            attachment=owned(workspace,request.user,data['attachment_id'])
            attachment_name,attachment_text=attachment.name,attachment.text
        ids=data.get('selected_contacts',[])
        if not isinstance(ids,list) or len(ids)>100 or not all(type(pk) is int and pk>0 for pk in ids):
            raise ValueError('Select at most 100 contacts.')
        from .models import Contact
        selected=list(Contact.objects.filter(workspace=workspace,pk__in=ids).values('id','name'))
        with transaction.atomic():
            AssistantThread.objects.select_for_update().get(pk=thread.pk)
            prior=thread.runs.filter(request_key=request_key).first()
            if prior: return JsonResponse({'id':str(prior.pk),'status':prior.status})
            if thread.runs.filter(status__in=ACTIVE).exists():
                return JsonResponse({'error':'Finish or stop the current request first.'},status=409)
            if AssistantRun.objects.filter(thread__user=request.user,created_at__gte=timezone.now()-timedelta(hours=1)).count()>=60:
                return JsonResponse({'error':'You have reached the hourly request limit. Try again shortly.'},status=429)
            run=AssistantRun.objects.create(thread=thread,request_key=request_key,prompt=prompt.strip(),page=page,
                attachment=attachment,attachment_name=attachment_name,attachment_text=attachment_text,context={'contacts':selected})
            thread.title=prompt.strip()[:120]
            thread.save()
        AssistantPreference.objects.get_or_create(workspace=workspace,user=request.user)
        return JsonResponse({'id':str(run.pk),'status':run.status},status=202)
    except (ValueError,TypeError) as exc:
        return JsonResponse({'error':str(exc)},status=400)


@_api_workspace_required
@require_POST
def decide(request,pk,workspace,membership):
    try:
        data=body(request)
        choice=data.get('decision')
        if choice not in ('approve','reject'): raise ValueError('Choose approve or reject.')
        with transaction.atomic():
            # Same run lock as cancellation; approvals cannot race a stop request.
            reference=get_object_or_404(AssistantAction,pk=pk,run__thread__workspace=workspace,run__thread__user=request.user)
            run=AssistantRun.objects.select_for_update().get(pk=reference.run_id)
            action=AssistantAction.objects.select_for_update().get(pk=pk)
            if action.status!='pending' or run.status!='awaiting_approval' or run.cancel_requested:
                return JsonResponse({'error':'This approval is no longer pending.'},status=409)
            if action.created_at<timezone.now()-timedelta(hours=24):
                return JsonResponse({'error':'This preview expired. Stop this request and ask for a fresh preview.'},status=409)
            assistant_tools.access(workspace,request.user)
            if choice=='approve':
                current,fingerprint=assistant_tools.preview(workspace,request.user,action.arguments['action'],action.arguments['data'])
                if fingerprint!=action.fingerprint:
                    action.preview,action.fingerprint=current,fingerprint
                    action.save()
                    return JsonResponse({'error':'Affected records changed. Review the refreshed preview before approving.'},status=409)
                action.status='approved'
                action.approved_at=timezone.now()
            else:
                action.status='rejected'
                action.result={'rejected':True,'message':'User declined. Do not attempt an alternative that has the same effect.'}
            action.save()
            run.status='queued'
            run.save(update_fields=['status','updated_at'])
        return JsonResponse({'ok':True})
    except (ValueError,TypeError) as exc:
        return JsonResponse({'error':str(exc)},status=400)


@_api_workspace_required
@require_POST
def stop(request,pk,workspace,membership):
    with transaction.atomic():
        run=get_object_or_404(AssistantRun.objects.select_for_update(),pk=pk,thread__workspace=workspace,thread__user=request.user)
        run.cancel_requested=True
        if run.status in ('queued','awaiting_approval'):
            run.status='cancelled'
            run.answer='Stopped pending work. Already completed actions remain in the activity history.'
            run.actions.filter(status__in=['pending','approved']).update(status='rejected',result={'cancelled':True})
        run.save(update_fields=['cancel_requested','status','answer','updated_at'])
    return JsonResponse({'ok':True})


@_api_workspace_required
@require_POST
def undo(request,pk,workspace,membership):
    try:
        with transaction.atomic():
            original=get_object_or_404(AssistantAction.objects.select_for_update(),pk=pk,run__thread__workspace=workspace,run__thread__user=request.user,status='completed')
            if not original.undo: raise ValueError('This action cannot be undone automatically.')
            thread=AssistantThread.objects.select_for_update().get(pk=original.run.thread_id)
            if thread.runs.filter(status__in=ACTIVE).exists(): raise ValueError('Finish or stop the current request before undoing.')
            _,fingerprint=assistant_tools.preview(workspace,request.user,original.arguments['action'],original.arguments['data'])
            if fingerprint!=original.undo['post_fingerprint']:
                raise ValueError('The record changed since this action. Ask the assistant to review it before undoing.')
            name,args=original.undo['action'],original.undo['arguments']
            preview,fingerprint=assistant_tools.preview(workspace,request.user,name,args)
            if preview['confirmation_required']: raise ValueError('This reversal needs a new approval. Ask the assistant to prepare it.')
            call_id='undo_'+uuid.uuid4().hex
            state=[{'role':'user','content':'Undo the previous edit.'},{'type':'function_call','call_id':call_id,'name':'app_action','arguments':json.dumps({'action':name,'arguments_json':json.dumps(args)})}]
            run=AssistantRun.objects.create(thread=thread,prompt='Undo '+name.replace('_',' '),state=state)
            AssistantAction.objects.create(run=run,call_id=call_id,name='app_action',arguments={'action':name,'data':args},preview=preview,fingerprint=fingerprint,status='approved',approved_at=timezone.now())
            original.undo={};original.save(update_fields=['undo'])
        return JsonResponse({'ok':True,'id':str(run.pk)})
    except ValueError as exc:
        return JsonResponse({'error':str(exc)},status=409)


@_api_workspace_required
@require_http_methods(['GET','POST'])
def memories(request,workspace,membership):
    if request.method=='GET':
        return JsonResponse({'memories':[assistant_memory.serialize(m) for m in assistant_memory.visible(workspace,request.user).order_by('-updated_at')[:200]],
                             'admin':assistant_tools.access(workspace,request.user)})
    try:
        data=body(request)
        admin=assistant_tools.access(workspace,request.user)
        if data.get('operation')=='delete':
            result=assistant_memory.forget(workspace,request.user,admin,data.get('id'))
        else:
            result=assistant_memory.save(workspace,request.user,admin,data,'Edited by user in assistant memory controls')
        return JsonResponse(result)
    except (ValueError,TypeError) as exc:
        return JsonResponse({'error':str(exc)},status=400)


@_api_workspace_required
@require_http_methods(['GET','POST'])
def notifications(request,workspace,membership):
    pref,_=AssistantPreference.objects.get_or_create(workspace=workspace,user=request.user)
    if request.method=='POST':
        try:
            data=body(request)
            for key in ('email','proactive','draft_suggestions'):
                if key in data:
                    if type(data[key]) is not bool: raise ValueError('Notification settings must be true or false.')
                    setattr(pref,key,data[key])
            if 'email_frequency' in data:
                if data['email_frequency'] not in ('hourly','daily'): raise ValueError('Choose hourly or daily.')
                pref.email_frequency=data['email_frequency']
            pref.save()
            if data.get('read_id'):
                AssistantNotification.objects.filter(pk=data['read_id'],workspace=workspace,user=request.user).update(read=True)
        except (ValueError,TypeError) as exc:
            return JsonResponse({'error':str(exc)},status=400)
    return JsonResponse({'preferences':{'email':pref.email,'proactive':pref.proactive,'draft_suggestions':pref.draft_suggestions,'email_frequency':pref.email_frequency},
                         'notifications':list(AssistantNotification.objects.filter(workspace=workspace,user=request.user).order_by('-created_at').values('id','text','link','read','created_at')[:40])})


@_api_workspace_required
@require_POST
def upload(request,workspace,membership):
    from .services.assistant_files import ingest
    try:
        return JsonResponse(ingest(workspace,request.user,request.FILES.get('file')))
    except Exception as exc:
        return JsonResponse({'error':str(exc)[:200] if isinstance(exc,ValueError) else 'Could not read this file. Try a CSV or text export.'},status=400)
