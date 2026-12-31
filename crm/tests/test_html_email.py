"""
Tests for turning an uploaded HTML mockup into a sendable email variant.
Run with: python manage.py test crm.tests.test_html_email
"""
import base64
import io
import shutil
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from crm.models import Campaign, PdfEmailImport, Workspace, WorkspaceMembership
from crm.services import html_email
from crm.services.pdf_email import ConversionError

User = get_user_model()

_MEDIA = tempfile.mkdtemp(prefix='htmlemail-test-')


def _make_workspace(name='HTML WS'):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _image(fmt='PNG', size=(40, 20), colour=(200, 40, 40), mode='RGB'):
    from PIL import Image

    buf = io.BytesIO()
    Image.new(mode, size, colour).save(buf, format=fmt)
    return buf.getvalue()


def _data_uri(data, mime='png'):
    return f'data:image/{mime};base64,' + base64.b64encode(data).decode()


def _mockup(logo=None, footer=None, extra=''):
    """Shaped like what a designer hands over: tables, a <style> block, data: images."""
    logo = logo or _data_uri(_image())
    footer = footer or logo
    return f"""<!DOCTYPE html>
<!--
  SUBJECT: Your brand called. It wants a glow-up.
  PREHEADER: An unsolicited portfolio, delivered with confidence.
-->
<html><head><meta charset="utf-8"><title>Mockup</title>
<style>
  .headline {{ color: #ff3366; font-size: 32px; }}
  @media (max-width: 620px) {{ .col {{ width: 100% !important; }} }}
</style></head>
<body style="margin:0">
<div style="display:none;max-height:0;overflow:hidden">An unsolicited portfolio, delivered with confidence.</div>
<table role="presentation" width="600" cellpadding="0" cellspacing="0">
  <tr><td class="col"><img src="{logo}" width="200" alt="WVVY"></td></tr>
  <tr><td><h1 class="headline">Hello {{{{first_name}}}}</h1></td></tr>
  <tr><td><a href="https://wvvy.pro/work">See the work</a></td></tr>
  <tr><td><a href="{{{{unsubscribe_url}}}}">Unsubscribe</a></td></tr>
  <tr><td><img src="{footer}" width="80" alt="logo"></td></tr>
  {extra}
</table>
</body></html>"""


_FLEX_MOCKUP = """<!DOCTYPE html><html><head><title>Flex one</title></head><body>
<div style="display:flex;gap:20px"><div>Left column</div><div>Right column</div></div>
<p><a href="{{unsubscribe_url}}">Unsubscribe</a></p>
</body></html>"""

_REBUILT = """```html
<!DOCTYPE html>
<!-- conversion-notes: the gap between columns is approximated with padding -->
<html><head><meta charset="utf-8"></head><body>
<table role="presentation" width="600" cellpadding="0" cellspacing="0"><tr>
<td width="300">Left column</td><td width="300">Right column</td></tr>
<tr><td colspan="2"><a href="{{unsubscribe_url}}">Unsubscribe</a></td></tr></table>
</body></html>
```"""


def _fake_claude(text, stop_reason='end_turn'):
    """An anthropic.Anthropic stand-in whose streamed reply is `text`."""
    block = MagicMock(type='text', text=text)
    response = MagicMock(content=[block], stop_reason=stop_reason)
    stream = MagicMock()
    stream.__enter__.return_value.get_final_message.return_value = response
    client = MagicMock()
    client.messages.stream.return_value = stream
    return MagicMock(return_value=client)


class ReadingTheUploadTests(TestCase):

    def test_utf8_with_a_byte_order_mark_is_read(self):
        text = html_email.decode('<html><body>Café</body></html>'.encode('utf-8-sig'))
        self.assertTrue(text.startswith('<html>'))
        self.assertIn('Café', text)

    def test_windows_encoded_files_are_read(self):
        text = html_email.decode('<p>“quoted”</p>'.encode('cp1252'))
        self.assertIn('“quoted”', text)

    def test_empty_and_markup_free_files_are_refused(self):
        with self.assertRaises(ConversionError):
            html_email.decode(b'')
        with self.assertRaises(ConversionError):
            html_email.decode(b'just some words, no markup')


