"""Explicit action catalog; models cannot choose URLs, Python, SQL or credentials.

Adapters call the same authenticated views used by the app. Additional policy
here controls approvals; it never substitutes for the views' authorization.
"""
import hashlib
import json
from dataclasses import dataclass, field

from django.apps import apps
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.db import transaction
from django.http import Http404
from django.test import RequestFactory
from django.urls import reverse, resolve

from crm import models
from crm.authflow import is_master
from . import assistant_memory


def access(workspace, user):
    user.refresh_from_db(fields=['is_active','email'])
    if not user.is_active:
        raise ValueError('Your access is no longer active.')
    member = models.WorkspaceMembership.objects.filter(workspace=workspace, user=user).first()
    if not member and not is_master(user.email):
        raise ValueError('You no longer have access to this workspace.')
    return bool(is_master(user.email) or (member and member.role in ('owner', 'admin')))


# Every model read is an explicit field allowlist; never serialize HeatSettings.
RESOURCES = {
    'contacts': ('Contact', 'workspace', 'name email company role stage notes location industry sequence_stopped assigned_campaign_id unsubscribed email_bounced complained', 'name email company'),
    'companies': ('Company', 'workspace', 'company_name website industry hq_location notes sec_cik sec_verified_cik sec_legal_name sec_sync_enabled lei', 'company_name website'),
    'campaigns': ('Campaign', 'workspace', 'name status daily_send_limit send_on is_default', 'name'),
    'variants': ('EmailVariant', 'workspace', 'campaign_id label subject_line body status track step_number delay_days', 'label subject_line'),
    'lists': ('ContactList', 'workspace', 'name', 'name'),
    'templates': ('EmailTemplate', 'workspace', 'name subject body is_default', 'name subject'),
    'drafts': ('AICallLog', 'contact__workspace', 'contact_id draft_subject response status', 'draft_subject'),
    'jobs': ('TaskJob', 'workspace', 'task_type status leads_imported leads_filtered requested_limit error_message result_message', ''),
    'schedules': ('ProspeoSchedule', 'workspace', 'name filters import_count frequency timezone_name starts_at enabled next_run_at last_result', 'name'),
    'searches': ('ProspeoSearch', 'workspace', 'name filters total_count', 'name'),
    'newsletter_lists': ('NewsletterList', 'workspace', 'name postal_address active', 'name'),
    'newsletters': ('NewsletterBroadcast', 'newsletter_list__workspace', 'newsletter_list_id subject body status', 'subject'),
    'opportunities': ('Opportunity', 'workspace', 'company contact estimated_value stage probability notes', 'company contact'),
    'members': ('WorkspaceMembership', 'workspace', 'user_id user__email role', 'user__email'),
    'followups': ('DriftVariantEmail', 'workspace', 'variant_id order delay_days subject_line body', 'subject_line'),
    'drips': ('DripEmail', 'contact__workspace', 'contact_id subject body status sequence_number', 'subject'),
    'contact_logs': ('ContactLogEntry', 'workspace', 'contact_id entry_type occurred_at summary', 'summary'),
    'contact_tasks': ('ContactTask', 'contact__workspace', 'contact_id title done', 'title'),
    'social_scans': ('SocialScan', 'workspace', 'status targets results error', ''),
}


def query(workspace, resource, *, text='', pk=0, offset=0):
    if resource not in RESOURCES:
        raise ValueError('Unknown resource.')
    model, scope, fields, searches = RESOURCES[resource]
    qs = apps.get_model('crm', model).objects.filter(**{scope: workspace})
    if pk:
        qs = qs.filter(pk=pk)
    if text:
        predicate = Q()
        for f in searches.split():
            predicate |= Q(**{f+'__icontains': text[:200]})
        qs = qs.filter(predicate)
    return {'total': qs.count(), 'records': list(qs.order_by('pk').values('id', *fields.split())[offset:offset+30])}


@dataclass
class Action:
    route: str = ''
    fields: str = ''
    required: str = ''
    risk: bool = False
    admin: bool = False
    method: str = 'POST'
    target: str = ''
    target_kw: str = 'pk'
    fixed: dict = field(default_factory=dict)
    description: str = ''
    form: bool = False


