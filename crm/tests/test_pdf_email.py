"""
Tests for turning an uploaded PDF into a sendable email variant.
Run with: python manage.py test crm.tests.test_pdf_email
"""
import io
import json
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from crm.models import Campaign, EmailVariant, PdfEmailImport, Workspace, WorkspaceMembership
from crm.services import pdf_email

User = get_user_model()

_MEDIA = tempfile.mkdtemp(prefix='pdfemail-test-')


def _make_workspace(name='PDF WS'):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


def _jpeg(width, height, colour):
    from PIL import Image

    buf = io.BytesIO()
    Image.new('RGB', (width, height), colour).save(buf, format='JPEG', quality=70)
    return buf.getvalue()


def _flattened_pdf():
    """What a design tool exports when it flattens: one page-sized image, no text."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new('RGB', (1240, 1754), (250, 248, 244)).save(buf, format='PDF', resolution=150)
    return buf.getvalue()


def _designed_pdf(images=((300, 120, (10, 30, 60)), (900, 600, (200, 130, 70))),
                  text='Casa by Pend', links=()):
    """A page carrying real text plus separate placed images, as InDesign exports.

    Built through pypdf's object model rather than a rendering library so the
    tests need nothing the app doesn't already ship.
    """
    from pypdf import PdfWriter
    from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject,
                               FloatObject, NameObject, NumberObject)

    writer = PdfWriter()
    page   = writer.add_blank_page(width=612, height=792)

    xobjects, drawing = DictionaryObject(), []
    for index, (width, height, colour) in enumerate(images, start=1):
        stream = DecodedStreamObject()
        stream.set_data(_jpeg(width, height, colour))
        stream[NameObject('/Type')]             = NameObject('/XObject')
        stream[NameObject('/Subtype')]          = NameObject('/Image')
        stream[NameObject('/Width')]            = NumberObject(width)
        stream[NameObject('/Height')]           = NumberObject(height)
        stream[NameObject('/ColorSpace')]       = NameObject('/DeviceRGB')
        stream[NameObject('/BitsPerComponent')] = NumberObject(8)
        stream[NameObject('/Filter')]           = NameObject('/DCTDecode')
        ref = writer._add_object(stream)
        xobjects[NameObject(f'/Im{index}')] = ref
        y = 600 - index * 180
        drawing.append(f'q {width / 4} 0 0 {height / 4} 60 {y} cm /Im{index} Do Q')

    font = DictionaryObject()
    font[NameObject('/Type')]     = NameObject('/Font')
    font[NameObject('/Subtype')]  = NameObject('/Type1')
    font[NameObject('/BaseFont')] = NameObject('/Helvetica')

    resources = DictionaryObject()
    resources[NameObject('/XObject')] = xobjects
    fonts = DictionaryObject()
    fonts[NameObject('/F1')] = writer._add_object(font)
    resources[NameObject('/Font')] = fonts
    page[NameObject('/Resources')] = resources

    body = DecodedStreamObject()
    body.set_data(('\n'.join(drawing) +
                   f'\nBT /F1 24 Tf 60 700 Td ({text}) Tj ET').encode('latin-1'))
    page[NameObject('/Contents')] = writer._add_object(body)
    page[NameObject('/MediaBox')] = ArrayObject(
        [FloatObject(0), FloatObject(0), FloatObject(612), FloatObject(792)]
    )

    for url, rect in links:
        from pypdf.annotations import Link

        writer.add_annotation(page_number=0, annotation=Link(url=url, rect=rect))

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


CONVERTED = {
    'subject':   'The architects behind Casa by Pend.',
    'preheader': 'Zozaya Arquitectos and the design approach.',
    'html':      '<!DOCTYPE html><html><body><table><tr><td>Hello {{first_name}}</td></tr></table></body></html>',
    'text':      'Hello {{first_name}}\n\nZozaya Arquitectos.',
    'notes':     '',
}


class ReadingThePdfTests(TestCase):

    def test_a_file_that_is_not_a_pdf_is_refused_by_name(self):
        with self.assertRaises(pdf_email.ConversionError) as caught:
            pdf_email.inspect(b'PK\x03\x04 this is a zip')
        self.assertIn('PDF', str(caught.exception))

    def test_an_empty_upload_is_refused(self):
        with self.assertRaises(pdf_email.ConversionError):
            pdf_email.inspect(b'')

    def test_an_oversized_pdf_says_so_in_megabytes(self):
        oversized = b'%PDF-1.4' + b'0' * (pdf_email.MAX_BYTES + 1)
        with self.assertRaises(pdf_email.ConversionError) as caught:
            pdf_email.inspect(oversized)
        self.assertIn('MB', str(caught.exception))

    def test_a_real_pdf_reports_its_pages_and_copy(self):
        pages, text = pdf_email.inspect(_designed_pdf())
        self.assertEqual(pages, 1)
        self.assertIn('Casa by Pend', text)


class ExtractingArtworkTests(TestCase):

    def test_placed_images_come_out_largest_first(self):
        found = pdf_email.extract_images(_designed_pdf())
        self.assertEqual(len(found), 2)
        self.assertEqual([(i['width'], i['height']) for i in found], [(900, 600), (300, 120)])
        self.assertTrue(all(i['data'] for i in found))

    def test_a_flattened_export_yields_nothing_to_host(self):
        """A page-sized image with no text is the page itself.

        Hosting it through extract_images would turn the email into one big
        picture by accident. render_pages is the deliberate path for that case.
        """
        self.assertEqual(pdf_email.extract_images(_flattened_pdf()), [])

    def test_spacers_and_rules_are_left_out(self):
        found = pdf_email.extract_images(_designed_pdf(images=((400, 200, (0, 0, 0)),
                                                              (12, 12, (255, 255, 255)))))
        self.assertEqual([(i['width'], i['height']) for i in found], [(400, 200)])

    def test_the_same_picture_placed_twice_is_hosted_once(self):
        found = pdf_email.extract_images(_designed_pdf(images=((400, 200, (9, 9, 9)),
                                                              (400, 200, (9, 9, 9)))))
        self.assertEqual(len(found), 1)


class RenderingPagesTests(TestCase):
    """Flattened exports still need artwork URLs or the email collapses to text."""

    def test_a_flattened_pdf_renders_to_a_page_image(self):
        pages = pdf_email.render_pages(_flattened_pdf())
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]['kind'], 'page_render')
        self.assertGreater(pages[0]['width'], 100)
        self.assertGreater(pages[0]['height'], 100)
        self.assertTrue(pages[0]['data'].startswith(b'\xff\xd8') or pages[0]['ext'] == 'png')

    def test_a_designed_pdf_also_renders(self):
        pages = pdf_email.render_pages(_designed_pdf())
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]['kind'], 'page_render')


def _flat_email_pdf():
    """A flattened email: cream page, a busy photo, and a product shot on its own
    flat orange backdrop. Drawn at 1250px and saved at 150dpi, so the page is
    600pt wide and renders at exactly 1200px — every coordinate below × 0.96.

    Returns (pdf_bytes, {name: (left, top, right, bottom) in rendered pixels}).
    """
    import random

    from PIL import Image, ImageDraw

    rng  = random.Random(7)
    page = Image.new('RGB', (1250, 2000), (240, 234, 222))

    photo = Image.new('RGB', (1000, 500))
    photo.putdata([(rng.randrange(40, 220), rng.randrange(40, 220), rng.randrange(40, 220))
                   for _ in range(1000 * 500)])
    page.paste(photo, (125, 250))

    shot = Image.new('RGB', (500, 500), (236, 150, 95))
    ImageDraw.Draw(shot).ellipse((150, 150, 350, 350), fill=(30, 30, 30))
    page.paste(shot, (125, 1000))

    buf = io.BytesIO()
    page.save(buf, format='PDF', resolution=150)
    return buf.getvalue(), {
        'photo': (120, 240, 1080, 720),
        'shot':  (120, 960, 600, 1440),
    }


class CuttingArtworkOutOfFlatPagesTests(TestCase):
    """A flattened export's photos exist only as pixels; they must still reach the email."""

    def _near(self, got, expected, slack=5):
        for g, e in zip(got, expected):
            self.assertLessEqual(abs(g - e), slack, f'{got} is not {expected}')

    def test_a_rough_box_from_the_model_is_snapped_to_the_real_edges(self):
        pdf, truth = _flat_email_pdf()
        loose = lambda pil: [
            {'box': (100, 225, 1100, 700), 'alt': 'a photo'},      # overshoots, undershoots
            {'box': (135, 975, 590, 1450), 'alt': 'a product'},   # misses left and right
        ]
        found = pdf_email.extract_regions(pdf, locate=loose)

        self.assertEqual([f['alt'] for f in found], ['a photo', 'a product'])
        for image, name in zip(found, ('photo', 'shot')):
            left, top, right, bottom = truth[name]
            self._near((image['width'], image['height']), (right - left, bottom - top))
            self.assertEqual(image['kind'], 'region')

    def test_a_product_shot_keeps_its_own_flat_backdrop(self):
        """Its orange edge is plain like page background, but it is not the page."""
        pdf, truth = _flat_email_pdf()
        inside = lambda pil: [{'box': (140, 975, 585, 1425), 'alt': 'product'}]
        [image] = pdf_email.extract_regions(pdf, locate=inside)

        left, top, right, bottom = truth['shot']
        self._near((image['width'], image['height']), (right - left, bottom - top))

    def test_the_same_picture_found_twice_is_cut_once(self):
        pdf, _ = _flat_email_pdf()
        twice = lambda pil: [{'box': (120, 240, 1080, 720), 'alt': 'a'},
                             {'box': (110, 235, 1090, 715), 'alt': 'b'}]
        self.assertEqual(len(pdf_email.extract_regions(pdf, locate=twice)), 1)

    def test_each_piece_says_how_wide_it_sits_in_a_600px_email(self):
        pdf, _ = _flat_email_pdf()
        found = pdf_email.extract_regions(
            pdf, locate=lambda pil: [{'box': (120, 240, 1080, 720), 'alt': 'photo'}])
        self.assertAlmostEqual(found[0]['display_width'], 480, delta=2)

    def test_pieces_come_out_top_of_the_email_down(self):
        pdf, _ = _flat_email_pdf()
        backwards = lambda pil: [{'box': (120, 960, 600, 1440), 'alt': 'lower'},
                                 {'box': (120, 240, 1080, 720), 'alt': 'upper'}]
        found = pdf_email.extract_regions(pdf, locate=backwards)
        self.assertEqual([f['alt'] for f in found], ['upper', 'lower'])

    def test_a_failed_locate_gives_nothing_rather_than_an_error(self):
        pdf, _ = _flat_email_pdf()

        def broken(pil):
            raise RuntimeError('service down')

        self.assertEqual(pdf_email.extract_regions(pdf, locate=broken), [])

    def test_without_an_api_key_nothing_is_attempted(self):
        pdf, _ = _flat_email_pdf()
        with patch.dict('os.environ', {'ANTHROPIC_API_KEY': ''}):
            with patch('anthropic.Anthropic') as client:
                self.assertEqual(pdf_email.extract_regions(pdf), [])
        client.assert_not_called()

    def test_a_real_flattened_email_is_cut_cleanly_from_rough_boxes(self):
        """The WVVY glow-up export: one 1320×4975 JPEG, no text layer. Its dark
        margin, cream and black bands and flat-backdrop product shots are what
        broke earlier versions of the snapping; each guess below is off the way a
        model's box is, and each must land on the same crop as a tight one."""
        from pathlib import Path

        from django.conf import settings

        pdf = (Path(settings.BASE_DIR) / 'crm/data/designed_emails/wvvy-glowup/source.pdf').read_bytes()
        guesses = [
            ('logo, loose',         (100, 70, 310, 175),     (168, 52)),
            ('hero, short',         (70, 720, 1130, 1360),   (1092, 682)),
            ('packaging, inside',   (120, 2279, 429, 2585),  (308, 308)),
            ('beauty, shifted',     (462, 2270, 745, 2600),  (308, 308)),
            ('gaming, tight',       (790, 2720, 1060, 3000), (309, 308)),
            ('man',                 (120, 3677, 543, 4100),  (423, 423)),
        ]
        found = pdf_email.extract_regions(
            pdf, locate=lambda pil: [{'box': box, 'alt': alt} for alt, box, _ in guesses])

        sizes = {f['alt']: (f['width'], f['height']) for f in found}
        for alt, _, expected in guesses:
            self._near(sizes[alt], expected, slack=2)

    def test_the_models_boxes_are_scaled_back_to_full_size(self):
        boxes = pdf_email._parse_regions(
            '```json\n{"regions": [{"left": 10, "top": 20, "right": 110, "bottom": 70, '
            '"alt": "logo"}, {"left": 5, "top": 5, "right": 1, "bottom": 1}]}\n```', 3.0)
        self.assertEqual(boxes, [{'box': (30, 60, 330, 210), 'alt': 'logo'}])

    def test_unreadable_locator_output_means_no_boxes(self):
        self.assertEqual(pdf_email._parse_regions('I could not find any.', 1.0), [])


