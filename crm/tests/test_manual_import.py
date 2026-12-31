"""
Tests for loading a spreadsheet by hand.

Two things here are worth more than the rest. The first is that a manual upload
gets the same treatment as a scraped one — same deduplication, same fail-closed
address checking — because a second door into the hopper with looser rules is a
way to undo the warming ramp by uploading a file. The second is that "skip the
queue" moves a lead up the line and never past the daily cap: it changes who
goes out today, not how many.

Run with: python manage.py test crm.tests.test_manual_import
"""
import io
import json
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from crm.models import (
    Campaign,
    Contact,
    ContactList,
    HeatSettings,
    ManualImport,
    Workspace,
    WorkspaceMembership,
)
from crm.services import tabular
from crm.tasks import run_manual_import

User = get_user_model()

_MEDIA = tempfile.mkdtemp(prefix='manualimport-test-')


def _workspace(name='ml'):
    user = User.objects.create_user(f'u_{name}', f'{name}@example.com', 'pw')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    HeatSettings.get_for_workspace(ws)
    return ws, user


def _csv(text, name='leads.csv'):
    return SimpleUploadedFile(name, text.encode('utf-8'), content_type='text/csv')


def _xlsx(rows, name='leads.xlsx'):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    buf = io.BytesIO()
    book.save(buf)
    return SimpleUploadedFile(
        name, buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


SAMPLE = 'Full Name,Email Address,Company,Job Title\n' \
         'Dana Reed,dana@acme.com,Acme,COO\n' \
         'Marcus Hale,marcus@globex.com,Globex,CFO\n'


class ReadingFilesTests(TestCase):

    def test_a_plain_csv_comes_back_as_rows(self):
        rows = tabular.read(_csv(SAMPLE))

        self.assertEqual(rows[0], ['Full Name', 'Email Address', 'Company', 'Job Title'])
        self.assertEqual(rows[1], ['Dana Reed', 'dana@acme.com', 'Acme', 'COO'])

    def test_a_semicolon_export_is_not_read_as_one_long_column(self):
        """Excel in much of Europe writes semicolons and still calls it CSV."""
        rows = tabular.read(_csv('Name;Email\nDana Reed;dana@acme.com\n'))

        self.assertEqual(rows[1], ['Dana Reed', 'dana@acme.com'])

    def test_a_file_saved_by_excel_on_windows_still_reads(self):
        raw = 'Name,Company\nRené Müller,Café Ltd\n'.encode('cp1252')
        rows = tabular.read(SimpleUploadedFile('x.csv', raw, content_type='text/csv'))

        self.assertEqual(rows[1][0], 'René Müller')

    def test_a_bom_does_not_end_up_in_the_first_column_name(self):
        raw = '\ufeffName,Email\nDana,dana@acme.com\n'.encode('utf-8')
        rows = tabular.read(SimpleUploadedFile('x.csv', raw, content_type='text/csv'))

        self.assertEqual(rows[0][0], 'Name')

    def test_ragged_rows_are_padded_rather_than_dropped(self):
        rows = tabular.read(_csv('Name,Email,Company\nDana,dana@acme.com\n'))

        self.assertEqual(rows[1], ['Dana', 'dana@acme.com', ''])

    def test_an_excel_workbook_reads(self):
        rows = tabular.read(_xlsx([['Name', 'Email'], ['Dana Reed', 'dana@acme.com']]))

        self.assertEqual(rows[1], ['Dana Reed', 'dana@acme.com'])

    def test_a_phone_number_does_not_come_back_as_a_float(self):
        """Excel stores a bare number as a float, and "5551234567.0" is not a phone."""
        rows = tabular.read(_xlsx([['Name', 'Phone'], ['Dana', 5551234567]]))

        self.assertEqual(rows[1][1], '5551234567')

    def test_the_first_sheet_with_anything_on_it_wins(self):
        """Exports routinely lead with an empty Cover or Instructions tab."""
        from openpyxl import Workbook

        book = Workbook()
        book.active.title = 'Cover'
        leads = book.create_sheet('Leads')
        leads.append(['Name', 'Email'])
        leads.append(['Dana Reed', 'dana@acme.com'])
        buf = io.BytesIO()
        book.save(buf)

        rows = tabular.read(SimpleUploadedFile('x.xlsx', buf.getvalue()))
        self.assertEqual(rows[1][0], 'Dana Reed')

    def test_an_old_xls_says_what_to_do_about_it(self):
        with self.assertRaises(tabular.UnreadableFile) as caught:
            tabular.read(SimpleUploadedFile('old.xls', b'\xd0\xcf\x11\xe0legacy'))

        self.assertIn('.xlsx', str(caught.exception))

    def test_a_pdf_is_turned_away(self):
        with self.assertRaises(tabular.UnreadableFile):
            tabular.read(SimpleUploadedFile('deck.pdf', b'%PDF-1.4'))

    def test_an_empty_file_is_turned_away(self):
        with self.assertRaises(tabular.UnreadableFile):
            tabular.read(SimpleUploadedFile('empty.csv', b''))


class DescribingAndGuessingTests(TestCase):

    def test_the_header_row_names_the_columns_and_is_not_a_lead(self):
        columns, sample, total = tabular.describe(tabular.read(_csv(SAMPLE)))

        self.assertEqual(columns[0], 'Full Name')
        self.assertEqual(total, 2)
        self.assertEqual(sample[0][0], 'Dana Reed')

    def test_without_a_header_the_first_row_is_a_lead_again(self):
        rows = tabular.read(_csv('Dana Reed,dana@acme.com\nMarcus,m@globex.com\n'))
        columns, sample, total = tabular.describe(rows, has_header=False)

        self.assertEqual(columns, ['Column 1', 'Column 2'])
        self.assertEqual(total, 2)
        self.assertEqual(sample[0][0], 'Dana Reed')

    def test_headers_are_guessed_through_the_usual_spellings(self):
        guess = tabular.guess_mapping(
            ['Full Name', 'E-mail Address', 'Company Name', 'Job Title', 'Mobile'])

        self.assertEqual(guess, {'0': 'name', '1': 'email', '2': 'company',
                                 '3': 'role', '4': 'phone'})

    def test_a_second_column_does_not_quietly_take_a_field_already_claimed(self):
        guess = tabular.guess_mapping(['Email', 'Personal Email'])

        self.assertEqual(guess, {'0': 'email'})

    def test_a_column_nobody_recognises_is_left_alone(self):
        self.assertEqual(tabular.guess_mapping(['Deal Stage Ref']), {})


class MappingRowsTests(TestCase):

    def test_first_and_last_columns_become_one_name(self):
        fields = tabular.apply_mapping(
            ['Dana', 'Reed', 'dana@acme.com'],
            {'0': 'first_name', '1': 'last_name', '2': 'email'},
        )

        self.assertEqual(fields['name'], 'Dana Reed')
        self.assertEqual(fields['email'], 'dana@acme.com')

    def test_a_name_column_wins_over_one_assembled_from_parts(self):
        fields = tabular.apply_mapping(
            ['Dana Reed III', 'Dana', 'Reed'],
            {'0': 'name', '1': 'first_name', '2': 'last_name'},
        )

        self.assertEqual(fields['name'], 'Dana Reed III')

    def test_two_columns_on_the_same_field_are_joined(self):
        fields = tabular.apply_mapping(
            ['Austin', 'Texas'], {'0': 'location', '1': 'location'})

        self.assertEqual(fields['location'], 'Austin Texas')

    def test_a_blank_cell_contributes_nothing(self):
        fields = tabular.apply_mapping(['Dana', ''], {'0': 'name', '1': 'email'})

        self.assertNotIn('email', fields)

    def test_a_column_mapped_to_something_invented_is_ignored(self):
        fields = tabular.apply_mapping(['x'], {'0': 'is_admin'})

        self.assertEqual(fields, {})


@override_settings(MEDIA_ROOT=_MEDIA, ZERO_BOUNCE_API_KEY='zb-key')
class ImportTaskTests(TestCase):

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.ws, self.user = _workspace('task')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Casa', status='active')

    def _record(self, text=SAMPLE, queue_mode='join', mapping=None, has_header=True,
                campaign=None):
        # Existing email/queue scenarios also supply the required phone column.
        import csv
        rows = list(csv.reader(io.StringIO(text)))
        width = max(map(len, rows), default=0)
        for n, row in enumerate(rows):
            row.extend([''] * (width - len(row)))
            row.append('Phone' if has_header and n == 0 else '+14155552671')
        buf = io.StringIO()
        csv.writer(buf).writerows(rows)
        text = buf.getvalue()
        mapping = {**(mapping or {'0': 'name', '1': 'email', '2': 'company', '3': 'role'}), str(width): 'phone'}
        return ManualImport.objects.create(
            workspace  = self.ws,
            user       = self.user,
            campaign   = self.campaign if campaign is None else (None if campaign is False else campaign),
            filename   = 'leads.csv',
            upload     = _csv(text),
            has_header = has_header,
            queue_mode = queue_mode,
            mapping    = mapping or {'0': 'name', '1': 'email', '2': 'company', '3': 'role'},
        )

    def _run(self, record, deliverable=True, status='valid'):
        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')), \
             patch('crm.services.zerobounce.is_email_deliverable',
                   return_value=(deliverable, status)):
            run_manual_import(record.pk)
        record.refresh_from_db()
        return record

    def test_the_rows_become_hopper_leads_on_the_chosen_campaign(self):
        record = self._run(self._record())

        self.assertEqual(record.status, 'done')
        self.assertEqual(record.imported, 2)

        dana = Contact.objects.get(workspace=self.ws, email='dana@acme.com')
        self.assertEqual(dana.name, 'Dana Reed')
        self.assertEqual(dana.company, 'Acme')
        self.assertEqual(dana.role, 'COO')
        self.assertEqual(dana.stage, 'hopper')
        self.assertEqual(dana.source, 'manual_upload')
        self.assertEqual(dana.assigned_campaign, self.campaign)

    def test_the_import_name_is_added_to_every_contact(self):
        record = self._record()
        record.import_name = 'September PE List'
        record.save(update_fields=['import_name'])

        self._run(record)

        self.assertEqual(
            set(Contact.objects.values_list('import_name', flat=True)),
            {'September PE List'},
        )

    def test_every_imported_contact_is_added_to_the_chosen_list(self):
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        record = self._record()
        record.contact_list = contact_list
        record.save(update_fields=['contact_list'])

        self._run(record)

        self.assertEqual(
            set(contact_list.contacts.values_list('email', flat=True)),
            {'dana@acme.com', 'marcus@globex.com'},
        )

    def test_a_duplicate_contact_is_still_added_to_the_chosen_list(self):
        existing = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='dana@acme.com',
        )
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        record = self._record()
        record.contact_list = contact_list
        record.save(update_fields=['contact_list'])

        self._run(record)

        self.assertIn(existing, contact_list.contacts.all())

    def test_manual_duplicate_email_matching_is_case_insensitive(self):
        existing = Contact.objects.create(
            workspace=self.ws, name='Dana Reed', email='Dana@Acme.com',
        )
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')
        record = self._record()
        record.contact_list = contact_list
        record.save(update_fields=['contact_list'])

        self._run(record)

        self.assertIn(existing, contact_list.contacts.all())
        self.assertEqual(Contact.objects.filter(email__iexact='dana@acme.com').count(), 1)

    def test_no_campaign_does_not_fall_back_to_the_workspace_default(self):
        record = self._record(campaign=False)

        self._run(record)

        dana = Contact.objects.get(email='dana@acme.com')
        self.assertIsNone(dana.assigned_campaign)
        self.assertTrue(dana.skip_default_campaign)

    def test_joining_the_queue_waits_for_the_button_like_a_scraped_lead(self):
        self._run(self._record(queue_mode='join'))

        dana = Contact.objects.get(email='dana@acme.com')
        self.assertFalse(dana.sequence_started)
        self.assertEqual(dana.queue_priority, 0)

    def test_skipping_the_queue_starts_the_sequence_and_lifts_the_priority(self):
        self._run(self._record(queue_mode='skip'))

        dana = Contact.objects.get(email='dana@acme.com')
        self.assertTrue(dana.sequence_started)
        self.assertIsNotNone(dana.sequence_started_at)
        self.assertEqual(dana.queue_priority, 1)

    def test_nothing_is_emailed_by_the_import_itself(self):
        """Even skipping the queue only changes position — the drain sends."""
        from crm.models import EmailThread

        self._run(self._record(queue_mode='skip'))

        self.assertEqual(EmailThread.objects.count(), 0)

    def test_an_address_already_in_the_workspace_is_skipped(self):
        Contact.objects.create(workspace=self.ws, name='Dana Reed', email='dana@acme.com')

        record = self._run(self._record())

        self.assertEqual(record.imported, 1)
        self.assertEqual(record.skipped_dupe, 1)
        self.assertEqual(Contact.objects.filter(email='dana@acme.com').count(), 1)

    def test_the_same_address_twice_in_one_file_only_lands_once(self):
        record = self._run(self._record(
            'Name,Email\nDana Reed,dana@acme.com\nDana R,dana@acme.com\n',
            mapping={'0': 'name', '1': 'email'},
        ))

        self.assertEqual(record.imported, 1)
        self.assertEqual(record.skipped_dupe, 1)

    def test_the_same_person_in_another_workspace_is_not_a_duplicate(self):
        other, _ = _workspace('other')
        Contact.objects.create(workspace=other, name='Dana Reed', email='dana@acme.com')

        record = self._run(self._record())

        self.assertEqual(record.imported, 2)

    def test_an_undeliverable_address_is_left_out(self):
        record = self._run(self._record(), deliverable=False, status='invalid')

        self.assertEqual(record.imported, 0)
        self.assertEqual(record.skipped_email, 2)
        self.assertEqual(Contact.objects.count(), 0)

    def test_progress_is_published_after_each_rejected_row(self):
        record = self._record()
        calls = 0

        def reject(email):
            nonlocal calls
            calls += 1
            if calls == 2:
                progress = ManualImport.objects.get(pk=record.pk)
                self.assertEqual(progress.rows_seen, 1)
                self.assertEqual(progress.skipped_email, 1)
            return False, 'invalid'

        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')), \
             patch('crm.services.zerobounce.is_email_deliverable', side_effect=reject):
            run_manual_import(record.pk)

        record.refresh_from_db()
        self.assertEqual(record.status, 'done')

    def test_an_overlength_email_is_rejected_before_validation(self):
        email = f"{'a' * 244}@example.com"
        record = self._record(
            f'Name,Email\nDana Reed,{email}\n',
            mapping={'0': 'name', '1': 'email'},
        )

        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')), \
             patch('crm.services.zerobounce.is_email_deliverable') as validate:
            run_manual_import(record.pk)

        record.refresh_from_db()
        validate.assert_not_called()
        self.assertEqual(record.imported, 0)
        self.assertEqual(record.skipped_email, 1)
        self.assertEqual(Contact.objects.count(), 0)

    def test_a_row_without_an_email_is_not_imported_unvalidated(self):
        record = self._run(self._record(
            'Name,Email\nDana Reed,\n',
            mapping={'0': 'name', '1': 'email'},
        ))

        self.assertEqual(record.imported, 0)
        self.assertEqual(record.skipped_email, 1)
        self.assertEqual(Contact.objects.count(), 0)

    def test_a_row_with_no_name_is_counted_rather_than_imported_blank(self):
        record = self._run(self._record(
            'Name,Email\n,orphan@acme.com\nDana Reed,dana@acme.com\n',
            mapping={'0': 'name', '1': 'email'},
        ))

        self.assertEqual(record.imported, 1)
        self.assertEqual(record.skipped_no_name, 1)

    def test_an_exhausted_validator_stops_the_import_instead_of_binning_the_file(self):
        record = self._record()
        with patch('crm.services.zerobounce.usable',
                   return_value=(False, 'ZeroBounce has 0 credits left.')):
            run_manual_import(record.pk)
        record.refresh_from_db()

        self.assertEqual(record.status, 'failed')
        self.assertIn('credits', record.error)
        self.assertEqual(Contact.objects.count(), 0)

    def test_a_validator_that_stops_answering_mid_file_stops_the_import(self):
        rows = 'Name,Email\n' + ''.join(
            f'Lead {i},lead{i}@acme.com\n' for i in range(40))
        record = self._record(rows, mapping={'0': 'name', '1': 'email'})

        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')), \
             patch('crm.services.zerobounce.is_email_deliverable',
                   return_value=(False, 'unknown')):
            run_manual_import(record.pk)
        record.refresh_from_db()

        self.assertEqual(record.status, 'failed')
        self.assertIn('stopped answering', record.error)

    def test_a_headerless_file_does_not_lose_its_first_lead(self):
        record = self._run(self._record(
            'Dana Reed,dana@acme.com\nMarcus Hale,marcus@globex.com\n',
            has_header=False, mapping={'0': 'name', '1': 'email'},
        ))

        self.assertEqual(record.imported, 2)
        self.assertTrue(Contact.objects.filter(name='Dana Reed').exists())

    def test_the_counters_add_up_to_the_rows_that_were_read(self):
        Contact.objects.create(workspace=self.ws, name='Dana Reed', email='dana@acme.com')
        record = self._run(self._record())

        self.assertEqual(record.rows_seen, 2)
        self.assertEqual(
            record.imported + record.skipped_dupe + record.skipped_email
            + record.skipped_no_name,
            record.rows_seen,
        )

    def test_with_no_validator_configured_nothing_is_imported_unchecked(self):
        """
        A second door into the hopper that skips address checking when the key
        happens to be missing would be a way to undo the ramp by uploading a
        file. It stops, the same as a scraped import does.
        """
        record = self._record()
        with override_settings(ZERO_BOUNCE_API_KEY=''):
            run_manual_import(record.pk)
        record.refresh_from_db()

        self.assertEqual(record.status, 'failed')
        self.assertIn('not configured', record.error)
        self.assertEqual(Contact.objects.count(), 0)