CATALOG = {
    'legacy_searches': Action(description='List your existing Apify searches and recent runs.'),
    'legacy_run': Action(fields='legacy_id:int campaign_id:int list_id:int',required='legacy_id',risk=True,description='Run an existing Apify search; uses provider and validation credits.'),
    'legacy_delete': Action(fields='legacy_id:int',required='legacy_id',risk=True,description='Delete an existing Apify search and its schedule.'),
    'legacy_schedule': Action(fields='legacy_id:int enabled:bool',required='legacy_id enabled',risk=True,description='Enable or pause an existing Apify recurring search; enabling authorizes its configured recurring imports.'),
    'legacy_reimport': Action(fields='legacy_id:int',required='legacy_id',risk=True,description='Re-import an existing Apify dataset with deduplication; consumes validation credits.'),
    'search_legal_entities': Action(fields='legal_name:str',required='legal_name',admin=True,description='Search GLEIF legal entities for human review; does not connect a company.'),
    'review_sec_company': Action(target='companies',admin=True,description='Retrieve the official SEC record for the saved CIK, without connecting it.'),
    'connect_legal_entity': Action(fields='lei:str',required='lei',target='companies',risk=True,admin=True,description='Review and connect this company to an exact GLEIF legal entity.'),
    'connect_sec_company': Action(target='companies',risk=True,admin=True,description='Review the official SEC company name/CIK and enable its filing sync.'),
    'sync_sec_company': Action(target='companies',risk=True,admin=True),
    'pause_sec_company': Action(target='companies',admin=True),
    'preview_file_import': Action(fields='attachment_id:str mapping:object has_header:bool import_name:str queue_mode:str campaign_id:int list_id:int',required='attachment_id mapping has_header import_name queue_mode',description='Preview original spreadsheet rows under a proposed column-index mapping. No imports yet.'),
    'import_file': Action(fields='attachment_id:str mapping:object has_header:bool import_name:str queue_mode:str campaign_id:int list_id:int',required='attachment_id mapping has_header import_name queue_mode',risk=True,description='Import the original uploaded spreadsheet after reviewing the mapping. Reuses validation and deduplication; never reconstruct rows from model text.'),
    'search_leads': Action('prospeo_search', 'filters:object page:int', 'filters', description='Preview 25 leads; filters use job_titles, job_titles_exclude, person_locations, company_locations, industries, technologies, seniorities, departments, headcounts, funding (string arrays), experience_min/max.'),
    'lead_availability': Action('prospeo_availability', method='GET', description='Live available credits and daily estimate/observation.'),
    'import_leads': Action('prospeo_import', 'filters:object search_id:int count:quantity campaign_id:int list_id:int person_ids:strings', 'count', risk=True, description='Import to Hopper; count includes skips. Max is resolved before approval to a fixed cap.'),
    'create_schedule': Action('prospeo_schedules', 'name:str filters:object count:quantity frequency:str timezone:str starts_at:str campaign_id:int list_id:int', 'name filters count frequency timezone starts_at', risk=True, description='Recurring import authorization. frequency once,1d,2d,3d,4d,5d,6d,7d,14d,monthly; starts_at local ISO date/time; timezone IANA. Max re-evaluates per run.'),
    'toggle_schedule': Action('prospeo_schedule_action', 'enabled:bool', 'enabled', risk=True, target='schedules', fixed={'action':'toggle'}),
    'delete_schedule': Action('prospeo_schedule_action', risk=True, target='schedules', fixed={'action':'delete'}),
    'rename_search': Action('prospeo_saved_search_rename', 'name:str', 'name', target='searches'),
    'delete_search': Action('prospeo_saved_search_delete', risk=True, target='searches'),
    'create_campaign': Action('api_campaign_create', 'name:str', 'name', description='Create an empty campaign; no recipients or emails yet.'),
    'update_campaign': Action('api_campaign_update', 'name:str status:str auto_winner_enabled:bool auto_winner_min_sends:int auto_winner_min_gap:number daily_send_limit:nullable_int', target='campaigns', risk=True),
    'campaign_metrics': Action('api_campaign_detail', method='GET', target='campaigns'),
    'campaign_activity': Action('api_campaign_activity', method='GET', target='campaigns'),
    'campaign_default': Action('api_campaign_set_default', target='campaigns', risk=True),
    'campaign_send_date': Action('api_campaign_send_date', 'send_on:str', target='campaigns'),
    'dashboard_metrics': Action('api_campaigns_dashboard_stats', method='GET'),
    'owner_metrics': Action('api_owner_view', method='GET'),
    'create_variant': Action('api_variant_create', 'label:str subject_line:str body:str', 'subject_line body', target='campaigns', target_kw='campaign_pk', description='Create a paused draft email. Activation is a separate approval.'),
    'update_variant': Action('api_variant_update', 'label:str subject_line:str body:str track:str step_number:int delay_days:int', target='variants', risk=True),
    'toggle_variant': Action('api_variant_toggle', target='variants', risk=True),
    'variant_metrics': Action('api_variant_metrics', method='GET', target='variants'),
    'review_variant': Action('api_variant_review', 'status:str comment:str', 'status', target='variants'),
    'create_followup': Action('api_drift_variant_create', 'order:int delay_days:int subject_line:str body:str', 'subject_line body', risk=True, target='variants', target_kw='variant_pk'),
    'send_campaign_test': Action('api_campaign_send_test', 'email:str variant_id:int', 'email variant_id', risk=True, target='campaigns', target_kw='campaign_pk'),
    'update_followup': Action('api_drift_variant_update', 'delay_days:int subject_line:str body:str', target='followups', target_kw='drift_pk', risk=True),
    'delete_followup': Action('api_drift_variant_delete', target='followups', target_kw='drift_pk', risk=True),
    'create_contact': Action('create_record', 'name:str email:str company:str role:str linkedin:str location:str industry:str source:str relationship_owner:str notes:str stage:str campaign_id:int', 'name', risk=True, fixed={'model_type':'contact'}, description='Creating a cold lead can send outreach immediately; choose hopper to avoid outreach.'),
    'create_company': Action('create_record', 'company_name:str website:str industry:str size:str funding_stage:str product_category:str hq_location:str notes:str stage:str', 'company_name', fixed={'model_type':'company'}),
    'create_opportunity': Action('create_record', 'company:str contact:str estimated_value:number service_needed:str stage:str probability:int expected_timeline:str notes:str', 'company', fixed={'model_type':'opportunity'}),
    'update_contact': Action('update_record', 'notes:str stage:str heat:str heat_reset:bool', target='contacts', fixed={'model_type':'contact'}),
    'update_company': Action('update_record', 'notes:str stage:str heat:str heat_reset:bool', target='companies', fixed={'model_type':'company'}),
    'contact_notes': Action('contact_save_notes', 'notes:str', 'notes', target='contacts'),
    'contact_task': Action('contact_task', 'id:int title:str done:bool', target='contacts'),
    'contact_log': Action('contact_add_log', 'entry_type:str occurred_at:str summary:str', 'occurred_at summary', target='contacts'),
    'contact_history': Action('get_history', method='GET', target='contacts', fixed={'model_type':'contact'}),
    'company_history': Action('get_history', method='GET', target='companies', fixed={'model_type':'company'}),
    'mark_replied': Action('mark_replied', target='contacts'),
    'toggle_sequence': Action('contact_toggle_sequence', target='contacts', risk=True),
    'enroll_contact': Action('contact_enroll_campaign', 'campaign_id:int position:str', 'campaign_id position', risk=True, target='contacts'),
    'delete_contacts': Action('bulk_delete_contacts', 'ids:ints', 'ids', risk=True),
    'send_email': Action('send_email', 'subject:str body:str', 'subject body', risk=True, target='contacts', fixed={'model_type':'contact'}),
    'create_list': Action(fields='name:str', required='name'),
    'rename_list': Action(fields='name:str', required='name', target='lists'),
    'delete_list': Action(target='lists', risk=True, description='Delete the list and enrollment history; contacts themselves remain in the CRM.'),
    'add_to_list': Action('contact_lists_add_contacts', 'list_id:int contact_ids:ints', 'list_id contact_ids'),
    'enroll_list': Action('contact_list_enroll_campaign', 'campaign_id:int position:str', 'campaign_id position', target='lists', risk=True),
    'save_template': Action('email_template_save', 'id:int name:str subject:str body:str is_default:bool', 'name subject body'),
    'delete_template': Action('email_template_delete', risk=True, target='templates'),
    'default_template': Action('email_template_set_default', risk=True, target='templates'),
    'approve_draft': Action('approve_ai_draft', 'text:str subject:str', risk=True, target='drafts'),
    'reject_draft': Action('reject_ai_draft', risk=True, target='drafts'),
    'draft_message': Action(fields='subject:str body:str',required='subject body',target='contacts',description='Save a pending message in the draft queue without sending.'),
    'drip_drafts': Action('drip_list',target='contacts',target_kw='contact_id',method='GET'),
    'generate_drip': Action('drip_generate',target='contacts',target_kw='contact_id'),
    'edit_drip': Action('drip_save_edit','subject:str body:str','body',target='drips',target_kw='drip_pk',risk=True),
    'send_drip': Action('drip_send',target='drips',target_kw='drip_pk',risk=True),
    'reject_drip': Action('drip_reject',target='drips',target_kw='drip_pk',risk=True),
    'pause_drips': Action('drip_pause',target='contacts',target_kw='contact_id',risk=True),
    'delete_contact_log': Action('contact_delete_log',target='contact_logs',target_kw='entry_pk',risk=True),
    'refresh_company_news': Action('company_news',target='companies',description='Refresh sourced company news; may use included AI processing.'),
    'find_contact_socials': Action(target='contacts',risk=True,description='Research public social profiles and return candidates for review; does not overwrite existing links.'),
    'find_company_socials': Action(target='companies',risk=True,description='Research public company social profiles; does not overwrite existing links.'),
    'accept_social_profile': Action('social_accept','result:int candidate:int','result candidate',target='social_scans',form=True),
    'training_statistics': Action('training_data_stats',method='GET',admin=True),
    'set_drip_model': Action('training_data_set_model_id','drip_model_id:str','drip_model_id',risk=True,admin=True),
    'warming_status': Action('api_warming', method='GET'),
    'update_warming': Action('api_warming_update', 'action:str days_per_stage:int calendar_days:bool send_weekends:bool ladder:ints stage:int', 'action', risk=True, admin=True),
    'update_settings': Action('save_settings', 'signature:str outreach_subject:str outreach_body:str outreach_enabled:bool ai_review_mode:bool cold_lead_emails_per_day:int drip_interval_days:int drip_max_followups:int calendar_booking_url:str ideal_industries:strings', risk=True, admin=True, description='Non-secret workspace settings. Credentials must be managed in Settings, never chat.'),
    'invite_member': Action('workspace_invite', 'email:str role:str', 'email', risk=True, admin=True),
    'remove_member': Action('workspace_remove_member', 'user_id:int', 'user_id', risk=True, admin=True),
    'create_newsletter_list': Action(fields='name:str postal_address:str active:bool', required='name postal_address', admin=True),
    'update_newsletter_list': Action(fields='name:str postal_address:str active:bool', required='name postal_address active', target='newsletter_lists', admin=True),
    'create_newsletter': Action(fields='subject:str body:str', required='subject body', target='newsletter_lists', admin=True),
    'update_newsletter': Action(fields='subject:str body:str', required='subject body', target='newsletters', admin=True),
    'send_newsletter': Action(target='newsletters', risk=True, admin=True, description='Queue this saved newsletter for eligible subscribers. The newsletter worker handles delivery and suppression.'),
    'update_company_profile': Action(fields='website:str email:str phone:str linkedin:str industry:str hq_location:str size:str sec_cik:str notes:str', target='companies'),
    'save_memory': Action(fields='id:int revision:int key:str content:str scope:str authoritative:bool evidence:str', required='key content scope evidence', description='Save explicitly stated durable preferences/facts. evidence must quote the user verbatim. Use id+revision for corrections. Authoritative workspace facts require admin.'),
    'forget_memory': Action(fields='id:int', required='id', risk=True),
}