class ExtractingLinksTests(TestCase):
    """A button is only worth building if the converter knows where it points."""

    def test_links_come_out_top_of_the_page_down(self):
        pdf = _designed_pdf(links=(
            ('https://casabypend.com/unsubscribe', (290, 55, 340, 70)),
            ('https://casabypend.com/tour',        (110, 600, 360, 640)),
        ))
        self.assertEqual([link['url'] for link in pdf_email.extract_links(pdf)],
                         ['https://casabypend.com/tour',
                          'https://casabypend.com/unsubscribe'])

    def test_the_same_destination_twice_is_listed_once(self):
        pdf = _designed_pdf(links=(
            ('https://casabypend.com/tour', (110, 600, 360, 640)),
            ('https://casabypend.com/tour', (110, 200, 360, 240)),
        ))
        self.assertEqual(len(pdf_email.extract_links(pdf)), 1)

    def test_a_pdf_with_no_links_gives_an_empty_list(self):
        self.assertEqual(pdf_email.extract_links(_designed_pdf()), [])


class SafeHtmlTests(TestCase):

    def test_script_and_handlers_and_js_urls_are_stripped(self):
        dirty = ('<body><script>steal()</script>'
                 '<a href="javascript:alert(1)" onclick="alert(2)">x</a>'
                 '<iframe src="http://evil"></iframe></body>')
        clean = pdf_email.sanitize(dirty)
        self.assertNotIn('<script', clean)
        self.assertNotIn('<iframe', clean)
        self.assertNotIn('onclick', clean)
        self.assertNotIn('javascript:', clean)
        self.assertIn('>x</a>', clean)

    def test_email_markup_survives_sanitising(self):
        html = ('<table role="presentation"><tr><td style="background:#0c1830">'
                '<a href="https://example.com" style="color:#fff">Book a call</a>'
                '</td></tr></table>')
        self.assertEqual(pdf_email.sanitize(html), html)

    def test_the_text_fallback_reads_like_an_email(self):
        text = pdf_email.html_to_text(
            '<html><head><style>b{}</style></head><body>'
            '<p>Hello {{first_name}}</p><p>Two&nbsp;lines<br>here</p></body></html>'
        )
        self.assertIn('Hello {{first_name}}', text)
        self.assertIn('Two lines\nhere', text)
        self.assertNotIn('<', text)
        self.assertNotIn('b{}', text)


