"""Adapters for a user's existing legacy Apify searches and datasets."""
import json
from django.test import RequestFactory
from crm import models, views


def snapshot(workspace, user, name, args):
    if name == 'legacy_searches':
        return []
    model = models.ApifyRun if name == 'legacy_reimport' else models.ApifySearch
    obj = model.objects.filter(pk=args['legacy_id'], workspace=workspace, user=user).first()
    if not obj:
        raise ValueError('Legacy record not found in your workspace and account.')
    if model == models.ApifyRun:
        return [{'resource': 'legacy_run', 'id': obj.pk, 'status': obj.status,
                 'dataset': obj.apify_dataset_id, 'search_id': obj.search_id,
                 'campaign_id': obj.campaign_id, 'contact_list_id': obj.contact_list_id}]
    schedule = models.ApifySchedule.objects.filter(search=obj).values('is_active', 'cron_expression').first()
    return [{'resource': 'legacy_search', 'id': obj.pk, 'name': obj.name,
             'filters': obj.filters, 'import_cap': obj.import_cap,
             'contact_list_id': obj.contact_list_id, 'schedule': schedule}]


def execute(workspace, user, name, args):
    snapshot(workspace, user, name, args)
    if name == 'legacy_searches':
        searches = models.ApifySearch.objects.filter(workspace=workspace, user=user).order_by('-pk')[:30]
        runs = models.ApifyRun.objects.filter(workspace=workspace, user=user).order_by('-pk')[:30]
        return {'searches': list(searches.values('id', 'name', 'filters', 'import_cap', 'contact_list_id')),
                'runs': list(runs.values('id', 'search_id', 'status', 'leads_imported', 'error_message'))}
    if name == 'legacy_schedule':
        schedule = models.ApifySchedule.objects.filter(search_id=args['legacy_id'], search__workspace=workspace, search__user=user).first()
        if not schedule:
            raise ValueError('This saved search has no legacy schedule.')
        schedule.is_active = args['enabled']
        schedule.save(update_fields=['is_active'])
        return {'ok': True, 'enabled': schedule.is_active}
    handler = {'legacy_run': views.apify_trigger_run, 'legacy_delete': views.apify_delete_search,
               'legacy_reimport': views.apify_reimport_run}[name]
    payload = {k: v for k, v in args.items() if k != 'legacy_id'}
    request = RequestFactory().post('/api/assistant/', data=json.dumps(payload), content_type='application/json')
    request.user = user
    request.session = {'active_workspace_id': workspace.pk}
    request.assistant_worker = True
    response = handler(request, args['legacy_id'])
    result = json.loads(response.content)
    if response.status_code >= 500:
        raise RuntimeError('The legacy provider did not confirm the result; check run history.')
    if response.status_code >= 400:
        raise ValueError(result.get('error', 'The legacy action was rejected.'))
    return result