def catalog():
    return {name: dict(description=a.description or name.replace('_',' '), fields=a.fields+(' target_id:int' if a.target else ''),
                       required=a.required+(' target_id' if a.target else ''), target=a.target, confirmation=a.risk, admin=a.admin)
            for name, a in CATALOG.items()}


def validate(name, arguments):
    if name not in CATALOG or not isinstance(arguments, dict):
        raise ValueError('Unknown action or invalid arguments.')
    spec = CATALOG[name]
    types = dict(f.split(':') for f in spec.fields.split())
    if spec.target:
        types['target_id'] = 'int'
    if set(arguments) - set(types):
        raise ValueError('Unsupported fields: '+', '.join(sorted(set(arguments)-set(types))))
    for f in spec.required.split() + (['target_id'] if spec.target else []):
        if f not in arguments:
            raise ValueError(f'Missing {f}.')
    for key, value in arguments.items():
        kind = types[key]
        valid = {'str': lambda: isinstance(value,str) and len(value)<=12000,
                 'int': lambda: type(value) is int and 0<=value<=1000000000,
                 'nullable_int': lambda: value is None or (type(value) is int and 0<=value<=100000),
                 'number': lambda: type(value) in (int,float) and abs(value)<=1e12,
                 'bool': lambda: type(value) is bool,
                 'object': lambda: isinstance(value,dict),
                 'ints': lambda: isinstance(value,list) and len(value)<=500 and all(type(x) is int and x>0 for x in value),
                 'strings': lambda: isinstance(value,list) and len(value)<=500 and all(isinstance(x,str) and len(x)<=300 for x in value),
                 'quantity': lambda: value in ('max','all') or (str(value).isdigit() and 1<=int(value)<=25000)}[kind]()
        if not valid:
            raise ValueError(f'Invalid {key} ({kind}).')
    if 'filters' in arguments:
        from . import prospeo
        form=arguments['filters']
        if set(form)-set(prospeo._FORM_LIST_KEYS)-{'experience_min','experience_max'}:
            raise ValueError('Unknown lead filter.')
        for key in prospeo._FORM_LIST_KEYS:
            if key in form and (not isinstance(form[key],list) or len(form[key])>100 or not all(isinstance(v,str) and len(v)<=200 for v in form[key])):
                raise ValueError('Lead filters must be lists of strings.')
        prospeo.build_filters(form)
    return spec