@override_settings(MEDIA_ROOT=_MEDIA, BASE_URL='https://wvvy.pro')
class ConversionTaskTests(TestCase):

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.ws, self.user = _make_workspace('convert')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')

    def _job(self, name='Casa letter one.pdf', pdf=None):
        return PdfEmailImport.objects.create(
            workspace=self.ws, campaign=self.campaign, user=self.user, filename=name,
            pdf=SimpleUploadedFile(name, pdf or _designed_pdf(), content_type='application/pdf'),
        )

    def test_a_converted_pdf_becomes_a_paused_variant_with_both_parts(self):
        from crm.tasks import run_pdf_email_import

        job = self._job()
        with patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)):
            run_pdf_email_import(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'done')
        variant = job.variant
        self.assertIsNotNone(variant)
        self.assertEqual(variant.campaign, self.campaign)
        self.assertEqual(variant.subject_line, CONVERTED['subject'])
        self.assertEqual(variant.body_html, CONVERTED['html'])
        self.assertEqual(variant.body, CONVERTED['text'])
        self.assertEqual(variant.preheader, CONVERTED['preheader'])
        self.assertTrue(variant.is_designed)
        # Nothing a machine read off a client's artwork should be able to send
        # itself before someone has looked at it.
        self.assertEqual(variant.status, 'paused')
        self.assertEqual(variant.review_status, 'pending')

    def test_the_variant_is_named_after_the_pdf_and_never_collides(self):
        from crm.tasks import run_pdf_email_import

        for _ in range(2):
            job = self._job()
            with patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)):
                run_pdf_email_import(job.pk)

        labels = sorted(self.campaign.variants.values_list('label', flat=True))
        self.assertEqual(labels, ['Casa letter one', 'Casa letter one (2)'])

    def test_artwork_is_hosted_and_offered_to_the_converter_as_urls(self):
        from crm.tasks import run_pdf_email_import

        job = self._job()
        with patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)) as convert:
            run_pdf_email_import(job.pk)

        images = convert.call_args.kwargs['images']
        self.assertEqual(len(images), 2)
        for image in images:
            self.assertTrue(image['url'].startswith('https://wvvy.pro/media/email_images/'))
            self.assertEqual(image.get('kind'), 'extracted')
        self.assertEqual(self.ws.email_images.count(), 2)
        job.refresh_from_db()
        self.assertEqual(job.images_found, 2)

    def test_a_flattened_pdf_has_its_artwork_cut_out_and_hosted(self):
        """The photos in a flat export are the images the email was missing."""
        from crm.tasks import run_pdf_email_import

        pdf, _ = _flat_email_pdf()
        regions = pdf_email.extract_regions(pdf, locate=lambda pil: [
            {'box': (120, 240, 1080, 720), 'alt': 'photo'},
            {'box': (120, 960, 600, 1440), 'alt': 'product'},
        ])
        job = self._job(name='flat letter.pdf', pdf=pdf)
        with patch('crm.services.pdf_email.extract_regions', return_value=regions), \
             patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)) as convert:
            run_pdf_email_import(job.pk)

        images = convert.call_args.kwargs['images']
        self.assertEqual([i['kind'] for i in images], ['region', 'region'])
        self.assertEqual([i['alt'] for i in images], ['photo', 'product'])
        for image in images:
            self.assertTrue(image['url'].startswith('https://wvvy.pro/media/email_images/'))
        # Cut-outs replace the whole-page render rather than joining it.
        self.assertEqual(self.ws.email_images.count(), 2)
        job.refresh_from_db()
        self.assertEqual(job.images_found, 2)

    def test_convert_is_told_to_place_every_cut_out_piece(self):
        captured = {}

        def fake_create(**kwargs):
            captured['content'] = kwargs['messages'][0]['content']

            class _Block:
                type = 'text'
                text = json.dumps(CONVERTED)

            class _Resp:
                content = [_Block()]

            return _Resp()

        with patch('anthropic.Anthropic') as client_cls:
            client_cls.return_value.messages.create.side_effect = fake_create
            pdf_email.convert(
                _flattened_pdf(),
                images=[{
                    'data': _jpeg(400, 300, (10, 20, 30)),
                    'url': 'https://wvvy.pro/media/email_images/page1-art1.jpg',
                    'width': 400, 'height': 300, 'kind': 'region',
                    'alt': 'Times Square billboards', 'display_width': 546,
                }],
                api_key='test-key',
            )

        joined = '\n'.join(block.get('text', '') for block in captured['content']
                           if isinstance(block, dict) and block.get('type') == 'text')
        self.assertIn('cut out of the page', joined)
        self.assertIn('546px wide', joined)
        self.assertIn('Times Square billboards', joined)
        self.assertNotIn('Full-page renders', joined)

    def test_a_flattened_pdf_hosts_page_renders_when_nothing_can_be_cut_out(self):
        """Without this, Claude rebuilds a typed letter and the PDF look is lost."""
        from crm.tasks import run_pdf_email_import

        job = self._job(name='flat letter.pdf', pdf=_flattened_pdf())
        with patch('crm.services.pdf_email.extract_regions', return_value=[]), \
             patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)) as convert:
            run_pdf_email_import(job.pk)

        images = convert.call_args.kwargs['images']
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]['kind'], 'page_render')
        self.assertTrue(images[0]['url'].startswith('https://wvvy.pro/media/email_images/'))
        self.assertEqual(self.ws.email_images.count(), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, 'done')
        self.assertTrue(job.variant.is_designed)
        self.assertEqual(job.images_found, 1)

    def test_convert_is_told_page_renders_are_not_lifted_artwork(self):
        """The prompt branch for page renders is what stops a text-only rebuild."""
        captured = {}

        def fake_create(**kwargs):
            captured['content'] = kwargs['messages'][0]['content']

            class _Block:
                type = 'text'
                text = json.dumps(CONVERTED)

            class _Resp:
                content = [_Block()]

            return _Resp()

        with patch('anthropic.Anthropic') as client_cls:
            client_cls.return_value.messages.create.side_effect = fake_create
            pdf_email.convert(
                _flattened_pdf(),
                images=[{
                    'data': _jpeg(400, 600, (10, 20, 30)),
                    'url': 'https://wvvy.pro/media/email_images/page1.jpg',
                    'width': 400, 'height': 600, 'kind': 'page_render',
                }],
                api_key='test-key',
            )

        texts = [block.get('text', '') for block in captured['content']
                 if isinstance(block, dict) and block.get('type') == 'text']
        joined = '\n'.join(texts)
        self.assertIn('Full-page renders', joined)
        self.assertIn('VISUAL designed', joined)
        self.assertNotIn('lifted out of that PDF', joined)

    def test_the_exact_copy_from_the_pdf_is_handed_over_verbatim(self):
        """Wording comes from the text layer, not from reading the picture."""
        from crm.tasks import run_pdf_email_import

        job = self._job()
        with patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)) as convert:
            run_pdf_email_import(job.pk)
        self.assertIn('Casa by Pend', convert.call_args.kwargs['text_layer'])

    def test_the_pdfs_own_link_destinations_are_handed_over(self):
        from crm.tasks import run_pdf_email_import

        job = self._job(pdf=_designed_pdf(links=(
            ('https://casabypend.com/tour', (110, 600, 360, 640)),
        )))
        with patch('crm.services.pdf_email.convert', return_value=dict(CONVERTED)) as convert:
            run_pdf_email_import(job.pk)
        self.assertEqual([l['url'] for l in convert.call_args.kwargs['links']],
                         ['https://casabypend.com/tour'])

    def test_a_failed_conversion_leaves_a_reason_and_no_variant(self):
        from crm.tasks import run_pdf_email_import

        job = self._job()
        with patch('crm.services.pdf_email.convert',
                   side_effect=pdf_email.ConversionError('The conversion service failed: 529')):
            run_pdf_email_import(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIn('529', job.error)
        self.assertIsNone(job.variant)
        self.assertEqual(self.campaign.variants.count(), 0)

    def test_an_unreadable_upload_fails_before_anything_is_created(self):
        from crm.tasks import run_pdf_email_import

        job = self._job(pdf=b'not a pdf at all')
        run_pdf_email_import(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertEqual(self.campaign.variants.count(), 0)


@override_settings(MEDIA_ROOT=_MEDIA)
class ImportEndpointTests(TestCase):

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.ws, self.user = _make_workspace('endpoint')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _upload(self, name='letter.pdf', data=None, content_type='application/pdf'):
        return self.client.post(
            f'/api/campaigns/{self.campaign.pk}/import-pdf/',
            {'file': SimpleUploadedFile(name, data or _designed_pdf(), content_type=content_type)},
        )

    def test_uploading_a_pdf_answers_immediately_with_something_to_poll(self):
        with patch('threading.Thread') as thread:
            response = self._upload()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['import_id'])
        self.assertEqual(body['filename'], 'letter.pdf')
        thread.assert_called_once()
        job = PdfEmailImport.objects.get(pk=body['import_id'])
        self.assertEqual(job.campaign, self.campaign)
        self.assertEqual(job.status, 'pending')

    def test_a_non_pdf_is_turned_away(self):
        with patch('threading.Thread'):
            response = self._upload(name='design.png', data=b'\x89PNG', content_type='image/png')
        self.assertEqual(response.status_code, 400)
        self.assertIn('PDF or an .html', response.json()['error'])
        self.assertEqual(PdfEmailImport.objects.count(), 0)

    def test_a_request_with_no_file_is_turned_away(self):
        response = self.client.post(f'/api/campaigns/{self.campaign.pk}/import-pdf/', {})
        self.assertEqual(response.status_code, 400)

    def test_another_workspace_cannot_import_into_this_campaign(self):
        other_ws, other_user = _make_workspace('intruder')
        self.client.force_login(other_user)
        session = self.client.session
        session['active_workspace_id'] = other_ws.pk
        session.save()
        with patch('threading.Thread'):
            response = self._upload()
        self.assertEqual(response.status_code, 404)

    def test_status_reports_progress_then_the_finished_variant(self):
        with patch('threading.Thread'):
            job_pk = self._upload().json()['import_id']

        running = self.client.get(f'/api/pdf-imports/{job_pk}/status/').json()
        self.assertEqual(running['status'], 'pending')
        self.assertEqual(running['variant_id'], None)

        variant = EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='letter',
            subject_line='s', body='t', body_html='<html></html>', status='paused',
        )
        PdfEmailImport.objects.filter(pk=job_pk).update(
            status='done', variant=variant, pages=1, images_found=2,
        )

        done = self.client.get(f'/api/pdf-imports/{job_pk}/status/').json()
        self.assertEqual(done['status'], 'done')
        self.assertEqual(done['variant_id'], variant.pk)
        self.assertEqual(done['variant_label'], 'letter')
        self.assertEqual(done['images_found'], 2)

    def test_a_conversion_lost_to_a_restart_stops_spinning(self):
        """Its thread died with the process; nothing else would ever close it out."""
        from datetime import timedelta

        from django.utils import timezone

        with patch('threading.Thread'):
            job_pk = self._upload().json()['import_id']
        PdfEmailImport.objects.filter(pk=job_pk).update(
            status='running', created_at=timezone.now() - timedelta(minutes=20),
        )

        body = self.client.get(f'/api/pdf-imports/{job_pk}/status/').json()
        self.assertEqual(body['status'], 'failed')
        self.assertIn('Upload the PDF again', body['error'])

    def test_a_conversion_still_within_time_is_left_alone(self):
        with patch('threading.Thread'):
            job_pk = self._upload().json()['import_id']
        PdfEmailImport.objects.filter(pk=job_pk).update(status='running')

        body = self.client.get(f'/api/pdf-imports/{job_pk}/status/').json()
        self.assertEqual(body['status'], 'running')

    def test_a_failure_reason_reaches_the_page(self):
        with patch('threading.Thread'):
            job_pk = self._upload().json()['import_id']
        PdfEmailImport.objects.filter(pk=job_pk).update(
            status='failed', error='That PDF is password protected.',
        )
        body = self.client.get(f'/api/pdf-imports/{job_pk}/status/').json()
        self.assertEqual(body['status'], 'failed')
        self.assertIn('password protected', body['error'])


class CampaignPageTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('page')
        self.campaign = Campaign.objects.create(workspace=self.ws, name='CASA')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_the_campaign_page_offers_the_pdf_import(self):
        body = self.client.get(f'/campaigns/{self.campaign.pk}/').content.decode()
        self.assertIn('Import an email from a PDF', body)
        self.assertIn('import-pdf/', body)

    def test_a_designed_variant_says_its_body_field_is_only_the_text_version(self):
        """Otherwise someone edits the textarea and wonders why the email didn't change."""
        EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='from pdf',
            subject_line='s', body='plain words', body_html='<html><body>x</body></html>',
        )
        body = self.client.get(f'/campaigns/{self.campaign.pk}/').content.decode()
        self.assertIn('Designed HTML', body)
        self.assertIn('Plain-text version', body)

    def test_a_typed_variant_keeps_the_plain_body_label(self):
        EmailVariant.objects.create(
            workspace=self.ws, campaign=self.campaign, label='typed',
            subject_line='s', body='plain words',
        )
        body = self.client.get(f'/campaigns/{self.campaign.pk}/').content.decode()
        self.assertNotIn('Designed HTML', body)