class EmbeddedImageTests(TestCase):

    def test_data_uris_are_lifted_out_and_the_same_picture_is_hosted_once(self):
        html, images = html_email.lift_images(_mockup())
        self.assertNotIn('data:image', html)
        self.assertEqual(len(images), 1)
        self.assertEqual(html.count(html_email._TOKEN.format(0)), 2)
        self.assertEqual(images[0]['ext'], 'png')

    def test_placed_urls_replace_the_placeholders(self):
        html, _ = html_email.lift_images(_mockup(footer=_data_uri(_image('JPEG'), 'jpeg')))
        html = html_email.place_images(html, ['https://x/a.png', 'https://x/b.jpg'])
        self.assertIn('src="https://x/a.png"', html)
        self.assertIn('src="https://x/b.jpg"', html)
        self.assertNotIn('__wvvy_image_', html)

    def test_oversized_images_are_scaled_to_twice_the_column(self):
        _, images = html_email.lift_images(_data_uri(_image('JPEG', (3000, 1500)), 'jpeg'))
        self.assertEqual((images[0]['width'], images[0]['height']), (1200, 600))

    def test_webp_is_converted_because_outlook_cannot_show_it(self):
        _, images = html_email.lift_images(_data_uri(_image('WEBP'), 'webp'))
        self.assertEqual(images[0]['ext'], 'jpg')

    def test_a_transparent_image_stays_png(self):
        data = _image('WEBP', mode='RGBA', colour=(0, 0, 0, 0))
        _, images = html_email.lift_images(_data_uri(data, 'webp'))
        self.assertEqual(images[0]['ext'], 'png')

    def test_animated_gifs_are_left_untouched(self):
        from PIL import Image

        buf = io.BytesIO()
        frames = [Image.new('P', (1600, 10), i) for i in range(3)]
        frames[0].save(buf, format='GIF', save_all=True, append_images=frames[1:])
        data = buf.getvalue()
        _, images = html_email.lift_images(_data_uri(data, 'gif'))
        self.assertEqual(images[0]['data'], data)
        self.assertEqual(images[0]['ext'], 'gif')

    def test_an_unreadable_image_is_left_in_place_rather_than_lost(self):
        uri = 'data:image/png;base64,' + base64.b64encode(b'not an image').decode()
        html, images = html_email.lift_images(f'<img src="{uri}">')
        self.assertEqual(images, [])
        self.assertIn(uri, html)


class MetaTests(TestCase):

    def test_subject_and_preheader_come_from_the_designer_comment(self):
        subject, preheader = html_email.read_meta(_mockup())
        self.assertEqual(subject, 'Your brand called. It wants a glow-up.')
        self.assertEqual(preheader, 'An unsolicited portfolio, delivered with confidence.')

    def test_title_and_hidden_div_are_the_fallbacks(self):
        html = ('<html><head><title>Big news</title></head><body>'
                '<span style="display: none">Peek&nbsp;inside</span><table></table></body></html>')
        self.assertEqual(html_email.read_meta(html), ('Big news', 'Peek inside'))


class StyleAndCheckTests(TestCase):

    def test_class_rules_are_inlined_and_media_queries_kept(self):
        html = html_email.inline_styles(_mockup())
        self.assertRegex(html, r'<h1[^>]*style="[^"]*color: ?#ff3366')
        self.assertIn('@media', html)
        self.assertIn('{{first_name}}', html)

    def test_a_table_mockup_has_no_layout_problems(self):
        problems, warnings = html_email.check(_mockup())
        self.assertEqual(problems, [])
        self.assertFalse(any('unsubscribe' in w for w in warnings))

    def test_flexbox_is_a_layout_problem(self):
        problems, _ = html_email.check(_FLEX_MOCKUP)
        self.assertTrue(any('flexbox' in p for p in problems))
        self.assertTrue(any('no table structure' in p for p in problems))

    def test_missing_unsubscribe_and_local_images_are_warned_about(self):
        html = '<html><body><table><tr><td><img src="images/hero.png"></td></tr></table></body></html>'
        _, warnings = html_email.check(html)
        joined = ' '.join(warnings)
        self.assertIn('unsubscribe', joined)
        self.assertIn("designer's computer", joined)
        self.assertIn('no width attribute', joined)


class PlainTextTests(TestCase):

    def test_hidden_preheader_is_left_out_and_links_are_spelt_out(self):
        text = html_email.html_to_text(_mockup())
        self.assertNotIn('An unsolicited portfolio', text)
        self.assertIn('Hello {{first_name}}', text)
        self.assertIn('See the work (https://wvvy.pro/work)', text)
        self.assertIn('Unsubscribe ({{unsubscribe_url}})', text)
        self.assertNotIn('<', text)

    def test_linked_images_read_as_their_alt_text(self):
        text = html_email.html_to_text(
            '<table><tr><td><a href="https://wvvy.pro"><img src="x.png" alt="WVVY"></a></td></tr>'
            '<tr><td><a href="mailto:hi@wvvy.pro?subject=Hi">HI@WVVY.PRO</a></td></tr></table>')
        self.assertIn('WVVY (https://wvvy.pro)', text)
        self.assertIn('HI@WVVY.PRO', text)
        self.assertNotIn('(hi@wvvy.pro)', text)