def context_records(workspace, name, args):
    spec = CATALOG[name]
    records = []
    refs = []
    if spec.target:
        refs.append((spec.target, args['target_id']))
    for key, resource in [('campaign_id','campaigns'),('list_id','lists'),('search_id','searches'),('variant_id','variants')]:
        if args.get(key):
            refs.append((resource,args[key]))
    for pk in args.get('contact_ids', args.get('ids', [])):
        refs.append(('contacts',pk))
    if name == 'save_template' and args.get('id'):
        refs.append(('templates',args['id']))
    for resource, pk in refs:
        found = query(workspace,resource,pk=pk)['records']
        if not found:
            raise ValueError(f'{resource} record is unavailable in this workspace.')
        records.append({'resource':resource,**found[0]})
    if name=='remove_member':
        member=models.WorkspaceMembership.objects.filter(workspace=workspace,user_id=args['user_id']).values('id','user_id','user__email','role').first()
        if not member: raise ValueError('Member not found in this workspace.')
        records.append({'resource':'members',**member})
    if name=='approve_draft':
        draft=models.AICallLog.objects.get(pk=args['target_id'],contact__workspace=workspace)
        records.extend({'resource':'contacts',**r} for r in query(workspace,'contacts',pk=draft.contact_id)['records'])
    if name in ('send_drip','edit_drip'):
        drip=models.DripEmail.objects.get(pk=args['target_id'],contact__workspace=workspace)
        records.extend({'resource':'contacts',**r} for r in query(workspace,'contacts',pk=drip.contact_id)['records'])
    if name in ('enroll_contact','enroll_list','update_campaign','campaign_default','toggle_sequence','create_contact'):
        campaign_id=args.get('campaign_id') or (args.get('target_id') if CATALOG[name].target=='campaigns' else None)
        variants=models.EmailVariant.objects.filter(workspace=workspace)
        if campaign_id: variants=variants.filter(campaign_id=campaign_id)
        else: variants=variants.filter(campaign__is_default=True)
        records.extend({'resource':'variants',**r} for r in variants.order_by('pk').values('id','campaign_id','subject_line','body','status')[:50])
    if name=='send_newsletter':
        broadcast=models.NewsletterBroadcast.objects.get(pk=args['target_id'],newsletter_list__workspace=workspace)
        subscriptions=broadcast.newsletter_list.subscriptions.filter(status='active',contact__workspace=workspace,contact__unsubscribed=False,contact__email_bounced=False,contact__complained=False).order_by('pk')
        recipients=list(subscriptions.values('id','contact_id','email'))
        records.append({'resource':'audience','count':len(recipients),'recipient_sample':recipients[:30],
                        'subscription_ids':[r['id'] for r in recipients],
                        'audience_fingerprint':hashlib.sha256(json.dumps(recipients,sort_keys=True).encode()).hexdigest()})
    if name in ('enroll_list',):
        ids=list(models.ContactList.objects.get(workspace=workspace,pk=args['target_id']).contacts.filter(workspace=workspace).values_list('pk',flat=True).order_by('pk'))
        if len(ids)>500:
            raise ValueError('Use the list page to review enrollments larger than 500 contacts.')
        records.extend({'resource':'contacts',**r} for pk in ids for r in query(workspace,'contacts',pk=pk)['records'])
    return records


