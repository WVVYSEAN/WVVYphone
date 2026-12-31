"""
Tests for designed-email storage, the client preview, and review sign-off.
Run with: python manage.py test crm.tests.test_email_preview
"""
import json
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from crm.models import Campaign, EmailVariant, Workspace, WorkspaceMembership

User = get_user_model()

# A miniature stand-in for a built email: a full document, so the tests exercise
# the same shape the real export produces.
DESIGNED_HTML = (
    '<!DOCTYPE html><html><head><title>t</title></head>'
    '<body><table><tr><td>The architects behind Casa by Pend.</td></tr></table></body></html>'
)
DESIGNED_TEXT = 'The architects behind Casa by Pend.\n\nZozaya Arquitectos.\n'


def _make_workspace(name='Preview WS'):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _make_designed_variant(campaign, label='01-a'):
    return EmailVariant.objects.create(
        campaign=campaign, workspace=campaign.workspace, label=label,
        subject_line='The architects behind Casa by Pend.',
        body=DESIGNED_TEXT, body_html=DESIGNED_HTML,
        preheader='Zozaya Arquitectos and the design approach.',
        status='paused',
    )


class DesignedVariantTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('designed')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')

    def test_designed_flag_distinguishes_html_from_typed(self):
        designed = _make_designed_variant(self.campaign)
        typed = EmailVariant.objects.create(
            campaign=self.campaign, workspace=self.ws, label='typed',
            subject_line='Hello', body='Just text',
        )
        self.assertTrue(designed.is_designed)
        self.assertFalse(typed.is_designed)

    def test_send_keeps_html_and_text_as_separate_parts(self):
        """
        The whole point of body_html: the text/plain part must stay text. Sending
        markup as the plain-text alternative reads as gibberish to anyone whose
        client shows text and counts against spam scoring.
        """
        from crm.views import _variant_email_parts

        variant = _make_designed_variant(self.campaign)
        contact = self.ws.contacts.create(name='Dana Reed', email='dana@example.com') \
            if hasattr(self.ws, 'contacts') else None
        if contact is None:
            from crm.models import Contact
            contact = Contact.objects.create(workspace=self.ws, name='Dana Reed', email='dana@example.com')

        html, text = _variant_email_parts(variant, contact, self.ws)
        self.assertIn('<!DOCTYPE html>', html)
        self.assertEqual(text, DESIGNED_TEXT)
        self.assertNotIn('<table>', text)

    def test_typed_variant_still_converts_newlines_for_html(self):
        from crm.models import Contact
        from crm.views import _variant_email_parts

        variant = EmailVariant.objects.create(
            campaign=self.campaign, workspace=self.ws, label='typed',
            subject_line='Hi', body='Line one\nLine two',
        )
        contact = Contact.objects.create(workspace=self.ws, name='Dana', email='d@example.com')

        html, text = _variant_email_parts(variant, contact, self.ws)
        self.assertIn('<br>', html)
        self.assertEqual(text, 'Line one\nLine two')

    def test_tracking_pixel_lands_inside_the_document(self):
        """
        Appending after </html> puts the pixel outside the document, where some
        clients surface it as stray content at the end of the email.
        """
        from crm.views import _inject_tracking_pixel

        result = _inject_tracking_pixel(DESIGNED_HTML, 'https://wvvy.pro/t/abc/')
        self.assertIn('https://wvvy.pro/t/abc/', result)
        self.assertLess(result.index('/t/abc/'), result.index('</body>'))
        self.assertTrue(result.rstrip().endswith('</html>'))

    def test_tracking_pixel_still_appends_to_a_fragment(self):
        from crm.views import _inject_tracking_pixel

        result = _inject_tracking_pixel('<p>hi</p>', 'https://wvvy.pro/t/xyz/')
        self.assertTrue(result.endswith('/>'))
        self.assertIn('/t/xyz/', result)


class PreviewPageTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('preview')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        self.variant = _make_designed_variant(self.campaign)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_preview_page_lists_every_email(self):
        response = self.client.get(f'/campaigns/{self.campaign.pk}/preview/')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('The architects behind Casa by Pend.', body)
        self.assertIn(f'/variants/{self.variant.pk}/rendered/', body)
        # The plain-text alternative is shown, not just the design.
        self.assertIn('Zozaya Arquitectos.', body)

    def test_rendered_view_serves_the_email_document_framable(self):
        response = self.client.get(f'/variants/{self.variant.pk}/rendered/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('<!DOCTYPE html>', response.content.decode())
        # Without this the site's default DENY blocks our own preview iframe.
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')

    def test_rendered_view_is_scoped_to_the_workspace(self):
        other_ws, other_user = _make_workspace('intruder')
        other_campaign = Campaign.objects.create(workspace=other_ws, name='Theirs')
        theirs = _make_designed_variant(other_campaign, label='theirs')

        response = self.client.get(f'/variants/{theirs.pk}/rendered/')
        self.assertEqual(response.status_code, 404)

    def test_each_email_offers_a_test_send_to_the_team(self):
        teammate = User.objects.create_user(username='cole', email='cole@test.com', password='x',
                                            first_name='Cole', last_name='Keeton')
        WorkspaceMembership.objects.create(workspace=self.ws, user=teammate, role='member')
        outsider = User.objects.create_user(username='out', email='out@test.com', password='x',
                                            first_name='Out', last_name='Sider')
        other_ws, _ = _make_workspace('elsewhere')
        WorkspaceMembership.objects.create(workspace=other_ws, user=outsider, role='member')

        body = self.client.get(f'/campaigns/{self.campaign.pk}/preview/').content.decode()

        self.assertIn(f'id="trigger-to-{self.variant.pk}"', body)
        self.assertIn('>Trigger email</button>', body)
        self.assertIn('<option value="cole@test.com">Cole Keeton</option>', body)
        # The viewer is preselected, and nobody outside the workspace is offered.
        self.assertIn('<option value="preview@test.com" selected>', body)
        self.assertNotIn('out@test.com', body)
        self.assertIn(f"/api/campaigns/{self.campaign.pk}/send-test/", body)

    def test_triggering_sends_a_test_of_that_email_to_the_member(self):
        from unittest.mock import patch
        from crm.models import HeatSettings
        cfg = HeatSettings.get_for_workspace(self.ws)
        cfg.resend_api_key = 're_test'
        cfg.from_email = 'hello@casa.com'
        cfg.save()

        with patch('crm.services.resend.send', return_value={'id': 'x'}) as send:
            response = self.client.post(
                f'/api/campaigns/{self.campaign.pk}/send-test/',
                json.dumps({'email': 'preview@test.com', 'variant_id': self.variant.pk}),
                content_type='application/json')

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(send.call_args.kwargs['to'], ['preview@test.com'])
        self.assertTrue(send.call_args.kwargs['subject'].startswith('[Test] '))

    def test_preview_requires_login(self):
        self.client.logout()
        response = self.client.get(f'/campaigns/{self.campaign.pk}/preview/')
        self.assertEqual(response.status_code, 302)


class ReviewEndpointTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('review')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        self.variant = _make_designed_variant(self.campaign)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _post(self, payload):
        return self.client.post(
            f'/api/variants/{self.variant.pk}/review/',
            data=json.dumps(payload), content_type='application/json',
        )

    def test_approve_records_who_and_when(self):
        response = self._post({'status': 'approved', 'comment': 'Looks great'})
        self.assertEqual(response.status_code, 200)

        self.variant.refresh_from_db()
        self.assertEqual(self.variant.review_status, 'approved')
        self.assertEqual(self.variant.review_comment, 'Looks great')
        self.assertIsNotNone(self.variant.reviewed_at)
        self.assertEqual(self.variant.reviewed_by, self.user.email)
        self.assertEqual(self.campaign.activity_logs.count(), 1)

    def test_change_request_needs_a_note(self):
        response = self._post({'status': 'changes_requested', 'comment': '   '})
        self.assertEqual(response.status_code, 400)

        self.variant.refresh_from_db()
        self.assertEqual(self.variant.review_status, 'pending')

    def test_unknown_status_is_rejected(self):
        self.assertEqual(self._post({'status': 'looks_fine'}).status_code, 400)

    def test_review_is_scoped_to_the_workspace(self):
        other_ws, _ = _make_workspace('other')
        other_campaign = Campaign.objects.create(workspace=other_ws, name='Theirs')
        theirs = _make_designed_variant(other_campaign, label='theirs')

        response = self.client.post(
            f'/api/variants/{theirs.pk}/review/',
            data=json.dumps({'status': 'approved'}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)


class ImportCommandTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('import')

    def _write_export(self, subject='The architects behind Casa by Pend.', html=DESIGNED_HTML):
        payload = {
            'generatedAt': '2026-08-04T00:00:00.000Z',
            'campaign': {'slug': 'casa-series', 'name': 'CASA by Pend — the letters'},
            'emails': [{
                'id': '01-a', 'label': '01-a · track A · day 0 — the architects',
                'day': 0, 'track': 'A',
                'subject': subject, 'preheader': 'Zozaya Arquitectos.',
                'html': html, 'text': DESIGNED_TEXT,
            }],
        }
        path = Path(tempfile.mkdtemp()) / 'export.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def test_import_creates_campaign_and_variant(self):
        call_command('import_designed_emails', str(self._write_export()), workspace=self.ws.pk)

        campaign = Campaign.objects.get(workspace=self.ws)
        variant = campaign.variants.get()
        self.assertEqual(variant.body_html, DESIGNED_HTML)
        self.assertEqual(variant.body, DESIGNED_TEXT)
        self.assertEqual(variant.preheader, 'Zozaya Arquitectos.')
        # Paused by default: an import must not put unreviewed email into rotation.
        self.assertEqual(variant.status, 'paused')

    def test_reimport_updates_in_place_rather_than_duplicating(self):
        path = self._write_export()
        call_command('import_designed_emails', str(path), workspace=self.ws.pk)
        call_command('import_designed_emails', str(path), workspace=self.ws.pk)

        campaign = Campaign.objects.get(workspace=self.ws)
        self.assertEqual(campaign.variants.count(), 1)
        self.assertEqual(Campaign.objects.filter(workspace=self.ws).count(), 1)

    def test_unchanged_reimport_preserves_approval(self):
        path = self._write_export()
        call_command('import_designed_emails', str(path), workspace=self.ws.pk)

        variant = EmailVariant.objects.get()
        variant.review_status = 'approved'
        variant.save(update_fields=['review_status'])

        call_command('import_designed_emails', str(path), workspace=self.ws.pk)
        variant.refresh_from_db()
        self.assertEqual(variant.review_status, 'approved')

    def test_changed_content_withdraws_a_previous_approval(self):
        """
        An approval describes the email that was approved. If the content moves,
        carrying the approval forward would mark unreviewed copy as signed off.
        """
        call_command('import_designed_emails', str(self._write_export()), workspace=self.ws.pk)

        variant = EmailVariant.objects.get()
        variant.review_status = 'approved'
        variant.review_comment = 'Approved on the call'
        variant.save(update_fields=['review_status', 'review_comment'])

        revised = self._write_export(html=DESIGNED_HTML.replace('architects', 'designers'))
        call_command('import_designed_emails', str(revised), workspace=self.ws.pk)

        variant.refresh_from_db()
        self.assertEqual(variant.review_status, 'pending')
        self.assertEqual(variant.review_comment, '')

    def test_missing_text_part_is_refused(self):
        from django.core.management.base import CommandError

        payload = {
            'campaign': {'name': 'CASA'},
            'emails': [{'label': 'x', 'subject': 's', 'html': DESIGNED_HTML, 'text': ''}],
        }
        path = Path(tempfile.mkdtemp()) / 'export.json'
        path.write_text(json.dumps(payload), encoding='utf-8')

        with self.assertRaises(CommandError):
            call_command('import_designed_emails', str(path), workspace=self.ws.pk)


class ImportSequenceStructureTests(TestCase):
    """
    A designed sequence has to arrive as a sequence. Before the export's day and
    track were read, every variant landed on step 1 and the round-robin was free to
    send the closing letter first.
    """

    def setUp(self):
        self.ws, self.user = _make_workspace('import-seq')

    def _write(self, emails, name='Casa Arco — drip'):
        payload = {'campaign': {'slug': 'arco', 'name': name}, 'emails': emails}
        path = Path(tempfile.mkdtemp()) / 'export.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def _entry(self, ident, day, track=None):
        return {
            'id': ident, 'label': f'{ident} — subject', 'day': day, 'track': track,
            'subject': f'Subject {ident}', 'preheader': 'p',
            'html': DESIGNED_HTML, 'text': DESIGNED_TEXT,
        }

    def _import(self, emails, **kwargs):
        call_command('import_designed_emails', str(self._write(emails)),
                     workspace=self.ws.pk, **kwargs)
        return {v.label.split(' ')[0]: v for v in EmailVariant.objects.all()}

    def test_days_become_steps_and_gaps(self):
        variants = self._import([
            self._entry('01-a', 0, 'A'),
            self._entry('01-b', 0, 'B'),
            self._entry('02', 7),
            self._entry('03', 14),
        ])

        # Emails sharing a day share a step: that is what an A/B pair is.
        self.assertEqual(variants['01-a'].step_number, 1)
        self.assertEqual(variants['01-b'].step_number, 1)
        self.assertEqual(variants['02'].step_number, 2)
        self.assertEqual(variants['03'].step_number, 3)

        # Cumulative days 0/7/14 are gaps of 0/7/7.
        self.assertEqual(variants['01-a'].delay_days, 0)
        self.assertEqual(variants['02'].delay_days, 7)
        self.assertEqual(variants['03'].delay_days, 7)

    def test_tracks_are_stored_lower_case(self):
        """
        The engine assigns a contact's track itself. If the case does not match what
        is on the variants, no step ever resolves and the contact stalls.
        """
        variants = self._import([self._entry('01-a', 0, 'A'), self._entry('01-b', 0, 'B')])

        self.assertEqual(variants['01-a'].track, 'a')
        self.assertEqual(variants['01-b'].track, 'b')

    def test_shared_steps_carry_no_track(self):
        variants = self._import([self._entry('01-a', 0, 'A'), self._entry('02', 7)])

        self.assertEqual(variants['02'].track, '')

    def test_uneven_cadence_is_preserved(self):
        variants = self._import([
            self._entry('01', 0), self._entry('02', 3), self._entry('03', 30),
        ])

        self.assertEqual(
            [variants['01'].delay_days, variants['02'].delay_days, variants['03'].delay_days],
            [0, 3, 27],
        )

    def test_export_without_days_stays_a_single_step_ab_test(self):
        """Older exports carry no day, and must keep behaving as one round-robin touch."""
        variants = self._import([self._entry('01-a', None, 'A'), self._entry('01-b', None, 'B')])

        self.assertEqual({v.step_number for v in variants.values()}, {1})
        self.assertEqual({v.delay_days for v in variants.values()}, {0})

    def test_reimport_keeps_timing_retuned_in_the_ui(self):
        """
        The campaign screen exists so someone can set the cadence. A later content
        fix must not quietly undo that.
        """
        emails = [self._entry('01', 0), self._entry('02', 7)]
        path = self._write(emails)
        call_command('import_designed_emails', str(path), workspace=self.ws.pk)

        second = EmailVariant.objects.get(label__startswith='02')
        second.delay_days = 21
        second.save(update_fields=['delay_days'])

        call_command('import_designed_emails', str(path), workspace=self.ws.pk)
        second.refresh_from_db()
        self.assertEqual(second.delay_days, 21)

    def test_reset_timing_takes_the_export_cadence(self):
        emails = [self._entry('01', 0), self._entry('02', 7)]
        path = self._write(emails)
        call_command('import_designed_emails', str(path), workspace=self.ws.pk)

        second = EmailVariant.objects.get(label__startswith='02')
        second.delay_days = 21
        second.save(update_fields=['delay_days'])

        call_command('import_designed_emails', str(path), workspace=self.ws.pk,
                     reset_timing=True)
        second.refresh_from_db()
        self.assertEqual(second.delay_days, 7)

    def test_reimport_corrects_a_step_number_that_moved(self):
        """Structure follows the export: the design decides the order, not the CRM."""
        call_command('import_designed_emails',
                     str(self._write([self._entry('01', 0), self._entry('02', 7)])),
                     workspace=self.ws.pk)

        # The designer inserts a new letter between the two.
        call_command('import_designed_emails',
                     str(self._write([
                         self._entry('01', 0), self._entry('01-b', 4), self._entry('02', 7),
                     ])),
                     workspace=self.ws.pk)

        self.assertEqual(EmailVariant.objects.get(label__startswith='02 ').step_number, 3)