class ConvertTests(TestCase):

    def test_a_table_mockup_is_kept_without_calling_claude(self):
        html, _ = html_email.lift_images(_mockup())
        html = html_email.place_images(html, ['https://wvvy.pro/media/email_images/a.png'])
        with patch('anthropic.Anthropic') as anthropic:
            result = html_email.convert(html)
        anthropic.assert_not_called()
        self.assertFalse(result['rebuilt'])
        self.assertEqual(result['subject'], 'Your brand called. It wants a glow-up.')
        self.assertIn('https://wvvy.pro/media/email_images/a.png', result['html'])
        self.assertIn('{{unsubscribe_url}}', result['html'])
        self.assertIn('See the work', result['text'])

    def test_a_flex_mockup_is_rebuilt_in_tables(self):
        with patch('anthropic.Anthropic', _fake_claude(_REBUILT)) as anthropic:
            result = html_email.convert(_FLEX_MOCKUP, api_key='sk-test')
        self.assertTrue(result['rebuilt'])
        self.assertNotIn('display:flex', result['html'])
        self.assertIn('<table', result['html'])
        self.assertNotIn('```', result['html'])
        self.assertNotIn('conversion-notes', result['html'])
        self.assertIn('approximated with padding', result['notes'])
        self.assertIn('flexbox', result['notes'])
        self.assertEqual(result['subject'], 'Flex one')
        prompt = anthropic.return_value.messages.stream.call_args.kwargs['messages'][0]['content']
        self.assertIn('flexbox', prompt)

    def test_a_flex_mockup_without_an_api_key_fails_plainly(self):
        with patch.dict('os.environ', {'ANTHROPIC_API_KEY': ''}):
            with self.assertRaises(ConversionError) as ctx:
                html_email.convert(_FLEX_MOCKUP)
        self.assertIn('no Anthropic API key', str(ctx.exception))

    def test_a_truncated_rebuild_is_refused(self):
        with patch('anthropic.Anthropic', _fake_claude(_REBUILT, stop_reason='max_tokens')):
            with self.assertRaises(ConversionError):
                html_email.convert(_FLEX_MOCKUP, api_key='sk-test')


@override_settings(MEDIA_ROOT=_MEDIA, BASE_URL='https://wvvy.pro')
class ImportTaskTests(TestCase):

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.ws, self.user = _make_workspace('htmltask')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Glow')

    def _job(self, html, name='glowup.html'):
        return PdfEmailImport.objects.create(
            workspace=self.ws, campaign=self.campaign, user=self.user, filename=name,
            pdf=SimpleUploadedFile(name, html.encode(), content_type='text/html'),
        )

    def test_a_mockup_becomes_a_paused_variant_with_hosted_images(self):
        from crm.tasks import run_html_email_import

        mockup = _mockup(footer=_data_uri(_image('GIF'), 'gif'))
        job = self._job(mockup)
        run_html_email_import(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'done', job.error)
        self.assertEqual(job.images_found, 2)
        self.assertEqual(self.ws.email_images.count(), 2)

        variant = job.variant
        self.assertEqual(variant.label, 'glowup')
        self.assertEqual(variant.status, 'paused')
        self.assertEqual(variant.review_status, 'pending')
        self.assertEqual(variant.subject_line, 'Your brand called. It wants a glow-up.')
        self.assertEqual(variant.preheader, 'An unsolicited portfolio, delivered with confidence.')
        self.assertTrue(variant.is_designed)
        self.assertNotIn('data:image', variant.body_html)
        self.assertEqual(variant.body_html.count('https://wvvy.pro/media/email_images/'), 2)
        self.assertIn('See the work', variant.body)
        self.assertNotIn('<', variant.body)

    def test_a_mockup_with_no_unsubscribe_link_is_imported_with_a_note(self):
        from crm.tasks import run_html_email_import

        job = self._job(_mockup().replace('{{unsubscribe_url}}', '#').replace('Unsubscribe', 'Bye'))
        run_html_email_import(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'done')
        self.assertIn('{{unsubscribe_url}}', job.error)

    def test_a_file_that_is_not_html_fails_the_job(self):
        from crm.tasks import run_html_email_import

        job = self._job('plain words only', name='notes.html')
        run_html_email_import(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIn("doesn't look like HTML", job.error)
        self.assertIsNone(job.variant)


@override_settings(MEDIA_ROOT=_MEDIA)
class ImportEndpointTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('htmlendpoint')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='Glow')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_an_html_file_goes_to_the_html_importer(self):
        from crm.tasks import run_html_email_import

        with patch('threading.Thread') as thread:
            response = self.client.post(
                f'/api/campaigns/{self.campaign.pk}/import-pdf/',
                {'file': SimpleUploadedFile('glowup.HTML', _mockup().encode(),
                                            content_type='text/html')},
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(thread.call_args.kwargs['target'], run_html_email_import)
        job = PdfEmailImport.objects.get(pk=response.json()['import_id'])
        self.assertEqual(job.filename, 'glowup.HTML')