class HopperOrderTests(TestCase):
    """The whole point of skipping the queue is what the drain picks first."""

    def setUp(self):
        self.ws, self.user = _workspace('order')

    def _lead(self, name, priority=0):
        return Contact.objects.create(
            workspace=self.ws, name=name, email=f'{name.lower()}@example.com',
            stage='hopper', sequence_started=True, queue_priority=priority,
        )

    def test_a_queue_jumper_goes_before_leads_that_were_there_first(self):
        for i in range(3):
            self._lead(f'Old{i}')
        self._lead('Jumper', priority=1)

        ordered = list(
            Contact.objects
            .filter(workspace=self.ws, stage='hopper', sequence_started=True)
            .order_by('-queue_priority', 'created_at')
            .values_list('name', flat=True)
        )
        self.assertEqual(ordered[0], 'Jumper')

    def test_jumping_the_queue_does_not_send_more_than_the_cap_allows(self):
        from crm.services import hopper

        for i in range(5):
            self._lead(f'Old{i}')
        for i in range(5):
            self._lead(f'New{i}', priority=1)

        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.resend_api_key = 'x'
        cfg.save(update_fields=['resend_api_key'])

        with patch('crm.views._maybe_send_outreach', return_value=(True, 'sent')):
            result = hopper.drain(self.ws, limit=3)

        self.assertEqual(result['sent'], 3)
        # The three that went are the jumpers, and the rest are still waiting.
        self.assertEqual(
            set(Contact.objects.filter(stage='cold_lead')
                .values_list('name', flat=True)),
            {'New0', 'New1', 'New2'},
        )