def sec_identity(data):
    # Filing arrays can contain thousands of entries; the review is an identity match.
    return {key:data.get(key) for key in ('cik','name','sic','sicDescription','tickers','exchanges','addresses')}


def preview(workspace, user, name, args):
    admin = access(workspace,user)
    spec = validate(name,args)
    if spec.admin and not admin:
        raise ValueError('Workspace admin access required.')
    if name=='create_schedule':
        from .prospeo_schedules import validate_schedule
        from django.core.exceptions import ValidationError
        try: validate_schedule(workspace,args)
        except ValidationError as exc: raise ValueError(' '.join(exc.messages))
    records=context_records(workspace,name,args)
    if name in ('connect_legal_entity','connect_sec_company'):
        from . import gleif, sec_edgar
        try:
            data=gleif.fetch(args['lei']) if name=='connect_legal_entity' else sec_identity(sec_edgar.fetch_submissions(records[0]['sec_cik']))
        except (gleif.GleifError,sec_edgar.EdgarError) as exc: raise ValueError(str(exc))
        records.append({'resource':'official_identity','data':data})
    if name in ('preview_file_import','import_file'):
        from .assistant_files import preview_import
        records.append({'resource':'attachment',**preview_import(workspace,user,args)})
    if name.startswith('legacy_'):
        from .assistant_legacy import snapshot
        records.extend(snapshot(workspace,user,name,args))
    risk=spec.risk
    if name in ('toggle_schedule','legacy_schedule') and args.get('enabled') is False:
        risk=False
    if name=='update_campaign' and set(args)<= {'target_id','name'}:
        risk=False
    if name=='save_template' and args.get('is_default'):
        risk=True
    if name=='save_template' and any(r.get('is_default') for r in records):
        risk=True
    if name=='update_variant' and records and records[0].get('status')=='paused':
        risk=False
    if name=='edit_drip' and records and records[0].get('status')=='pending':
        risk=False
    if name=='update_contact' and args.get('stage') in ('hopper','cold_lead'):
        risk=True
    if name=='save_memory' and args.get('scope')=='workspace':
        risk=True
    if name=='update_company_profile' and 'sec_cik' in args:
        if not admin: raise ValueError('Only workspace admins can change the SEC match.')
        risk=True
    if name in ('save_memory','forget_memory') and args.get('id'):
        m=assistant_memory.visible(workspace,user).filter(pk=args['id']).first()
        if not m or (m.authoritative and not admin):
            raise ValueError('Memory not found or admin access required.')
        records.append({'resource':'memory',**assistant_memory.serialize(m)})
    data={'action':name, 'arguments':args, 'records':records,
          'effect':spec.description or name.replace('_',' '), 'confirmation_required':risk}
    if name in ('import_leads','create_schedule'):
        data['effect'] += ' Requested quantities include skipped contacts. Consumes provider credits; imported contacts enter the Hopper.'
    if name=='create_schedule':
        data['effect'] += ' Approval authorizes every scheduled run within these settings until disabled or deleted.'
    if name in ('update_settings','update_warming'):
        cfg=models.HeatSettings.objects.filter(workspace=workspace).first()
        data['current_settings']={key:getattr(cfg,key,None) for key in args} if cfg else {}
        if name=='update_warming':
            plan=models.WarmingPlan.objects.filter(workspace=workspace).values().first()
            data['current_settings']=plan
    blob=json.dumps(data,sort_keys=True,cls=DjangoJSONEncoder)
    return json.loads(blob), hashlib.sha256(blob.encode()).hexdigest()


