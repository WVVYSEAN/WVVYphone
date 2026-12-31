"""
Tests for the hopper: imports land there without sending, and only the
Start Sequence button lets anything be emailed.

Run with: python manage.py test crm.tests.test_hopper
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from crm.models import (
    ApifyRun, ApifySearch, Contact, HeatSettings, TaskJob,
    UserProfile, Workspace, WorkspaceMembership,
)
from crm.services import hopper

User = get_user_model()


def _make_workspace(name, daily_cap=3, resend_key='re_test', from_email='hi@example.com'):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws   = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    cfg = HeatSettings.get_for_workspace(ws)
    cfg.cold_lead_emails_per_day = daily_cap
    cfg.resend_api_key = resend_key
    cfg.from_email = from_email
    cfg.save()
    return ws, user


def _hopper_contacts(ws, n, started=False):
    return [
        Contact.objects.create(
            workspace=ws, name=f'Lead {i}', email=f'lead{i}@example.com',
            stage='hopper', sequence_started=started,
        )
        for i in range(n)
    ]


class HopperServiceTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('svc')

    def test_counts_split_started_from_waiting(self):
        _hopper_contacts(self.ws, 2, started=True)
        _hopper_contacts(self.ws, 3, started=False)
        Contact.objects.create(workspace=self.ws, name='Cold', stage='cold_lead')

        self.assertEqual(hopper.counts(self.ws), {'total': 5, 'started': 2, 'waiting': 3})

    def test_start_flags_only_waiting_hopper_contacts(self):
        _hopper_contacts(self.ws, 2)
        cold = Contact.objects.create(workspace=self.ws, name='Cold', stage='cold_lead')

        self.assertEqual(hopper.start(self.ws), 2)
        self.assertEqual(Contact.objects.filter(sequence_started=True).count(), 2)
        cold.refresh_from_db()
        self.assertFalse(cold.sequence_started)

    def test_start_stamps_the_time(self):
        _hopper_contacts(self.ws, 1)
        hopper.start(self.ws)
        self.assertIsNotNone(Contact.objects.get().sequence_started_at)

    def test_drain_ignores_contacts_nobody_started(self):
        _hopper_contacts(self.ws, 5)

        with patch('crm.views._maybe_send_outreach') as send:
            result = hopper.drain(self.ws)

        send.assert_not_called()
        self.assertEqual(result['promoted'], 0)
        self.assertEqual(result['reason'], 'nothing_started')
        self.assertEqual(Contact.objects.filter(stage='hopper').count(), 5)

    def test_drain_sends_up_to_the_daily_cap(self):
        _hopper_contacts(self.ws, 5, started=True)

        with patch('crm.views._maybe_send_outreach', return_value=(True, 'sent')) as send:
            result = hopper.drain(self.ws)

        self.assertEqual(send.call_count, 3)          # cap is 3
        self.assertEqual(result['sent'], 3)
        self.assertEqual(result['promoted'], 3)
        self.assertEqual(Contact.objects.filter(stage='hopper').count(), 2)
        self.assertEqual(Contact.objects.filter(stage='cold_lead').count(), 3)

    def test_drain_is_fifo(self):
        first, second, third = _hopper_contacts(self.ws, 3, started=True)

        with patch('crm.views._maybe_send_outreach', return_value=(True, 'sent')) as send:
            hopper.drain(self.ws, limit=1)

        self.assertEqual(send.call_args[0][0].pk, first.pk)
        second.refresh_from_db(); third.refresh_from_db()
        self.assertEqual(second.stage, 'hopper')
        self.assertEqual(third.stage, 'hopper')

    def test_failed_send_still_promotes_and_logs_once_something_sends(self):
        """One dead lead must not stall the queue behind it."""
        from crm.models import ContactLogEntry
        bad, good_one, good_two = _hopper_contacts(self.ws, 3, started=True)

        outcomes = [(False, 'send_failed'), (True, 'sent'), (True, 'sent')]
        with patch('crm.views._maybe_send_outreach', side_effect=outcomes):
            result = hopper.drain(self.ws)

        self.assertEqual(result['sent'], 2)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['promoted'], 3)
        bad.refresh_from_db()
        self.assertEqual(bad.stage, 'cold_lead')
        self.assertEqual(ContactLogEntry.objects.count(), 1)

    def test_a_run_where_nothing_sends_leaves_the_leads_alone(self):
        """
        An unverified domain or a rejected key fails every send. Promoting
        regardless would spend the hopper at the daily cap on nothing.
        """
        from crm.models import ContactLogEntry
        _hopper_contacts(self.ws, 3, started=True)

        with patch('crm.views._maybe_send_outreach',
                   return_value=(False, 'domain_not_verified')) as send:
            result = hopper.drain(self.ws)

        self.assertEqual(result['reason'], 'sends_failing')
        self.assertEqual(result['error'], 'domain_not_verified')
        self.assertEqual(result['promoted'], 0)
        self.assertEqual(Contact.objects.filter(stage='hopper').count(), 3)
        self.assertEqual(ContactLogEntry.objects.count(), 0)
        self.assertEqual(send.call_count, 3)

    def test_a_broken_run_stops_early_instead_of_working_the_whole_batch(self):
        ws, _ = _make_workspace('broken', daily_cap=40)
        _hopper_contacts(ws, 12, started=True)

        with patch('crm.views._maybe_send_outreach',
                   return_value=(False, 'domain_not_verified')) as send:
            result = hopper.drain(ws)

        self.assertEqual(send.call_count, hopper._SYSTEMIC_FAILURE_LIMIT)
        self.assertEqual(result['reason'], 'sends_failing')
        self.assertEqual(Contact.objects.filter(stage='hopper').count(), 12)

    def test_an_exception_counts_as_a_failed_send(self):
        _hopper_contacts(self.ws, 3, started=True)

        with patch('crm.views._maybe_send_outreach', side_effect=RuntimeError('Resend 403')):
            result = hopper.drain(self.ws)

        self.assertEqual(result['reason'], 'sends_failing')
        self.assertIn('Resend 403', result['error'])
        self.assertEqual(Contact.objects.filter(stage='hopper').count(), 3)

    def test_a_lead_with_no_email_never_stops_the_run(self):
        """That failure is about the lead, not about whether sending works."""
        from crm.models import ContactLogEntry
        for i in range(3):
            Contact.objects.create(workspace=self.ws, name=f'No email {i}', email='',
                                   stage='hopper', sequence_started=True)

        with patch('crm.views._maybe_send_outreach') as send:
            result = hopper.drain(self.ws)

        send.assert_not_called()
        self.assertEqual(result['failed'], 3)
        self.assertEqual(result['promoted'], 3)
        self.assertIsNone(result['reason'])
        self.assertEqual(ContactLogEntry.objects.count(), 3)

    def test_zero_cap_pauses_sending(self):
        ws, _ = _make_workspace('paused', daily_cap=0)
        _hopper_contacts(ws, 2, started=True)

        with patch('crm.views._maybe_send_outreach') as send:
            result = hopper.drain(ws)

        send.assert_not_called()
        self.assertEqual(result['reason'], 'daily_cap_is_zero')

    def test_missing_resend_key_skips_workspace(self):
        ws, _ = _make_workspace('nokey', resend_key='')
        _hopper_contacts(ws, 2, started=True)

        with patch('crm.views._maybe_send_outreach') as send:
            result = hopper.drain(ws)

        send.assert_not_called()
        self.assertEqual(result['reason'], 'no_resend_api_key')


class StartSequenceEndpointTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('api')
        self.url = reverse('hopper_start_sequence')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_starts_everything_in_the_hopper(self):
        _hopper_contacts(self.ws, 5)

        with patch('crm.views._drain_hopper_now'):
            resp = self.client.post(self.url)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['started'], 5)
        self.assertEqual(resp.json()['batch'], 3)
        self.assertEqual(Contact.objects.filter(sequence_started=True).count(), 5)

    def test_the_batch_the_button_backgrounds_sends_one_cap(self):
        from crm import views
        _hopper_contacts(self.ws, 5)

        with patch('crm.views._drain_hopper_now'):
            self.client.post(self.url)
        with patch('crm.views._maybe_send_outreach', return_value=(True, 'sent')) as send:
            views._drain_hopper_now(self.ws.pk)

        self.assertEqual(send.call_count, 3)
        self.assertEqual(Contact.objects.filter(stage='cold_lead').count(), 3)

    def test_empty_hopper_is_rejected(self):
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('no leads', resp.json()['error'])

    def test_zero_cap_is_rejected_before_anything_is_started(self):
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.cold_lead_emails_per_day = 0
        cfg.save()
        _hopper_contacts(self.ws, 2)

        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Contact.objects.filter(sequence_started=True).count(), 0)

    def test_missing_resend_key_is_rejected(self):
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.resend_api_key = ''
        cfg.save()
        _hopper_contacts(self.ws, 2)

        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Contact.objects.filter(sequence_started=True).count(), 0)

    def test_other_workspaces_are_untouched(self):
        other_ws, _ = _make_workspace('other')
        theirs = _hopper_contacts(other_ws, 2)
        _hopper_contacts(self.ws, 1)

        with patch('crm.views._drain_hopper_now'):
            self.client.post(self.url)

        for c in theirs:
            c.refresh_from_db()
            self.assertFalse(c.sequence_started)

    def test_requires_a_workspace_session(self):
        session = self.client.session
        del session['active_workspace_id']
        session.save()
        resp = self.client.post(self.url)
        self.assertIn(resp.status_code, (401, 403))

    def test_hopper_page_shows_the_button(self):
        _hopper_contacts(self.ws, 2)
        resp = self.client.get('/contacts/hopper/')
        self.assertContains(resp, 'Start Campaign')

    def test_hopper_page_has_a_button_below_the_table(self):
        _hopper_contacts(self.ws, 5)
        resp = self.client.get('/contacts/hopper/')
        body = resp.content.decode()

        self.assertIn('id="start-campaign-btn"', body)
        # It sits after the table, not inside it.
        self.assertGreater(body.index('start-campaign-btn'), body.index('id="tbl-list"'))
        self.assertIn('Emails 3 of these 5 leads straight away', body)

    def test_the_button_below_the_table_is_disabled_when_the_hopper_is_empty(self):
        resp = self.client.get('/contacts/hopper/')
        body = resp.content.decode()

        self.assertIn('id="start-campaign-btn"', body)
        self.assertIn('Nothing in the hopper to send to yet.', body)

    def test_hopper_page_explains_the_batch_and_pace(self):
        _hopper_contacts(self.ws, 7)          # cap is 3 -> 3 now, 3 weekdays total
        resp = self.client.get('/contacts/hopper/')
        body = resp.content.decode()

        self.assertIn('Start the campaign for 7 leads?', body)
        self.assertIn('The first 3 emails go out now', body)
        self.assertIn('about 3 weekdays in total', body)
        self.assertIn('7 waiting to be started', body)

    def test_hopper_page_warns_when_the_cap_is_zero(self):
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.cold_lead_emails_per_day = 0
        cfg.save()
        _hopper_contacts(self.ws, 2)

        resp = self.client.get('/contacts/hopper/')
        self.assertContains(resp, 'the daily send cap is 0')

    def test_a_workspace_with_no_sending_domain_is_told_to_connect_one(self):
        ws, user = _make_workspace('nodomain', resend_key='', from_email='')
        _hopper_contacts(ws, 4)
        self.client.force_login(user)
        session = self.client.session
        session['active_workspace_id'] = ws.pk
        session.save()

        body = self.client.get('/contacts/hopper/').content.decode()
        self.assertIn('Connect domain name to proceed', body)
        self.assertIn('const CAN_SEND = false', body)

    def test_a_configured_workspace_goes_straight_to_the_confirmation(self):
        _hopper_contacts(self.ws, 4)
        body = self.client.get('/contacts/hopper/').content.decode()
        self.assertIn('const CAN_SEND = true', body)

    def test_queue_page_has_the_start_control_after_dashboard_redesign(self):
        _hopper_contacts(self.ws,4)
        self.assertContains(self.client.get('/contacts/hopper/'),'id="start-campaign-btn"')


    def test_other_stage_pages_do_not(self):
        resp = self.client.get('/contacts/cold_lead/')
        self.assertNotContains(resp, 'Start Campaign')
        self.assertNotContains(resp, 'start-campaign-btn')


class ApifyImportLandsInHopperTests(TestCase):
    """The import must write leads to the hopper and send nothing."""

    def setUp(self):
        self.ws, self.user = _make_workspace('import')
        UserProfile.get_for_user(self.user)
        self.search = ApifySearch.objects.create(
            workspace=self.ws, user=self.user, name='S', filters={},
        )
        self.run = ApifyRun.objects.create(
            workspace=self.ws, user=self.user, search=self.search,
            apify_run_id='run-1', apify_dataset_id='ds-1', status='RUNNING',
        )
        self.job = TaskJob.objects.create(workspace=self.ws, apify_run=self.run,
                                          task_type='apify_import')

    def _import(self, rows):
        from crm import tasks
        with patch.object(tasks, '_fetch_dataset_pages', return_value=iter([rows])):
            # Email validation is stubbed as working; the guards around it
            # being unavailable are covered in test_import_guards.
            with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')):
                with patch('crm.services.zerobounce.is_email_deliverable', return_value=(True, 'valid')):
                    with patch('crm.views._maybe_send_outreach') as send:
                        tasks.run_apify_import(self.run.pk, self.job.pk)
        return send

    def test_imported_leads_wait_in_the_hopper_unstarted(self):
        send = self._import([
            {'firstName': 'Ann', 'lastName': 'Lee', 'email': 'ann@co.com',
             'organizationName': 'Co', 'phone': '+14155552671', 'position': 'CEO'},
        ])

        send.assert_not_called()
        contact = Contact.objects.get()
        self.assertEqual(contact.stage, 'hopper')
        self.assertFalse(contact.sequence_started)

    def test_job_finishes_without_an_emailing_phase(self):
        self._import([{'fullName': 'Ann Lee', 'email': 'ann@co.com', 'organizationName': 'Co', 'phone': '+14155552671'}])

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'succeeded')
        self.assertEqual(self.job.phase, '')
        self.assertEqual(self.job.emails_total, 0)

    def test_service_notice_rows_are_not_imported(self):
        self._import([
            {'fullName': 'Industry filter is not currently working. Use SIC Codes as replacement'},
            {'fullName': 'Real Person', 'email': 'real@co.com', 'organizationName': 'Co', 'phone': '+14155552671'},
        ])

        self.assertEqual(Contact.objects.count(), 1)
        self.assertEqual(Contact.objects.get().name, 'Real Person')

    def test_industry_filter_is_applied_on_import(self):
        self.search.filters = {'industry': ['Real Estate']}
        self.search.save()

        self._import([
            {'fullName': 'Match', 'email': 'm@co.com', 'organizationName': 'Co', 'phone': '+14155552671',
             'organizationIndustry': 'Real Estate Agents and Brokers'},
            {'fullName': 'Miss', 'email': 'x@co.com', 'organizationName': 'Co', 'phone': '+14155552671',
             'organizationIndustry': 'Software Development'},
        ])

        self.assertEqual([c.name for c in Contact.objects.all()], ['Match'])
        self.run.refresh_from_db()
        self.assertEqual(self.run.leads_filtered, 1)

    def test_scraped_contacts_are_added_to_the_run_list(self):
        from crm.models import ContactList

        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        self.run.contact_list = contact_list
        self.run.save(update_fields=['contact_list'])

        self._import([
            {'fullName': 'Ann Lee', 'email': 'ann@co.com', 'organizationName': 'Co', 'phone': '+14155552671'},
        ])

        self.assertEqual(list(contact_list.contacts.values_list('name', flat=True)), ['Ann Lee'])

    def test_a_scraped_duplicate_is_still_added_to_the_run_list(self):
        from crm.models import ContactList

        existing = Contact.objects.create(
            workspace=self.ws, name='Ann Lee', email='ann@co.com',
        )
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        self.run.contact_list = contact_list
        self.run.save(update_fields=['contact_list'])

        self._import([
            {'fullName': 'Ann Lee', 'email': 'ann@co.com', 'organizationName': 'Co', 'phone': '+14155552671'},
        ])

        self.assertIn(existing, contact_list.contacts.all())

    def test_scraped_duplicate_email_matching_is_case_insensitive(self):
        from crm.models import ContactList

        existing = Contact.objects.create(
            workspace=self.ws, name='Ann Lee', email='Ann@Co.com',
        )
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        self.run.contact_list = contact_list
        self.run.save(update_fields=['contact_list'])

        self._import([
            {'fullName': 'Ann Lee', 'email': 'ann@co.com', 'organizationName': 'Co', 'phone': '+14155552671'},
        ])

        self.assertIn(existing, contact_list.contacts.all())
        self.assertEqual(Contact.objects.filter(workspace=self.ws).count(), 1)

    def test_a_scraped_duplicate_without_email_is_still_added_to_the_run_list(self):
        from crm.models import ContactList

        existing = Contact.objects.create(
            workspace=self.ws, name='Ann Lee', company='Co',
        )
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        self.run.contact_list = contact_list
        self.run.save(update_fields=['contact_list'])

        self._import([
            {'fullName': 'Ann Lee', 'organizationName': 'Co', 'phone': '+14155552671'},
        ])

        self.assertIn(existing, contact_list.contacts.all())

    def test_duplicates_after_the_import_cap_still_join_the_run_list(self):
        from crm.models import ContactList

        existing = Contact.objects.create(
            workspace=self.ws, name='Existing', email='existing@co.com',
        )
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        self.search.import_cap = 1
        self.search.save(update_fields=['import_cap'])
        self.run.contact_list = contact_list
        self.run.save(update_fields=['contact_list'])

        self._import([
            {'fullName': 'New Lead', 'email': 'new@co.com', 'organizationName': 'Co', 'phone': '+14155552671'},
            {'fullName': 'Existing', 'email': 'existing@co.com', 'organizationName': 'Co', 'phone': '+14155552671'},
        ])

        self.assertIn(existing, contact_list.contacts.all())
        self.assertEqual(Contact.objects.filter(workspace=self.ws).count(), 2)