@override_settings(MEDIA_ROOT=_MEDIA, ZERO_BOUNCE_API_KEY='zb-key')
class EndpointTests(TestCase):

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.ws, self.user = _workspace('api')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Casa', status='active')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _upload(self, text=SAMPLE, name='leads.csv'):
        return self.client.post('/api/manual-import/upload/', {'file': _csv(text, name)})

    def test_uploading_answers_with_a_preview_and_a_guess(self):
        data = self._upload().json()

        self.assertEqual(data['columns'][0], 'Full Name')
        self.assertEqual(data['rows_total'], 2)
        self.assertEqual(data['sample'][0][0], 'Dana Reed')
        self.assertEqual(data['mapping']['1'], 'email')

    def test_uploading_imports_nothing_on_its_own(self):
        self._upload()

        self.assertEqual(Contact.objects.count(), 0)
        self.assertEqual(ManualImport.objects.get().status, 'mapping')

    def test_a_file_that_cannot_be_read_says_so(self):
        response = self.client.post(
            '/api/manual-import/upload/',
            {'file': SimpleUploadedFile('deck.pdf', b'%PDF-1.4')},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('.csv', response.json()['error'])

    def test_turning_the_header_off_re_reads_the_file(self):
        pk = self._upload().json()['id']

        data = self.client.post(
            f'/api/manual-import/{pk}/preview/',
            data=json.dumps({'has_header': False}),
            content_type='application/json',
        ).json()

        self.assertEqual(data['columns'], ['Column 1', 'Column 2', 'Column 3', 'Column 4'])
        self.assertEqual(data['rows_total'], 3)

    def test_preview_preserves_the_mapping_sent_by_the_page(self):
        pk = self._upload().json()['id']

        data = self.client.post(
            f'/api/manual-import/{pk}/preview/',
            data=json.dumps({
                'has_header': False,
                'mapping': {'0': 'name', '1': 'email', '2': 'company'},
            }),
            content_type='application/json',
        ).json()

        self.assertEqual(data['mapping'], {'0': 'name', '1': 'email', '2': 'company'})

    def _start(self, pk, **overrides):
        payload = {
            'mapping': {'0': 'name', '1': 'email', '2': 'phone'},
            'queue_mode': 'join',
            'campaign_id': self.campaign.pk,
            'import_name': 'September PE List',
        }
        payload.update(overrides)
        return self.client.post(
            f'/api/manual-import/{pk}/start/',
            data=json.dumps(payload), content_type='application/json',
        )

    def test_starting_without_a_name_column_is_refused(self):
        pk = self._upload().json()['id']

        response = self._start(pk, mapping={'1': 'email'})

        self.assertEqual(response.status_code, 400)
        self.assertIn('Name', response.json()['error'])

    def test_starting_without_an_email_column_is_refused(self):
        pk = self._upload().json()['id']

        response = self._start(pk, mapping={'0': 'name'})

        self.assertEqual(response.status_code, 400)
        self.assertIn('Email', response.json()['error'])

    def test_starting_without_a_queue_choice_is_refused(self):
        pk = self._upload().json()['id']

        response = self._start(pk, queue_mode='')

        self.assertEqual(response.status_code, 400)

    def test_another_workspaces_campaign_cannot_be_assigned(self):
        other, _ = _workspace('other')
        theirs = Campaign.objects.create(workspace=other, name='Theirs')
        pk = self._upload().json()['id']

        response = self._start(pk, campaign_id=theirs.pk)

        self.assertEqual(response.status_code, 400)

    def test_starting_records_the_choices_and_runs_the_import(self):
        pk = self._upload().json()['id']
        contact_list = ContactList.objects.create(workspace=self.ws, name='Founders')

        with patch('crm.tasks.run_manual_import') as task, \
             patch('threading.Thread') as thread:
            response = self._start(
                pk, queue_mode='skip', import_name='September PE List',
                list_id=contact_list.pk,
            )
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs['args'], (pk,))
        self.assertIs(thread.call_args.kwargs['target'], task)

        self.assertEqual(response.status_code, 200)
        record = ManualImport.objects.get(pk=pk)
        self.assertEqual(record.status, 'importing')
        self.assertEqual(record.import_name, 'September PE List')
        self.assertEqual(record.queue_mode, 'skip')
        self.assertEqual(record.campaign, self.campaign)
        self.assertEqual(record.contact_list, contact_list)
        self.assertEqual(record.mapping, {'0': 'name', '1': 'email', '2': 'phone'})

    def test_another_workspaces_list_cannot_be_assigned(self):
        other, _ = _workspace('other-list')
        theirs = ContactList.objects.create(workspace=other, name='Theirs')
        pk = self._upload().json()['id']

        response = self._start(pk, list_id=theirs.pk)

        self.assertEqual(response.status_code, 400)

    def test_start_rejects_non_object_json(self):
        pk = self._upload().json()['id']

        response = self.client.post(
            f'/api/manual-import/{pk}/start/',
            data=json.dumps([]),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_start_rejects_non_scalar_list_id(self):
        pk = self._upload().json()['id']

        response = self._start(pk, list_id={})

        self.assertEqual(response.status_code, 400)

    def test_starting_without_an_import_name_is_refused(self):
        pk = self._upload().json()['id']

        response = self._start(pk, import_name='')

        self.assertEqual(response.status_code, 400)
        self.assertIn('Import name', response.json()['error'])

    def test_none_campaign_is_stored_as_no_campaign(self):
        pk = self._upload().json()['id']

        with patch('threading.Thread'):
            response = self._start(
                pk, import_name='September PE List', campaign_id=None,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(ManualImport.objects.get(pk=pk).campaign)

    def test_status_reports_the_breakdown(self):
        pk = self._upload().json()['id']
        ManualImport.objects.filter(pk=pk).update(
            status='done', imported=7, skipped_dupe=2, skipped_email=1)

        data = self.client.get(f'/api/manual-import/{pk}/status/').json()

        self.assertEqual(data['status'], 'done')
        self.assertEqual(data['imported'], 7)
        self.assertEqual(data['skipped_dupe'], 2)
        self.assertEqual(data['skipped_email'], 1)

    def test_another_workspace_cannot_reach_this_import(self):
        pk = self._upload().json()['id']

        outsider, user = _workspace('outsider')
        self.client.force_login(user)
        session = self.client.session
        session['active_workspace_id'] = outsider.pk
        session.save()

        self.assertEqual(self.client.get(f'/api/manual-import/{pk}/status/').status_code, 404)
        self.assertEqual(self._start(pk).status_code, 404)


class RenderTests(TestCase):
    """Manual imports have their own page without losing the mapping workflow."""

    def setUp(self):
        self.ws, self.user = _workspace('render')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_the_advanced_search_page_does_not_carry_manual_import(self):
        html = self.client.get('/leads/advanced-search/').content.decode()

        self.assertNotIn('Manual Load', html)
        self.assertNotIn('id="ml-file"', html)

    def test_the_import_page_carries_the_mapping_workflow(self):
        html = self.client.get('/leads/import/').content.decode()

        self.assertIn('Import Contacts', html)
        self.assertIn('id="ml-file"', html)
        self.assertIn('Next in line', html)
        self.assertIn('End of line', html)
        self.assertNotIn('Skip the queue', html)
        self.assertNotIn('Join the queue', html)
        self.assertIn('Every address is checked with ZeroBounce first', html)

    def test_the_field_list_reaches_the_import_page(self):
        html = self.client.get('/leads/import/').content.decode()

        for key, _ in tabular.FIELDS:
            self.assertIn(f"key: '{key}'", html)

    def test_the_import_page_names_the_import_and_offers_no_campaign(self):
        html = self.client.get('/leads/import/').content.decode()

        self.assertIn('id="ml-import-name"', html)
        self.assertIn('<option value="">None</option>', html)

    def test_import_name_is_searchable_on_the_hopper_page(self):
        Contact.objects.create(
            workspace=self.ws,
            name='Dana Reed',
            email='dana@example.com',
            stage='hopper',
            import_name='September PE List',
        )

        html = self.client.get('/contacts/hopper/').content.decode()

        self.assertIn('September PE List', html)

    def test_the_main_navigation_links_to_imports(self):
        html = self.client.get('/').content.decode()

        self.assertIn('href="/leads/search/"', html)
        self.assertIn('>Find leads</a>', html)

    def test_the_last_import_is_embedded_as_safe_json(self):
        ManualImport.objects.create(
            workspace=self.ws,
            user=self.user,
            filename='</script><script>alert(1)</script>.csv',
            status='done',
        )

        html = self.client.get('/leads/import/').content.decode()

        self.assertNotIn('</script><script>alert(1)</script>', html)
        self.assertIn(r'\u003C/script\u003E', html)

    def test_an_emailed_row_is_validated_before_its_contact_is_created(self):
        record = ManualImport.objects.create(
            workspace=self.ws,
            user=self.user,
            filename='leads.csv',
            upload=_csv('Name,Email,Phone\nDana Reed,dana@acme.com,+14155552671\n'),
            mapping={'0': 'name', '1': 'email', '2': 'phone'},
        )

        def validator(email):
            self.assertEqual(email, 'dana@acme.com')
            self.assertFalse(Contact.objects.filter(workspace=self.ws, email=email).exists())
            return True, 'valid'

        with patch('crm.services.zerobounce.usable', return_value=(True, 'ok')), \
             patch('crm.services.zerobounce.is_email_deliverable', side_effect=validator):
            run_manual_import(record.pk)

        self.assertTrue(Contact.objects.filter(workspace=self.ws, email='dana@acme.com').exists())