class ChangedApproval(ValueError):
    pass


def guarded_execute(workspace,user,name,args,action,run):
    # Hold record locks through consequential database/send operations so a
    # recipient or saved message cannot change between approval check and use.
    # Imports run separately: they have durable jobs and their own quota locks.
    if not action.preview.get('confirmation_required') or name in ('import_leads','import_file','legacy_reimport','find_contact_socials','find_company_socials'):
        return execute(workspace,user,name,args,run=run,approved_preview=action.preview)
    with transaction.atomic():
        for record in action.preview.get('records',[]):
            resource=record.get('resource')
            if resource in RESOURCES:
                model,scope,_,_=RESOURCES[resource]
                list(apps.get_model('crm',model).objects.select_for_update().filter(pk=record['id'],**{scope:workspace}).values_list('pk',flat=True))
            elif resource in ('legacy_search','legacy_run'):
                model=models.ApifySearch if resource=='legacy_search' else models.ApifyRun
                list(model.objects.select_for_update().filter(pk=record['id'],workspace=workspace,user=user).values_list('pk',flat=True))
                if resource=='legacy_search':
                    list(models.ApifySchedule.objects.select_for_update().filter(search_id=record['id']).values_list('pk',flat=True))
            elif resource=='audience':
                list(models.NewsletterSubscription.objects.select_for_update().filter(pk__in=record['subscription_ids'],newsletter_list__workspace=workspace).values_list('pk',flat=True))
        _,fingerprint=preview(workspace,user,name,args)
        if fingerprint!=action.fingerprint:
            raise ChangedApproval('The affected records changed. Review a fresh preview.')
        return execute(workspace,user,name,args,run=run,approved_preview=action.preview)


