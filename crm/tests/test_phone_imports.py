import io
import os
from unittest.mock import patch
from django.test import TestCase
from django.core.management import call_command, CommandError
from crm.models import Contact, ManualImport
from crm.services import prospeo
from crm.services.phones import has_phone
from crm.tasks import run_manual_import, run_apify_import
from crm.tests import test_prospeo as base
from crm.tests import test_import_guards as guards


class PhoneProspeoTests(TestCase):
    setUp = base.ProspeoImportTaskTests.setUp
    _run = base.ProspeoImportTaskTests._run
    _enrich = base.ProspeoImportTaskTests._enrich

    def test_missing_or_unverified_mobile_is_skipped_without_replacements(self):
        good, missing, unverified = [base._enriched(f'pp{i}') for i in range(1, 4)]
        missing['person'].pop('mobile')
        unverified['person']['mobile']['status'] = 'UNAVAILABLE'
        records = {'pp1': good, 'pp2': missing, 'pp3': unverified}
        prospeo.bulk_enrich.side_effect = lambda token, ids: ([records[pid] for pid in ids], len(ids))
        self._run(3, person_ids=['pp1', 'pp2', 'pp3'])
        self.assertEqual((self.job.leads_imported, self.job.leads_filtered), (1, 2))
        self.assertEqual(Contact.objects.get().phone, '+14155552671')
        self.assertEqual(sum(len(call.args[1]) for call in prospeo.bulk_enrich.call_args_list), 3)

    def test_unrevealed_or_masked_mobile_is_not_importable(self):
        result = base._enriched('pp1')
        result['person']['mobile']['revealed'] = False
        self.assertEqual(prospeo.contact_kwargs(result)['phone'], '')
        result['person']['mobile'].update(revealed=True, mobile='+1415***2671')
        self.assertEqual(prospeo.contact_kwargs(result)['phone'], '')

    def test_single_fallback_also_requests_verified_mobiles(self):
        with patch.object(prospeo, '_post', return_value={'person': {}}) as post:
            prospeo._enrich_one('key', 'pp1')
        body = post.call_args.args[2]
        self.assertTrue(body['enrich_mobile'])
        self.assertTrue(body['only_verified_mobile'])


class PhoneUploadTests(TestCase):
    def setUp(self):
        self.ws, self.user = base._make_workspace('phone-upload')

    def test_unmapped_blank_and_placeholder_phones_are_skipped(self):
        record = ManualImport.objects.create(workspace=self.ws, user=self.user,
            has_header=False, mapping={'0':'name', '1':'email', '2':'phone'})
        rows = [['Good', 'good@example.com', '+44 20 7946 0958'],
                ['Blank', 'blank@example.com', '   '], ['Unknown', 'unknown@example.com', 'N/A']]
        with patch('crm.services.zerobounce.usable', return_value=(True, '')), \
             patch('crm.services.zerobounce.is_email_deliverable', return_value=(True, 'valid')) as check:
            run_manual_import(record.pk, rows_override=rows)
        record.refresh_from_db()
        self.assertEqual((record.imported, record.skipped_phone), (1, 2))
        self.assertEqual(record.as_dict()['skipped_phone'], 2)
        check.assert_called_once_with('good@example.com')
        self.assertEqual(Contact.objects.get().phone, '+44 20 7946 0958')

    def test_phone_mapping_required_before_starting_thread(self):
        record = ManualImport.objects.create(workspace=self.ws, user=self.user)
        self.client.force_login(self.user)
        session = self.client.session; session['active_workspace_id'] = self.ws.pk; session.save()
        response = self.client.post(f'/api/manual-import/{record.pk}/start/',
            data={'mapping':{'0':'name','1':'email'},'queue_mode':'join','import_name':'Phones'}, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Phone', response.json()['error'])


class PhoneApifyTests(TestCase):
    setUp = guards.ImportGuardTests.setUp

    def test_apify_skips_missing_phone_before_email_checks(self):
        rows = [{'fullName':'No Phone','email':'no@example.com','organizationName':'Co'},
                {'fullName':'With Phone','email':'yes@example.com','organizationName':'Co',
                 'phone_numbers':[{'sanitizedNumber':'+14155552671'}]}]
        with patch('crm.services.zerobounce.usable', return_value=(True,'')), \
             patch('crm.tasks._fetch_dataset_pages', return_value=iter([rows])), \
             patch('crm.services.zerobounce.is_email_deliverable', return_value=(True,'valid')) as check:
            run_apify_import(self.run.pk,self.job.pk)
        self.job.refresh_from_db()
        self.assertEqual((self.job.leads_imported,self.job.leads_filtered),(1,1))
        check.assert_called_once_with('yes@example.com')


class PhoneCleanupTests(TestCase):
    def test_cleanup_preview_target_guard_and_preservation(self):
        ws, _ = base._make_workspace('cleanup')
        keep = Contact.objects.create(workspace=ws,name='Keep',phone='+14155552671')
        for phone in ['', '  ', 'N/A', 'unknown']:
            Contact.objects.create(workspace=ws,name='Remove',phone=phone)
        with patch.dict(os.environ, {'RAILWAY_PROJECT_ID':'phone-test'}):
            with self.assertRaises(CommandError):
                call_command('remove_contacts_without_phone',expected_project='another',apply=True,stdout=io.StringIO())
            call_command('remove_contacts_without_phone',expected_project='phone-test',stdout=io.StringIO())
            self.assertEqual(Contact.objects.count(),5)
            call_command('remove_contacts_without_phone',expected_project='phone-test',apply=True,stdout=io.StringIO())
        self.assertEqual(list(Contact.objects.values_list('pk',flat=True)),[keep.pk])

    def test_presence_is_not_a_claim_of_verification(self):
        self.assertFalse(has_phone(None))
        self.assertFalse(has_phone('N/A'))
        self.assertTrue(has_phone('020 7946 0958'))
