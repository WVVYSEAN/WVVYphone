"""
Tests for Prospeo lead search + import.
Run with: python manage.py test crm.tests.test_prospeo
"""
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from crm.models import (Campaign, Contact, ContactList, HeatSettings, ProspeoSearch, TaskJob,
                        Workspace, WorkspaceMembership)
from crm.services import prospeo
from crm.tasks import run_prospeo_import

User = get_user_model()


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws   = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _search_result(i):
    return {'person': {'person_id': f'pp{i}', 'full_name': f'P{i} Smith', 'current_job_title': 'CEO',
                       'location': {'city': 'Austin', 'country': 'United States'}},
            'company': {'name': f'Co{i}'}}


def _enriched(pid):
    i = pid[2:]
    return {
        'identifier': pid,
        'person': {'person_id': pid, 'first_name': f'P{i}', 'last_name': 'Smith', 'full_name': f'P{i} Smith',
                   'current_job_title': 'CEO', 'linkedin_url': f'https://linkedin.com/in/p{i}',
                   'location': {'city': 'Austin', 'state': 'Texas', 'country': 'United States'},
                   'mobile': {'status': 'VERIFIED', 'revealed': True, 'mobile': '+14155552671'},
                   'email': {'status': 'VERIFIED', 'email': f'P{i}@co{i}.com'}},
        'company': {'name': f'Co{i}', 'domain': f'co{i}.com', 'industry': 'Software Development'},
    }


def _response(status, body, headers=None):
    resp = mock.Mock(status_code=status, headers=headers or {})
    resp.json.return_value = body
    resp.text = json.dumps(body)
    return resp


class ProspeoImportTaskTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('pr')
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.prospeo_api_key = 'key'
        cfg.save()
        self.job = TaskJob.objects.create(workspace=self.ws, task_type='prospeo_import')

        self.pages = {1: [_search_result(i) for i in range(1, 26)],
                      2: [_search_result(i) for i in range(26, 31)]}
        self.enrich_calls = []
        patches = [
            mock.patch.object(prospeo, 'search', side_effect=lambda t, f, page, patient=False:
                              (self.pages.get(page, []), {'total_page': len(self.pages)})),
            mock.patch.object(prospeo, 'bulk_enrich', side_effect=self._enrich),
            mock.patch('crm.services.zerobounce.is_email_deliverable', return_value=(True, 'valid')),
            mock.patch('crm.services.zerobounce.usable', return_value=(True, '')),
            mock.patch('time.sleep'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _enrich(self, token, ids):
        self.enrich_calls.append(list(ids))
        return [_enriched(pid) for pid in ids], len(ids)

    def _run(self, count, person_ids=None, campaign_pk=None, list_pk=None):
        run_prospeo_import(self.job.pk, {'job_titles': ['CEO']}, count, person_ids, campaign_pk, list_pk)
        self.job.refresh_from_db()

    def test_imports_into_hopper_with_mapped_fields(self):
        self._run(3)
        self.assertEqual(self.job.status, 'succeeded')
        self.assertEqual(self.job.leads_imported, 3)
        self.assertEqual(self.job.emails_total, 0)
        c = Contact.objects.get(workspace=self.ws, prospeo_id='pp1')
        self.assertEqual(c.stage, 'hopper')
        self.assertEqual(c.source, 'prospeo')
        self.assertEqual(c.name, 'P1 Smith')
        self.assertEqual(c.email, 'p1@co1.com')  # lowercased
        self.assertEqual(c.email_status, 'VERIFIED')
        self.assertEqual(c.company_domain, 'co1.com')
        self.assertEqual(c.location, 'Austin, Texas, United States')
        self.assertEqual(sum(len(b) for b in self.enrich_calls), 3)

    def test_pages_through_search_and_batches_enrichment_by_50(self):
        self._run(28)
        self.assertEqual(self.job.leads_imported, 28)
        self.assertTrue(all(len(b) <= 50 for b in self.enrich_calls))
        self.assertEqual(prospeo.search.call_count, 2)

    def test_skips_existing_prospeo_ids_before_enriching(self):
        Contact.objects.create(workspace=self.ws, name='Old', prospeo_id='pp1')
        self._run(2)
        self.assertNotIn('pp1', [pid for b in self.enrich_calls for pid in b])
        self.assertEqual(self.job.leads_imported, 1)
        self.assertEqual(self.job.leads_filtered, 1)
        self.assertEqual(self.job.leads_total, 2)

    def test_unmatched_and_rejected_emails_are_filtered_and_spend_is_capped(self):
        def no_match(token, ids):
            self.enrich_calls.append(list(ids))
            return [], len(ids)
        prospeo.bulk_enrich.side_effect = no_match
        self._run(5)
        self.assertEqual(self.job.leads_imported, 0)
        self.assertEqual(sum(len(b) for b in self.enrich_calls), 5)
        self.assertEqual(self.job.leads_filtered, self.job.leads_total)

    def test_imports_specific_person_ids(self):
        self._run(2, person_ids=['pp4', 'pp5'])
        self.assertEqual(
            set(Contact.objects.filter(workspace=self.ws).values_list('prospeo_id', flat=True)),
            {'pp4', 'pp5'},
        )
        prospeo.search.assert_not_called()

    def test_never_sends_and_records_campaign_and_list(self):
        campaign = Campaign.objects.create(workspace=self.ws, name='Q4', status='active')
        lst = ContactList.objects.create(workspace=self.ws, name='Founders')
        with mock.patch('crm.views._maybe_send_outreach') as send,              mock.patch('crm.views._send_variant_outreach') as send_variant:
            self._run(2, campaign_pk=campaign.pk, list_pk=lst.pk)
        send.assert_not_called()
        send_variant.assert_not_called()
        c = Contact.objects.get(prospeo_id='pp1')
        self.assertEqual(c.stage, 'hopper')
        self.assertFalse(c.sequence_started)
        self.assertEqual(c.assigned_campaign, campaign)
        self.assertEqual(lst.contacts.count(), 2)

    def test_known_people_join_the_list_without_being_enriched(self):
        lst = ContactList.objects.create(workspace=self.ws, name='Founders')
        old = Contact.objects.create(workspace=self.ws, name='Old', prospeo_id='pp1')
        dup = Contact.objects.create(workspace=self.ws, name='Dup', email='p2@co2.com')
        self._run(3, list_pk=lst.pk)
        self.assertNotIn('pp1', [pid for b in self.enrich_calls for pid in b])
        self.assertIn(old, lst.contacts.all())
        self.assertIn(dup, lst.contacts.all())  # matched by email after enrichment
        self.assertEqual(self.job.leads_imported, 1)
        self.assertEqual(self.job.leads_filtered, 2)

    def test_refuses_to_start_when_zerobounce_is_unusable(self):
        with mock.patch('crm.services.zerobounce.usable', return_value=(False, 'ZeroBounce has no credits')):
            self._run(5)
        self.assertEqual(self.job.status, 'failed')
        self.assertIn('no credits', self.job.error_message)
        prospeo.bulk_enrich.assert_not_called()

    def test_stops_when_zerobounce_stops_answering(self):
        with mock.patch('crm.services.zerobounce.is_email_deliverable', return_value=(False, 'unknown')):
            self._run(30)
        self.assertEqual(self.job.status, 'failed')
        self.assertIn('stopped answering', self.job.error_message)

    def test_prospeo_error_marks_job_failed(self):
        prospeo.search.side_effect = prospeo.ProspeoError('Out of Prospeo credits', 'INSUFFICIENT_CREDITS')
        self._run(5)
        self.assertEqual(self.job.status, 'failed')
        self.assertIn('credits', self.job.error_message)


class ProspeoServiceTests(TestCase):

    def setUp(self):
        prospeo._use_single_enrich = False
        self.addCleanup(setattr, prospeo, '_use_single_enrich', False)

    def test_build_filters(self):
        f = prospeo.build_filters({
            'job_titles': ['CEO', ' '], 'job_titles_exclude': ['Assistant'],
            'person_locations': ['Texas, United States'], 'seniorities': ['C-Suite'],
            'headcounts': [], 'experience_min': '5', 'experience_max': '',
        })
        self.assertEqual(f['person_job_title'], {'include': ['CEO'], 'exclude': ['Assistant']})
        self.assertEqual(f['person_location_search'], {'include': ['Texas, United States']})
        self.assertEqual(f['person_seniority'], {'include': ['C-Suite']})
        self.assertEqual(f['person_year_of_experience'], {'min': 5, 'max': 60})
        self.assertNotIn('company_headcount_range', f)

    def test_filters_use_prospeos_documented_shapes(self):
        # The search from the 2026-10-06 screenshot that Prospeo rejected
        f = prospeo.build_filters({
            'person_locations': ['United States'],
            'seniorities': ['Founder/Owner', 'C-Suite', 'Partner', 'Vice President', 'Head', 'Director', 'Manager'],
            'departments': ['Sales', 'Marketing'],
            'headcounts': ['1-10', '11-20', '21-50', '51-100'],
            'funding': ['Seed', 'Series A'],
        })
        self.assertEqual(f, {
            'person_location_search': {'include': ['United States']},
            'person_seniority': {'include': ['Founder/Owner', 'C-Suite', 'Partner', 'Vice President',
                                             'Head', 'Director', 'Manager']},
            'person_department': {'include': ['Sales', 'Marketing']},
            # https://prospeo.io/api-docs/filters-documentation
            'company_headcount_range': ['1-10', '11-20', '21-50', '51-100'],  # bare list
            'company_funding': {'stage': ['Seed', 'Series A']},               # {"stage": [...]}
        })

    def test_job_title_rules(self):
        with self.assertRaisesRegex(prospeo.ProspeoError, 'at least one job title to include'):
            prospeo.build_filters({'job_titles_exclude': ['Intern'], 'seniorities': ['C-Suite']})
        with self.assertRaisesRegex(prospeo.ProspeoError, 'at most 50 job titles'):
            prospeo.build_filters({'job_titles': [f't{i}' for i in range(51)]})
        with self.assertRaisesRegex(prospeo.ProspeoError, 'between 0 and 60'):
            prospeo.build_filters({'experience_min': '0', 'experience_max': '70'})

    @mock.patch('crm.services.prospeo.requests.post')
    def test_search_treats_no_results_as_empty(self, post):
        post.return_value = _response(400, {'error': True, 'error_code': 'NO_RESULTS'})
        results, pagination = prospeo.search('key', {'job_titles': ['x']})
        self.assertEqual(results, [])
        self.assertEqual(pagination['total_count'], 0)

    @mock.patch('crm.services.prospeo.requests.post')
    def test_error_codes_become_friendly_messages(self, post):
        post.return_value = _response(400, {'error': True, 'error_code': 'INVALID_API_KEY'})
        with self.assertRaisesRegex(prospeo.ProspeoError, 'check it in Settings'):
            prospeo.search('key', {'job_titles': ['x']})

    @mock.patch('crm.services.prospeo.requests.post')
    def test_invalid_filters_includes_prospeos_explanation(self, post):
        post.return_value = _response(400, {'error': True, 'error_code': 'INVALID_FILTERS',
                                            'filter_error': "Invalid job title(s) in include list: ['ceoo']"})
        with self.assertRaises(prospeo.ProspeoError) as ctx:
            prospeo.search('key', {'job_titles': ['ceoo']})
        self.assertIn("Invalid job title(s) in include list: ['ceoo']", str(ctx.exception))
        self.assertEqual(ctx.exception.code, 'INVALID_FILTERS')

    @mock.patch('crm.services.prospeo.requests.post')
    def test_network_failures_become_prospeo_errors(self, post):
        import requests as _requests
        post.side_effect = _requests.Timeout()
        with self.assertRaisesRegex(prospeo.ProspeoError, "didn't respond in time"):
            prospeo.search('key', {'job_titles': ['x']})
        post.side_effect = _requests.ConnectionError()
        with self.assertRaisesRegex(prospeo.ProspeoError, "Couldn't reach Prospeo"):
            prospeo.search('key', {'job_titles': ['x']})

    @mock.patch('crm.services.prospeo.requests.post')
    def test_non_json_response_is_reported_with_status(self, post):
        resp = _response(500, None)
        resp.json.side_effect = ValueError()
        resp.text = '<html>oops</html>'
        post.return_value = resp
        with self.assertRaisesRegex(prospeo.ProspeoError, 'HTTP 500'):
            prospeo.search('key', {'job_titles': ['x']})

    @mock.patch('crm.services.prospeo.requests.post')
    def test_search_without_include_filters_is_refused_before_calling_prospeo(self, post):
        with self.assertRaisesRegex(prospeo.ProspeoError, 'at least one filter'):
            prospeo.search('key', {})
        with self.assertRaisesRegex(prospeo.ProspeoError, 'at least one job title to include'):
            prospeo.search('key', {'job_titles_exclude': ['Intern']})
        post.assert_not_called()

    @mock.patch('crm.services.prospeo.requests.post')
    def test_values_outside_prospeos_lists_are_refused_before_calling_prospeo(self, post):
        with self.assertRaisesRegex(prospeo.ProspeoError, 'Unknown industry: Softwear'):
            prospeo.search('key', {'industries': ['Software Development', 'Softwear']})
        with self.assertRaisesRegex(prospeo.ProspeoError, 'Unknown seniority: Boss'):
            prospeo.search('key', {'seniorities': ['Boss']})
        post.assert_not_called()
        self.assertEqual(prospeo.build_filters({'industries': ['Software Development']}),
                         {'company_industry': {'include': ['Software Development']}})

    def test_bad_experience_values_are_explained(self):
        with self.assertRaisesRegex(prospeo.ProspeoError, 'whole numbers'):
            prospeo.build_filters({'experience_min': 'ten'})
        with self.assertRaisesRegex(prospeo.ProspeoError, 'higher than the maximum'):
            prospeo.build_filters({'experience_min': '20', 'experience_max': '5'})

    @mock.patch('crm.services.prospeo.time.sleep')
    @mock.patch('crm.services.prospeo.requests.post')
    def test_retries_on_rate_limit(self, post, sleep):
        post.side_effect = [
            _response(429, {'error': True, 'error_code': 'Rate limit exceeded'}),
            _response(200, {'error': False, 'results': [_search_result(1)],
                            'pagination': {'total_page': 1, 'total_count': 1}}),
        ]
        results, _ = prospeo.search('key', {'job_titles': ['x']})
        self.assertEqual(len(results), 1)
        sleep.assert_called_once_with(2.5)  # short backoff when the headers don't say more

    @mock.patch('crm.services.prospeo.time.sleep')
    @mock.patch('crm.services.prospeo.requests.post')
    def test_waits_out_an_exhausted_minute_window(self, post, sleep):
        post.side_effect = [
            _response(429, {'error': True}, {'x-minute-request-left': '0', 'x-minute-reset-seconds': '41'}),
            _response(200, {'error': False, 'results': [], 'pagination': {}}),
        ]
        prospeo.search('key', {'job_titles': ['x']}, patient=True)
        sleep.assert_called_once_with(41.5)

    @mock.patch('crm.services.prospeo.time.sleep')
    @mock.patch('crm.services.prospeo.requests.post')
    def test_interactive_calls_give_up_quickly_and_imports_keep_trying(self, post, sleep):
        limited = _response(429, {'error': True, 'error_code': 'Rate limit exceeded'})
        post.return_value = limited
        with self.assertRaisesRegex(prospeo.ProspeoError, 'rate-limiting'):
            prospeo.search('key', {'job_titles': ['x']})
        self.assertEqual(post.call_count, 3)
        post.reset_mock()
        with self.assertRaisesRegex(prospeo.ProspeoError, 'rate-limiting'):
            prospeo.search('key', {'job_titles': ['x']}, patient=True)
        self.assertEqual(post.call_count, 5)

    @mock.patch('crm.services.prospeo.time.sleep')
    @mock.patch('crm.services.prospeo.requests.post')
    def test_daily_limit_stops_immediately_with_reset_time(self, post, sleep):
        post.return_value = _response(429, {'error': True}, {
            'x-daily-request-left': '0', 'x-daily-rate-limit': '2000', 'x-daily-reset-seconds': '18000'})
        with self.assertRaises(prospeo.ProspeoError) as ctx:
            prospeo.bulk_enrich('key', ['pp1'])
        self.assertEqual(ctx.exception.code, 'DAILY_LIMIT')
        self.assertIn('2,000 per day', str(ctx.exception))
        self.assertIn('about 5 hours', str(ctx.exception))
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    @mock.patch('crm.services.prospeo.time.sleep')
    @mock.patch('crm.services.prospeo.requests.post')
    def test_refused_bulk_enrich_falls_back_to_one_at_a_time(self, post, sleep):
        # What production saw: bulk 429s with x-second-rate-limit: 1 that never clear
        limited = _response(429, {'error': True, 'error_code': 'Rate limit exceeded'},
                            {'x-second-rate-limit': '1'})

        def respond(url, json, **kw):
            if url.endswith('/bulk-enrich-person'):
                return limited
            pid = json['data']['person_id']
            if pid == 'pp2':
                return _response(400, {'error': True, 'error_code': 'NO_MATCH'})
            e = _enriched(pid)
            return _response(200, {'error': False, 'person': e['person'], 'company': e['company']})
        post.side_effect = respond

        matched, requested = prospeo.bulk_enrich('key', ['pp1', 'pp2', 'pp3'])
        self.assertEqual(requested, 3)
        self.assertEqual([m['person']['person_id'] for m in matched], ['pp1', 'pp3'])  # pp2 had no email
        singles = [c for c in post.call_args_list if c.args[0].endswith('/enrich-person')]
        self.assertEqual([c.kwargs['json']['data'] for c in singles],
                         [{'person_id': 'pp1'}, {'person_id': 'pp2'}, {'person_id': 'pp3'}])
        self.assertTrue(singles[0].kwargs['json']['only_verified_email'])
        self.assertTrue(prospeo._use_single_enrich)  # later batches skip the bulk attempt

        post.reset_mock()
        prospeo.bulk_enrich('key', ['pp4'])
        self.assertFalse(any(c.args[0].endswith('/bulk-enrich-person') for c in post.call_args_list))

    @mock.patch('crm.services.prospeo.time.sleep')
    @mock.patch('crm.services.prospeo.requests.post')
    def test_refused_everywhere_stops_with_an_explanation(self, post, sleep):
        post.return_value = _response(429, {'error': True, 'error_code': 'Rate limit exceeded'},
                                      {'x-second-rate-limit': '1'})
        with self.assertRaises(prospeo.ProspeoError) as ctx:
            prospeo.bulk_enrich('key', ['pp1', 'pp2'])
        self.assertEqual(ctx.exception.code, 'ENRICH_REFUSED')
        self.assertIn('limit of 1 per second', str(ctx.exception))
        self.assertIn('app.prospeo.io', str(ctx.exception))
        self.assertEqual(post.call_count, 10)  # 5 patient tries on bulk, 5 on the first single

    @mock.patch('crm.services.prospeo.requests.post')
    def test_bulk_enrich_requests_verified_emails_by_person_id(self, post):
        post.return_value = _response(200, {'error': False, 'matched': [_enriched('pp1')],
                                            'not_matched': ['pp2'], 'total_cost': 1})
        matched, requested = prospeo.bulk_enrich('key', ['pp1', 'pp2'])
        body = post.call_args.kwargs['json']
        self.assertTrue(body['only_verified_email'])
        self.assertTrue(body['enrich_mobile'])
        self.assertTrue(body['only_verified_mobile'])
        self.assertEqual(body['data'][1], {'identifier': 'pp2', 'person_id': 'pp2'})
        self.assertEqual((len(matched), requested), (1, 2))

    @mock.patch('crm.services.prospeo.requests.post')
    def test_location_suggestions_flatten_to_names(self, post):
        post.return_value = _response(200, {'error': False, 'location_suggestions': [
            {'name': 'Austin, Texas, United States', 'type': 'CITY'}]})
        self.assertEqual(prospeo.suggestions('key', 'location', 'aust'), ['Austin, Texas, United States'])


class ProspeoEndpointTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('ep')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _set_key(self):
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.prospeo_api_key = 'key'
        cfg.save()

    def _import(self, body):
        return self.client.post(reverse('prospeo_import'), data=json.dumps(body),
                                content_type='application/json')

    def test_import_requires_api_key(self):
        self.assertEqual(self._import({'filters': {}, 'count': 5}).status_code, 400)

    @mock.patch('threading.Thread')
    def test_import_starts_job_and_blocks_concurrent_import(self, thread):
        self._set_key()
        other_ws, _ = _make_workspace('other')
        theirs = ContactList.objects.create(workspace=other_ws, name='Theirs')
        resp = self._import({'filters': {}, 'count': 9999, 'list_id': theirs.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['count'], 4000)  # clamped to the import max
        thread.return_value.start.assert_called_once()
        self.assertIsNone(thread.call_args.kwargs['args'][5])  # other workspace's list ignored
        self.assertEqual(self._import({'filters': {}, 'count': 5}).status_code, 409)

    @mock.patch('threading.Thread')
    def test_all_import_uses_full_provider_pagination(self, thread):
        self._set_key()
        response = self._import({'filters': {}, 'count': 'all'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], prospeo.MAX_PAGES * prospeo.PER_PAGE)
        self.assertEqual(thread.call_args.kwargs['args'][2], prospeo.MAX_PAGES * prospeo.PER_PAGE)

    @mock.patch('threading.Thread')
    def test_large_import_sizes_reach_worker(self, thread):
        self._set_key()
        for count in (1000, 2000, 3000, 4000):
            with self.subTest(count=count):
                TaskJob.objects.filter(workspace=self.ws).delete()
                response = self._import({'filters': {}, 'count': str(count)})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(thread.call_args.kwargs['args'][2], count)

    @mock.patch.object(prospeo, 'search', return_value=([_search_result(1)], {'total_page': 3, 'total_count': 60}))
    def test_search_returns_preview_rows(self, _search):
        self._set_key()
        resp = self.client.post(reverse('prospeo_search'), data=json.dumps({'page': 1, 'filters': {}}),
                                content_type='application/json')
        data = resp.json()
        self.assertEqual(data['total_count'], 60)
        self.assertEqual(data['people'][0], {'id': 'pp1', 'name': 'P1 Smith', 'title': 'CEO',
                                             'company': 'Co1', 'location': 'Austin, United States',
                                             'in_crm': False})

    def test_search_flags_people_already_in_this_workspace(self):
        self._set_key()
        Contact.objects.create(workspace=self.ws, name='Known', prospeo_id='pp1')
        other_ws, _ = _make_workspace('elsewhere')
        Contact.objects.create(workspace=other_ws, name='Theirs', prospeo_id='pp2')
        with mock.patch.object(prospeo, 'search', return_value=(
                [_search_result(1), _search_result(2)], {'total_page': 1, 'total_count': 2})):
            resp = self.client.post(reverse('prospeo_search'), data=json.dumps({'page': 1, 'filters': {}}),
                                    content_type='application/json')
        flags = {p['id']: p['in_crm'] for p in resp.json()['people']}
        self.assertEqual(flags, {'pp1': True, 'pp2': False})  # other workspaces don't count

    def test_search_errors_come_back_as_400_with_the_message(self):
        self._set_key()
        err = prospeo.ProspeoError("Prospeo didn't accept one of the filters: Invalid industry", 'INVALID_FILTERS')
        with mock.patch.object(prospeo, 'search', side_effect=err):
            resp = self.client.post(reverse('prospeo_search'), data=json.dumps({'page': 1, 'filters': {}}),
                                    content_type='application/json')
        self.assertEqual(resp.status_code, 400)  # never 5xx: Railway would swap the body out
        self.assertEqual(resp.json(), {'error': str(err), 'code': 'INVALID_FILTERS'})

    def test_suggest_reports_problems(self):
        resp = self.client.get(reverse('prospeo_suggest'), {'kind': 'location', 'q': 'tex'})
        self.assertIn('not configured', resp.json()['error'])
        self._set_key()
        with mock.patch.object(prospeo, 'suggestions',
                               side_effect=prospeo.ProspeoError('Prospeo rejected the API key', 'INVALID_API_KEY')):
            resp = self.client.get(reverse('prospeo_suggest'), {'kind': 'location', 'q': 'tex'})
        self.assertEqual(resp.json(), {'suggestions': [], 'error': 'Prospeo rejected the API key'})

    def test_page_renders(self):
        ContactList.objects.create(workspace=self.ws, name='Founders')
        resp = self.client.get('/leads/search/')
        self.assertContains(resp, 'id="modal-list-select"')
        self.assertContains(resp, 'Founders')

    def test_latest_import_result_survives_a_reload(self):
        TaskJob.objects.create(workspace=self.ws, task_type='prospeo_import', status='failed',
                               error_message='Prospeo keeps refusing email lookups for this API key')
        resp = self.client.get('/leads/search/')
        self.assertContains(resp, 'id="latest-job"')
        self.assertContains(resp, 'Prospeo keeps refusing email lookups')

    def _search(self, filters, page=1, total=40000):
        with mock.patch.object(prospeo, 'search', return_value=(
                [_search_result(1)], {'total_page': 1600, 'total_count': total})):
            return self.client.post(reverse('prospeo_search'), data=json.dumps({'page': page, 'filters': filters}),
                                    content_type='application/json').json()

    def test_searches_are_saved_once_per_set_of_filters(self):
        self._set_key()
        f = {'person_locations': ['United States'], 'departments': ['Sales', 'Marketing'],
             'headcounts': ['1-10', '51-100'], 'funding': []}
        first = self._search(f)['search']
        self.assertEqual(first['name'], 'United States · Marketing, Sales · 1–100 employees')
        self.assertEqual(first['total_count'], 40000)
        self.assertIsNone(self._search(f, page=2)['search'])  # paging doesn't re-save

        ProspeoSearch.objects.filter(pk=first['id']).update(name='US sales & marketing')
        again = self._search({**f, 'departments': ['Marketing', 'Sales']}, total=41000)['search']
        self.assertEqual(again['id'], first['id'])               # same filters, any order → same row
        self.assertEqual(again['name'], 'US sales & marketing')  # a rename sticks
        self.assertEqual(again['total_count'], 41000)
        self.assertEqual(ProspeoSearch.objects.filter(workspace=self.ws).count(), 1)

    def test_rename_and_delete_are_workspace_scoped(self):
        mine = ProspeoSearch.objects.create(workspace=self.ws, name='Mine', filters={}, filters_hash='a')
        other_ws, _ = _make_workspace('other')
        theirs = ProspeoSearch.objects.create(workspace=other_ws, name='Theirs', filters={}, filters_hash='b')

        def post(name, pk, body=None):
            return self.client.post(reverse(name, args=[pk]), data=json.dumps(body or {}),
                                    content_type='application/json')
        self.assertEqual(post('prospeo_saved_search_rename', mine.pk, {'name': ' New '}).json()['name'], 'New')
        self.assertEqual(post('prospeo_saved_search_rename', mine.pk, {'name': ' '}).status_code, 400)
        self.assertEqual(post('prospeo_saved_search_rename', theirs.pk, {'name': 'x'}).status_code, 404)
        self.assertEqual(post('prospeo_saved_search_delete', theirs.pk).status_code, 404)
        self.assertEqual(post('prospeo_saved_search_delete', mine.pk).status_code, 200)
        self.assertFalse(ProspeoSearch.objects.filter(pk=mine.pk).exists())
        self.assertTrue(ProspeoSearch.objects.filter(pk=theirs.pk).exists())

    @mock.patch('threading.Thread')
    def test_import_from_a_saved_search_uses_its_filters(self, thread):
        self._set_key()
        saved = ProspeoSearch.objects.create(workspace=self.ws, name='US', filters_hash='h',
                                             filters={'person_locations': ['United States']})
        resp = self._import({'search_id': saved.pk, 'count': 400})
        self.assertEqual(resp.json()['count'], 400)
        args = thread.call_args.kwargs['args']
        self.assertEqual(args[1], {'person_locations': ['United States']})
        job = TaskJob.objects.get(pk=resp.json()['job_id'])
        self.assertEqual(job.prospeo_search, saved)

        other_ws, _ = _make_workspace('other2')
        theirs = ProspeoSearch.objects.create(workspace=other_ws, name='T', filters_hash='t', filters={})
        TaskJob.objects.filter(pk=job.pk).update(status='succeeded')
        self.assertEqual(self._import({'search_id': theirs.pk, 'count': 25}).status_code, 404)

    def test_page_lists_saved_searches_with_imported_totals(self):
        saved = ProspeoSearch.objects.create(workspace=self.ws, name='US founders', filters_hash='h',
                                             filters={}, total_count=40000)
        TaskJob.objects.create(workspace=self.ws, task_type='prospeo_import', status='succeeded',
                               prospeo_search=saved, leads_imported=25)
        TaskJob.objects.create(workspace=self.ws, task_type='prospeo_import', status='succeeded',
                               prospeo_search=saved, leads_imported=4)
        resp = self.client.get('/leads/search/')
        rows = json.loads(resp.content.decode().split('id="saved-searches" type="application/json">', 1)[1]
                          .split('</script>', 1)[0])
        self.assertEqual([(r['name'], r['total_count'], r['imported']) for r in rows],
                         [('US founders', 40000, 29)])

    def test_page_has_no_free_text_filters(self):
        html = self.client.get('/leads/search/').content.decode()
        # The filter form and the import bar, not the site-wide layout around them
        form = html.split('<fieldset', 1)[1].split('</fieldset>', 1)[0]
        self.assertNotIn('type="text"', form)
        self.assertNotIn('type="number"', form)
        self.assertNotIn('<textarea', form)
        self.assertIn('id="industry-options"', html)  # industry list rendered for the picker
        self.assertIn('Software Development', html)