def execute(workspace,user,name,args,run=None,approved_preview=None):
    admin=access(workspace,user)
    spec=validate(name,args)
    if spec.admin and not admin:
        raise ValueError('Workspace admin access required.')
    context_records(workspace,name,args)
    if name.startswith('legacy_'):
        from .assistant_legacy import execute as legacy_execute
        return legacy_execute(workspace,user,name,args)
    if name in ('search_legal_entities','review_sec_company','connect_legal_entity','connect_sec_company','sync_sec_company','pause_sec_company'):
        from . import gleif, sec_edgar
        from django.utils import timezone
        try:
            if name=='search_legal_entities': return {'candidates':gleif.search(args['legal_name'])}
            obj=models.Company.objects.get(workspace=workspace,pk=args['target_id'])
            if name=='review_sec_company': return sec_identity(sec_edgar.fetch_submissions(obj.sec_cik))
            if name.startswith('connect_'):
                record=next((r for r in (approved_preview or {}).get('records',[]) if r.get('resource')=='official_identity'),None)
                if not record: raise ValueError('Review the official identity before connecting.')
                data=record['data']
                if name=='connect_legal_entity':
                    gleif.connect(obj,data,user)
                else:
                    obj.sec_verified_cik=obj.sec_cik
                    obj.sec_verified_at=timezone.now()
                    obj.sec_legal_name=data['name'][:250]
                    obj.sec_sync_enabled=True
                    obj.save(update_fields=['sec_verified_cik','sec_verified_at','sec_legal_name','sec_sync_enabled'])
            elif name=='sync_sec_company': sec_edgar.sync_company(obj)
            else:
                obj.sec_sync_enabled=False
                obj.save(update_fields=['sec_sync_enabled'])
            return {'ok':True,'company_id':obj.pk,'link':'/companies/'}
        except (gleif.GleifError,sec_edgar.EdgarError) as exc: raise ValueError(str(exc))
    if name in ('preview_file_import','import_file'):
        from .assistant_files import preview_import, import_file
        return (preview_import if name=='preview_file_import' else import_file)(workspace,user,args)
    if name=='create_list':
        name_value=args['name'].strip()[:200]
        if not name_value or models.ContactList.objects.filter(workspace=workspace,name__iexact=name_value).exists():
            raise ValueError('Enter a unique list name.')
        obj=models.ContactList.objects.create(workspace=workspace,created_by=user,name=name_value)
        return {'ok':True,'id':obj.pk,'link':f'/lists/{obj.pk}/'}
    if name in ('rename_list','delete_list'):
        obj=models.ContactList.objects.get(workspace=workspace,pk=args['target_id'])
        if name=='delete_list':
            obj.delete()
            return {'ok':True,'deleted_list_id':args['target_id'],'contacts_preserved':True}
        new_name=args['name'].strip()[:200]
        if not new_name or models.ContactList.objects.filter(workspace=workspace,name__iexact=new_name).exclude(pk=obj.pk).exists():
            raise ValueError('Enter a unique list name.')
        obj.name=new_name;obj.save(update_fields=['name'])
        return {'ok':True,'id':obj.pk,'link':f'/lists/{obj.pk}/'}
    if name=='save_memory':
        if run is None: raise ValueError('Memory changes through chat need a source conversation.')
        evidence=args['evidence'].strip()
        latest=models.AssistantMemory.objects.filter(workspace=workspace).filter(Q(owner=user)|Q(owner=None)).order_by('-updated_at').first()
        history=run.thread.runs.exclude(pk=run.pk)
        if latest:
            if latest.updated_at>run.created_at and f'request {run.pk}' not in latest.source:
                raise ValueError('Memory changed after this request began. Please start a fresh request to save a memory.')
            history=history.filter(created_at__gte=latest.updated_at)
        sources=[run.prompt]+list(history.order_by('-created_at').values_list('prompt',flat=True)[:6])
        if len(evidence)<5 or not any(evidence in text for text in sources):
            raise ValueError('Quote the user\'s exact words as evidence for this memory.')
        return assistant_memory.save(workspace,user,admin,args,f'User statement in conversation {run.thread_id}, request {run.pk}')
    if name=='forget_memory':
        return assistant_memory.forget(workspace,user,admin,args['id'])
    if name=='draft_message':
        contact=models.Contact.objects.get(workspace=workspace,pk=args['target_id'])
        obj=models.AICallLog.objects.create(contact=contact,prompt='Drafted in the assistant',draft_subject=args['subject'][:500],response=args['body'],status='pending')
        return {'ok':True,'id':obj.pk,'status':'pending','link':'/drafts/'}
    if name in ('find_contact_socials','find_company_socials'):
        from crm.social_views import company_target
        from .social_discovery import run_scan
        if name=='find_contact_socials':
            obj=models.Contact.objects.get(workspace=workspace,pk=args['target_id'])
            targets=[{'kind':'contact','pk':obj.pk,'name':obj.name,'website':obj.company_domain}]
        else:
            obj=models.Company.objects.get(workspace=workspace,pk=args['target_id'])
            targets=[company_target(workspace,obj.company_name)]
        scan=models.SocialScan.objects.create(workspace=workspace,targets=targets)
        run_scan(scan.pk)
        scan.refresh_from_db()
        return {'id':scan.pk,'status':scan.status,'results':scan.results,'error':scan.error,'link':f'/socials/scans/{scan.pk}/'}
    if name in ('create_newsletter_list','update_newsletter_list'):
        from crm.newsletter_forms import NewsletterListForm
        instance=models.NewsletterList.objects.get(workspace=workspace,pk=args['target_id']) if name.startswith('update') else models.NewsletterList(workspace=workspace)
        form=NewsletterListForm({**args,'active':args.get('active',True)},instance=instance)
        if not form.is_valid(): raise ValueError(str(form.errors.as_text()))
        obj=form.save()
        return {'ok':True,'id':obj.pk,'link':f'/newsletters/lists/{obj.pk}/'}
    if name in ('create_newsletter','update_newsletter','send_newsletter'):
        from crm.newsletter_forms import NewsletterBroadcastForm
        from . import newsletters
        if name=='create_newsletter':
            audience=models.NewsletterList.objects.get(workspace=workspace,pk=args['target_id'])
            obj=models.NewsletterBroadcast(newsletter_list=audience,created_by=user)
        else:
            obj=models.NewsletterBroadcast.objects.get(newsletter_list__workspace=workspace,pk=args['target_id'])
        if name=='send_newsletter':
            audience=next((r for r in (approved_preview or {}).get('records',[]) if r.get('resource')=='audience'),None)
            if audience is None: raise ValueError('A reviewed audience is required.')
            count=newsletters.queue_broadcast(obj,subscription_ids=audience['subscription_ids'])
            return {'ok':True,'status':'queued','count':count,'id':obj.pk,'link':f'/newsletters/broadcasts/{obj.pk}/'}
        if obj.status!='draft': raise ValueError('Only draft newsletters can be edited.')
        form=NewsletterBroadcastForm(args,instance=obj)
        if not form.is_valid(): raise ValueError(str(form.errors.as_text()))
        obj=form.save()
        return {'ok':True,'id':obj.pk,'link':f'/newsletters/broadcasts/{obj.pk}/'}
    if name=='update_company_profile':
        from crm.company_forms import CompanyProfileForm
        obj=models.Company.objects.get(workspace=workspace,pk=args['target_id'])
        if 'sec_cik' in args and not admin: raise ValueError('Only workspace admins can change the SEC match.')
        previous_cik=obj.sec_cik
        from django.forms.models import model_to_dict
        form=CompanyProfileForm({**model_to_dict(obj),**args},instance=obj)
        if not form.is_valid(): raise ValueError(str(form.errors.as_text()))
        form.save()
        if obj.sec_cik!=previous_cik:
            obj.sec_sync_enabled=False
            obj.sec_verified_cik=''
            obj.sec_verified_at=None
            obj.sec_legal_name=''
            obj.sec_last_synced_at=None
            obj.sec_last_checked_at=None
            obj.sec_last_error=''
            obj.save(update_fields=['sec_sync_enabled','sec_verified_cik','sec_verified_at','sec_legal_name','sec_last_synced_at','sec_last_checked_at','sec_last_error'])
        from urllib.parse import urlencode
        return {'ok':True,'id':obj.pk,'link':'/companies/profile/?'+urlencode({'name':obj.company_name.lower()})}
    kwargs=dict(spec.fixed)
    payload=dict(args)
    if spec.target:
        kwargs[spec.target_kw]=payload.pop('target_id')
    path=reverse(spec.route,kwargs=kwargs)
    request=(RequestFactory().get(path,data=payload) if spec.method=='GET' else
             RequestFactory().post(path,data=payload) if spec.form else
             RequestFactory().post(path,data=json.dumps(payload),content_type='application/json'))
    request.user=user
    request.session={'active_workspace_id':workspace.pk}
    request.assistant_worker=True
    if name=='enroll_list' and approved_preview:
        request.assistant_contact_ids=[r['id'] for r in approved_preview['records'] if r['resource']=='contacts']
    match=resolve(path)
    try:
        response=match.func(request,*match.args,**match.kwargs)
    except Http404:
        raise ValueError('Record not found in this workspace.')
    if spec.form and response.status_code in (302,303):
        return {'ok':True,'link':response['Location']}
    if not response.get('Content-Type','').startswith('application/json'):
        raise ValueError('The app did not return a verified action result.')
    result=json.loads(response.content)
    if response.status_code>=500:
        raise RuntimeError('The app could not confirm the result of this action.')
    if response.status_code>=400:
        raise ValueError(str(result.get('error','The app rejected the action.')))
    return result


def function(name,description,properties):
    return {'type':'function','name':name,'description':description,'strict':True,
            'parameters':{'type':'object','properties':properties,'required':list(properties),'additionalProperties':False}}


TOOLS=[
    function('capabilities','Get supported actions, required fields, target resources, and approval policy.',{}),
    function('records','Find authorized CRM records. Never guess identifiers. Paged, 30 records at a time.',{
        'resource':{'type':'string','enum':list(RESOURCES)},'text':{'type':'string'},'id':{'type':'integer'},'offset':{'type':'integer'}}),
    function('app_action','Execute a supported action. Call capabilities first. Consequential actions pause for a human approval card. arguments_json is a JSON object matching the action fields.',{
        'action':{'type':'string','enum':list(CATALOG)},'arguments_json':{'type':'string'}}),
    function('memories','Search current personal and shared memory; use save_memory/forget_memory for changes.',{'query':{'type':'string'}}),
    function('past_tasks','Find your prior task outcomes in this workspace.',{'query':{'type':'string'}}),
]
