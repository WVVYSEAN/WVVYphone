"""Turn a PDF of an email into the two documents an email actually needs.

A designer hands over a PDF; what has to go on the wire is HTML that survives
Outlook plus a plain-text alternative. Claude reads the PDF directly — the page
image for the layout, the embedded text layer for the exact wording, since
reading copy off a rendered page invites quiet typos in a client's own words.

Images are lifted out of the PDF and hosted first, so the model can reference a
real URL instead of inventing one. A flattened export — one page-sized image and
no text layer — has nothing to lift: every photo in it is just pixels inside one
picture. So the page is rasterised, Claude is asked where the artwork sits, and
each piece is cut out and hosted on its own (`extract_regions`). The converter
then gets a hero, product shots and a logo it can place between live HTML text,
which is what a designed email is. Hosting the whole page as one image remains
the last resort, for when nothing could be cut out.

Everything here is pure: bytes in, data out, no database. `crm.tasks` owns the
hosting and the writing back.
"""

import base64
import hashlib
import io
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

MODEL       = 'claude-sonnet-4-6'
MAX_BYTES   = 20 * 1024 * 1024
MAX_PAGES   = 30
MAX_TOKENS  = 16000

# Below this a picture is a bullet, a rule or a spacer, not artwork worth hosting.
_MIN_SIDE     = 100
_MAX_IMAGES   = 8
_MAX_LINKS    = 25
_VISION_SIDE  = 1024   # what the model is shown; the hosted copy stays full size
_FLAT_COVER   = 0.80   # share of the page an image covers to count as a flattening
_TEXT_IS_REAL = 40     # characters of text layer that mean the page isn't flattened
_RENDER_DPI   = 144    # page raster for flattened / asset-poor exports
_RENDER_MAX_W = 1200   # cap hosted page width so a 4K export doesn't land as megabytes

# Cutting artwork out of a flattened page.
_REGION_MAX      = 20
_REGION_MIN_SIDE = 24    # a logo is short; a bullet or a hairline is shorter still
_LOCATE_SIDE     = 1568  # longest side the locating call is shown
_LOCATE_PIXELS   = 1_150_000
_SNAP_REACH      = 0.04  # share of page width a model's box edge may be moved
_FLAT_SPREAD     = 24    # 5th–95th percentile spread under which a line is plain background
_SAME_COLOUR     = 16    # median difference under which two lines are the same colour
_EMAIL_WIDTH     = 600

class ConversionError(RuntimeError):
    """Carries a message meant to be shown to whoever uploaded the PDF."""


# ── Reading the PDF ──────────────────────────────────────────────────────────

def _reader(pdf_bytes):
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except PdfReadError as exc:
        raise ConversionError(f"That file isn't a readable PDF ({exc}).") from exc
    if reader.is_encrypted:
        try:
            reader.decrypt('')
        except Exception as exc:
            raise ConversionError('That PDF is password protected.') from exc
    return reader


def inspect(pdf_bytes):
    """Return (page_count, text) or raise ConversionError with a plain reason."""
    if not pdf_bytes:
        raise ConversionError('The upload was empty.')
    if len(pdf_bytes) > MAX_BYTES:
        raise ConversionError(
            f'That PDF is {len(pdf_bytes) / 1024 / 1024:.0f} MB — the limit is '
            f'{MAX_BYTES // 1024 // 1024} MB. Export it at a lower resolution and try again.'
        )
    if not pdf_bytes.startswith(b'%PDF'):
        raise ConversionError("That file isn't a PDF.")

    reader = _reader(pdf_bytes)
    pages  = len(reader.pages)
    if pages == 0:
        raise ConversionError('That PDF has no pages.')
    if pages > MAX_PAGES:
        raise ConversionError(
            f'That PDF has {pages} pages — the limit is {MAX_PAGES}. '
            'Split it and import one email at a time.'
        )

    chunks = []
    for page in reader.pages:
        try:
            chunks.append(page.extract_text() or '')
        except Exception:
            chunks.append('')
    return pages, '\n\n'.join(c.strip() for c in chunks if c.strip())


def extract_images(pdf_bytes):
    """Pull artwork out of the PDF.

    Returns a list of {'name', 'data', 'ext', 'width', 'height'}, largest first,
    with spacers, duplicates and whole-page flattenings left out.
    """
    reader = _reader(pdf_bytes)
    found, seen = [], set()

    for index, page in enumerate(reader.pages):
        try:
            text_len  = len((page.extract_text() or '').strip())
            page_area = float(page.mediabox.width) * float(page.mediabox.height)
            images    = list(page.images)
        except Exception:
            logger.exception('pdf_email: could not read page %s', index)
            continue

        for image in images:
            try:
                pil = image.image
                if pil is None:
                    continue
                width, height = pil.size
            except Exception:
                continue

            if width < _MIN_SIDE or height < _MIN_SIDE:
                continue

            # One image covering a page that carries no text is the page itself,
            # exported flat. Hosting it would turn the email into a screenshot.
            if (text_len < _TEXT_IS_REAL and len(images) == 1 and page_area
                    and (width * height) >= _FLAT_COVER * page_area):
                continue

            data, ext = _encode(pil)
            digest = hashlib.sha256(data).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            found.append({
                'name':   f'page{index + 1}-{len(found) + 1}.{ext}',
                'data':   data,
                'ext':    ext,
                'width':  width,
                'height': height,
            })

    found.sort(key=lambda i: i['width'] * i['height'], reverse=True)
    return found[:_MAX_IMAGES]


def extract_links(pdf_bytes):
    """The PDF's clickable URLs, top of the page down.

    A button in an email is only worth building if it goes somewhere, and the
    destination is in the annotations rather than anywhere a model can see it.
    """
    reader = _reader(pdf_bytes)
    links, seen = [], set()

    for index, page in enumerate(reader.pages):
        try:
            annotations = page.get('/Annots') or []
            height      = float(page.mediabox.height)
        except Exception:
            continue

        placed = []
        for annotation in annotations:
            try:
                obj = annotation.get_object()
                url = (obj.get('/A') or {}).get('/URI')
                if not url:
                    continue
                rect = obj.get('/Rect')
                top  = height - float(rect[3]) if rect else 0.0
            except Exception:
                continue
            placed.append((top, str(url)))

        for _, url in sorted(placed):
            if url in seen:
                continue
            seen.add(url)
            links.append({'page': index + 1, 'url': url})

    return links[:_MAX_LINKS]


def render_pages(pdf_bytes, *, dpi=_RENDER_DPI):
    """Rasterise each page so a flattened export still has artwork to host.

    `extract_images` deliberately skips a page-sized flattening — hosting that
    XObject via the image list would look identical to this, but only when the
    PDF actually embeds one. Many design-tool exports are vectors-only or use
    encodings pypdf cannot lift; rendering the page is the reliable fallback
    that lets the converter build a visual email instead of a typed letter.
    """
    found = []
    for index, pil in _rasters(pdf_bytes, dpi=dpi):
        data, ext = _encode(pil)
        found.append({
            'name':   f'page{index + 1}-render.{ext}',
            'data':   data,
            'ext':    ext,
            'width':  pil.width,
            'height': pil.height,
            'kind':   'page_render',
        })

    if not found:
        raise ConversionError(
            'That PDF could not be turned into page images, so there is nothing '
            'visual to build the email from.'
        )
    return found


def _rasters(pdf_bytes, *, dpi=_RENDER_DPI):
    """Yield (page_index, PIL image) for up to _MAX_IMAGES pages, width-capped."""
    import pypdfium2 as pdfium

    try:
        document = pdfium.PdfDocument(pdf_bytes)
    except Exception as exc:
        raise ConversionError(f"That file isn't a readable PDF ({exc}).") from exc

    scale = max(dpi, 72) / 72.0
    yielded = 0
    try:
        for index, page in enumerate(document):
            try:
                pil = page.render(scale=scale).to_pil().convert('RGB')
            except Exception:
                logger.exception('pdf_email: could not render page %s', index)
                continue
            if pil.width > _RENDER_MAX_W:
                ratio = _RENDER_MAX_W / float(pil.width)
                pil = pil.resize((int(pil.width * ratio), int(pil.height * ratio)))
            yield index, pil
            yielded += 1
            if yielded >= _MAX_IMAGES:
                break
    finally:
        document.close()


# ── Cutting artwork out of a flattened page ──────────────────────────────────

def extract_regions(pdf_bytes, *, api_key=None, locate=None):
    """Cut the photos, illustrations and logos out of a flattened export.

    Returns image dicts like `extract_images`, top of the email down, each with
    `kind='region'`, an `alt` description, and `display_width` — the width it
    occupies in a 600px email. Returns [] rather than raising when nothing can
    be cut, so the caller can fall back to hosting whole pages.

    Claude says roughly where each piece of artwork is; `_refine` then moves each
    edge onto the artwork's real boundary in the pixels, because a model's box is
    a few pixels out and a crop that is a few pixels out shows a sliver of page
    background along one side.
    """
    api_key = api_key or os.environ.get('ANTHROPIC_API_KEY', '')
    if locate is None:
        if not api_key:
            return []
        locate = lambda pil: _locate_artwork(pil, api_key)

    import numpy as np

    found = []
    try:
        for index, pil in _rasters(pdf_bytes):
            try:
                boxes = locate(pil)
            except Exception:
                logger.exception('pdf_email: could not locate artwork on page %s', index)
                continue

            pixels = np.asarray(pil, dtype=np.int16)
            kept   = []
            for box in boxes:
                refined = _refine(pixels, box['box'])
                if refined is None:
                    continue
                if any(_overlap(refined, other) > 0.7 for other, _ in kept):
                    continue
                kept.append((refined, box.get('alt') or ''))

            kept.sort(key=lambda item: (item[0][1], item[0][0]))
            for (left, top, right, bottom), alt in kept:
                crop = pil.crop((left, top, right, bottom))
                data, ext = _encode(crop)
                found.append({
                    'name':          f'page{index + 1}-art{len(found) + 1}.{ext}',
                    'data':          data,
                    'ext':           ext,
                    'width':         crop.width,
                    'height':        crop.height,
                    'kind':          'region',
                    'alt':           alt[:200],
                    'page':          index + 1,
                    'display_width': max(1, round(crop.width * _EMAIL_WIDTH / pil.width)),
                })
    except ConversionError:
        return []

    return found[:_REGION_MAX]


_LOCATE_SYSTEM = """\
You find the artwork in a picture of an email design, so it can be cut out and
placed into an HTML email whose text is rebuilt as live HTML.

List every photograph, illustration, logo, product shot, icon or other graphic
that cannot be recreated with HTML text, background colours and borders.
Do NOT list headings, paragraphs, buttons, plain coloured bands, divider lines or
empty background. List each picture separately — never one box around a group or
grid of pictures.

Give each box in the pixel coordinates of the image as shown to you, tight to the
edges of the artwork itself, not its caption.

Return ONLY a JSON object, no prose and no code fence:
{"regions": [{"left": 0, "top": 0, "right": 0, "bottom": 0, "alt": "short description"}]}
Return {"regions": []} if there is no artwork.
"""


def _locate_artwork(pil, api_key):
    """Ask Claude where the artwork is; boxes come back in `pil`'s own pixels."""
    import anthropic

    scale = min(1.0, _LOCATE_SIDE / float(max(pil.size)),
                (_LOCATE_PIXELS / float(pil.width * pil.height)) ** 0.5)
    shown = pil if scale >= 1.0 else pil.resize(
        (max(1, int(pil.width * scale)), max(1, int(pil.height * scale))))
    buf = io.BytesIO()
    shown.save(buf, format='JPEG', quality=85)

    client   = anthropic.Anthropic(api_key=api_key)
    response = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        system=_LOCATE_SYSTEM,
        messages=[{'role': 'user', 'content': [
            {'type': 'image', 'source': {
                'type': 'base64', 'media_type': 'image/jpeg',
                'data': base64.standard_b64encode(buf.getvalue()).decode(),
            }},
            {'type': 'text', 'text':
             f'This image is {shown.width}×{shown.height} pixels. Return the JSON now.'},
        ]}],
    )
    raw = ''.join(block.text for block in response.content
                  if getattr(block, 'type', '') == 'text')
    return _parse_regions(raw, 1.0 / (scale if scale < 1.0 else 1.0))


def _parse_regions(raw, factor):
    """Read the locator's JSON into [{'box': (l, t, r, b), 'alt'}] at full size."""
    body = re.sub(r'^```(?:json)?|```$', '', (raw or '').strip(), flags=re.MULTILINE).strip()
    start, end = body.find('{'), body.rfind('}')
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(body[start:end + 1])
    except json.JSONDecodeError:
        return []

    boxes = []
    for region in (data.get('regions') or []) if isinstance(data, dict) else []:
        try:
            left, top, right, bottom = (float(region[k]) * factor
                                        for k in ('left', 'top', 'right', 'bottom'))
        except (KeyError, TypeError, ValueError):
            continue
        if right <= left or bottom <= top:
            continue
        boxes.append({'box': (int(round(left)), int(round(top)),
                              int(round(right)), int(round(bottom))),
                      'alt': str(region.get('alt') or '')})
    return boxes


def _refine(pixels, box):
    """Move each edge of an approximate box onto the artwork's real boundary.

    Works outward from the model's guess on every side: while the line just
    beyond the edge still carries artwork, grow; while the edge line itself is
    plain background matching what lies beyond it, shrink. Only background of
    the *surrounding* colour is trimmed, so a product shot on its own flat colour
    (an orange backdrop on a cream page) keeps its backdrop. Moves are capped at
    `_SNAP_REACH` of the page width, so a bad guess cannot swallow a neighbour.

    Returns (left, top, right, bottom) with right/bottom exclusive, or None when
    what's left is too small to be artwork.
    """
    height, width = pixels.shape[:2]
    reach = max(4, int(width * _SNAP_REACH))

    left, top, right, bottom = box
    left, top = max(0, left), max(0, top)
    right, bottom = min(width, right) - 1, min(height, bottom) - 1   # inclusive
    if right - left < 2 or bottom - top < 2:
        return None

    page = _page_colour(pixels, (left, top, right, bottom), reach)
    for _ in range(3):
        before = (left, top, right, bottom)
        rows, cols = (lambda y: pixels[y, left:right + 1]), (lambda x: pixels[top:bottom + 1, x])
        top    = _settle(rows, top, -1, 0, height - 1, reach, bottom, page)
        bottom = _settle(rows, bottom, +1, 0, height - 1, reach, top, page)
        left   = _settle(cols, left, -1, 0, width - 1, reach, right, page)
        right  = _settle(cols, right, +1, 0, width - 1, reach, left, page)
        if (left, top, right, bottom) == before:
            break

    if right - left + 1 < _REGION_MIN_SIDE or bottom - top + 1 < _REGION_MIN_SIDE:
        return None
    return left, top, right + 1, bottom + 1


def _page_colour(pixels, box, reach):
    """The colour found well clear of the box on most of its sides, or None.

    Sampled a full `reach` out, past any error in the guess, so it lands on
    whatever the picture is set on. A product's flat backdrop never shows up
    there; the page usually does on three or four sides. A full-width hero
    between two differently coloured sections gets no clear winner, and has no
    need of one — its edges are found from inside the photo.
    """
    import numpy as np

    height, width = pixels.shape[:2]
    left, top, right, bottom = box
    samples = []
    for line in (pixels[max(0, top - reach), left:right + 1],
                 pixels[min(height - 1, bottom + reach), left:right + 1],
                 pixels[top:bottom + 1, max(0, left - reach)],
                 pixels[top:bottom + 1, min(width - 1, right + reach)]):
        if _is_plain(line):
            samples.append(np.median(line, axis=0))

    # Two sides cream and two the dark margin round the email is no answer at
    # all; guessing there sends an edge off across the margin.
    tallies = [(sum(1 for other in samples if _close(candidate, other)), candidate)
               for candidate in samples]
    if not tallies:
        return None
    votes, best = max(tallies, key=lambda t: t[0])
    rivals = [c for n, c in tallies if n == votes and not _close(c, best)]
    return best if votes >= 2 and not rivals else None


def _settle(line, edge, outward, lowest, highest, reach, opposite, page=None):
    """Slide one edge; `outward` is -1 for top/left and +1 for bottom/right.

    A line is background only if it is plain *and* the page colour on this
    side, so the flat backdrop of a product shot is never trimmed as page.
    """
    import numpy as np

    background = _side_background(line, edge, outward, lowest, highest, reach, page)
    if background is None:
        return edge

    def is_background(i):
        current = line(i)
        return _is_plain(current) and _close(np.median(current, axis=0), background)

    start = edge
    if is_background(edge):
        while (abs(edge - outward - start) <= reach
               and abs(edge - outward - opposite) >= _REGION_MIN_SIDE
               and is_background(edge)):
            edge -= outward
    else:
        while (lowest <= edge + outward <= highest and abs(edge + outward - start) <= reach
               and not is_background(edge + outward)):
            edge += outward
    return edge


def _is_plain(line):
    import numpy as np

    if len(line) == 0:
        return True
    spread = np.percentile(line, 95, axis=0) - np.percentile(line, 5, axis=0)
    return float(spread.max()) <= _FLAT_SPREAD


def _side_background(line, edge, outward, lowest, highest, reach, page=None):
    """The page colour beyond one edge of a guessed box, or None if unclear.

    From inside artwork, it is the first plain line outward. From a plain line,
    the question is whether that plain colour is page or the artwork's own flat
    backdrop. When one of the two is the colour the box sits on (`page`), that
    settles it. Otherwise, a thin strip followed by a different plain colour is
    the backdrop's last few rows (the guess sat just inside the picture); a wide
    one is page, and whatever lies past it — a neighbouring section, the dark
    margin round the whole email — is not this picture's business.
    """
    import numpy as np

    here = line(edge)
    own  = np.median(here, axis=0) if _is_plain(here) else None
    for step in range(1, reach + 1):
        position = edge + outward * step
        if not lowest <= position <= highest:
            break
        current = line(position)
        if not _is_plain(current):
            if own is not None:
                return own          # page gap, then the next picture
            continue
        colour = np.median(current, axis=0)
        if own is None:
            return colour
        if not _close(colour, own):
            if page is not None:
                if _close(own, page):
                    return own
                if _close(colour, page):
                    return colour
                continue            # a blended edge line, neither one nor the other
            return colour if step <= reach // 3 else own
    return own


def _close(a, b):
    import numpy as np

    return float(np.abs(a - b).max()) <= _SAME_COLOUR


def _overlap(a, b):
    """Intersection over union. Not over the smaller box: a logo set on top of a
    hero photo sits wholly inside it and is still a separate piece of artwork."""
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    if right <= left or bottom <= top:
        return 0.0
    inter = (right - left) * (bottom - top)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / float(union)


def _encode(pil):
    """Re-encode a PDF image as something a browser and a mail client both take."""
    has_alpha = pil.mode in ('RGBA', 'LA') or 'transparency' in getattr(pil, 'info', {})
    buf = io.BytesIO()
    if has_alpha:
        pil.convert('RGBA').save(buf, format='PNG', optimize=True)
        return buf.getvalue(), 'png'
    pil.convert('RGB').save(buf, format='JPEG', quality=88, optimize=True)
    return buf.getvalue(), 'jpg'


def _thumbnail(data):
    """A copy small enough to send to the model without paying for full artwork."""
    from PIL import Image

    try:
        pil = Image.open(io.BytesIO(data))
        pil.thumbnail((_VISION_SIDE, _VISION_SIDE))
        buf = io.BytesIO()
        pil.convert('RGB').save(buf, format='JPEG', quality=80)
        return buf.getvalue(), 'image/jpeg'
    except Exception:
        logger.exception('pdf_email: could not thumbnail an image')
        return data, 'image/jpeg'


# ── Asking Claude for the email ──────────────────────────────────────────────

_SYSTEM = """\
You convert a PDF of a marketing email into production email code.

Return ONLY a JSON object, no prose and no code fence, with these keys:
  "subject"   — the subject line. Use the one in the PDF if it names one,
                otherwise write one that matches the email's voice. Max 120 chars.
  "preheader" — the inbox preview line, max 100 chars.
  "html"      — the full HTML document for the email. This must be a VISUAL,
                designed email that looks like the PDF — not a plain typed letter.
  "text"      — the plain-text alternative, the same message in words only.
  "notes"     — one short sentence on anything you could not reproduce, or "".

Rules for the HTML, which has to survive Outlook:
- A complete document: <!DOCTYPE html>, <html>, <head> with <meta charset>, <body>.
- Tables for layout. No flexbox, no grid, no <div> columns, no float.
- Inline styles only. No <style> block beyond a small one for media queries,
  no external stylesheets, no web fonts, no JavaScript, no forms.
- Content column 600px wide, centred, with a background colour behind it that
  matches the PDF (dark designs stay dark; light stays light).
- Recreate the visual hierarchy: hero, sections, coloured bands, rules, padding
  and type sizes that mirror the PDF. A wall of unstyled paragraphs is wrong.
- Every <img> needs width, alt text and style="display:block;border:0".
- Buttons are a table cell with a background colour and a padded <a>, never an
  image-only button when the label is readable text.
- Use only the image URLs given below, exactly as written. Never invent a URL or
  use a placeholder service.
- Link destinations come from the list of clickable links below, given top of the
  page down. Match them to the button and link text they sit on. Never invent a
  destination; use href="#" only where the design shows a link the list doesn't
  cover.
- Keep the fonts, colours, spacing and hierarchy of the PDF as closely as
  web-safe fonts allow. Match colours by hex.
- Copy the words exactly as they appear in the extracted text layer, including
  line breaks between paragraphs. Do not rewrite, shorten or improve the copy.
  If there is no text layer, read the wording off the page image carefully.
- Leave any {{merge_tag}} in place. If the PDF has a hand-written placeholder
  like [First Name] or FIRSTNAME, replace it with the matching merge tag from
  the list below. Never invent a merge tag that isn't on that list.
- End the body with an unsubscribe line if the PDF has one; do not add one if it
  doesn't.

When the artwork includes full-page renders (the PDF was exported flat):
- Prefer rebuilding the layout in HTML tables with live text for headlines,
  body copy and CTAs, using the page render as a reference for colours and
  spacing — and embedding it (width="600") for photographic or illustrated
  regions you cannot recreate in markup alone.
- If the whole page is one designed composition that cannot be split into HTML
  sections without losing the look, embed the page render as the main visual
  inside the 600px table chrome, with meaningful alt text from the copy, and
  place the PDF's link destinations as HTML <a> rows directly under the image
  for each CTA. Still return a full plain-text alternative.
- Never return only paragraphs of text with no colours, tables or images when
  page renders were provided.

The plain-text alternative is a real email, not a tag strip: keep the paragraphs,
put link URLs in parentheses after their text, and keep the same merge tags.
"""


def convert(pdf_bytes, *, text_layer='', images=(), links=(), merge_tags=(), api_key=None):
    """Send the PDF to Claude and return {subject, preheader, html, text, notes}."""
    import anthropic

    api_key = api_key or os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        raise ConversionError(
            'This workspace has no Anthropic API key configured, so PDFs cannot be converted.'
        )

    content = [{
        'type':   'document',
        'source': {
            'type':       'base64',
            'media_type': 'application/pdf',
            'data':       base64.standard_b64encode(pdf_bytes).decode(),
        },
    }]

    if images:
        extracted = [i for i in images if i.get('kind') != 'page_render']
        renders   = [i for i in images if i.get('kind') == 'page_render']

        if extracted and all(i.get('kind') == 'region' for i in extracted):
            content.append({'type': 'text', 'text':
                            'That PDF was exported flat, so its artwork was cut out of the '
                            'page for you — below, top of the email down. Rebuild the text, '
                            'buttons and coloured bands as live HTML, and place each of these '
                            'images where it sits in the PDF, at the width given. Use these '
                            'URLs for the matching images and no others. Every one of them '
                            'belongs in the email.'})
        elif extracted:
            content.append({'type': 'text', 'text':
                            'The artwork below was lifted out of that PDF. Use these URLs '
                            'for the matching images and no others.'})
        for image in extracted:
            _append_image(content, image)

        if renders:
            content.append({'type': 'text', 'text':
                            'Full-page renders of the PDF are below (the export was flat or '
                            'individual assets could not be lifted). Build a VISUAL designed '
                            'HTML email that looks like these pages — use the hosted URLs for '
                            'photographic/illustrated regions or as the main designed body when '
                            'the page cannot be recreated in markup alone. Do not collapse the '
                            'design into a plain typed letter.'})
            for image in renders:
                _append_image(content, image)
    else:
        content.append({'type': 'text', 'text':
                        'No artwork could be lifted out of this PDF, so rebuild the '
                        'design with background colours, borders and type. Do not '
                        'reference any image URL. Still make it look designed — match '
                        'the PDF colours and hierarchy, not a plain text email.'})

    if links:
        listed = '\n'.join(f'- {link["url"]}' for link in links)
        content.append({'type': 'text', 'text':
                        'Clickable links in the PDF, top of the page down:\n' + listed})

    if text_layer:
        content.append({'type': 'text', 'text':
                        'Exact copy from the PDF text layer — use these words verbatim:\n\n'
                        + text_layer[:20000]})

    content.append({'type': 'text', 'text':
                    'Merge tags available: ' + (', '.join(merge_tags) or 'none') +
                    '\n\nReturn the JSON object now.'})

    try:
        client   = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=_SYSTEM,
            messages=[{'role': 'user', 'content': content}],
        )
    except Exception as exc:
        logger.exception('pdf_email: Claude call failed')
        raise ConversionError(f'The conversion service failed: {exc}') from exc

    raw = ''.join(block.text for block in response.content
                  if getattr(block, 'type', '') == 'text').strip()
    result = _parse(raw)

    result['html'] = sanitize(result['html'])
    if not result['html']:
        raise ConversionError('The conversion came back without any HTML.')
    if not result['text'].strip():
        result['text'] = html_to_text(result['html'])
    return result


def _append_image(content, image):
    thumb, media_type = _thumbnail(image['data'])
    content.append({
        'type':   'image',
        'source': {'type': 'base64', 'media_type': media_type,
                   'data': base64.standard_b64encode(thumb).decode()},
    })
    kind = 'page render' if image.get('kind') == 'page_render' else 'artwork'
    line = (f'↑ that {kind} is hosted at {image["url"]} '
            f'({image["width"]}×{image["height"]}px)')
    if image.get('display_width'):
        line += f'; in the 600px email it is {image["display_width"]}px wide'
    if image.get('alt'):
        line += f'; it shows: {image["alt"]}'
    content.append({'type': 'text', 'text': line})


def _parse(raw):
    """Read the model's JSON, tolerating a code fence around it."""
    body = re.sub(r'^```(?:json)?|```$', '', raw.strip(), flags=re.MULTILINE).strip()
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        start, end = body.find('{'), body.rfind('}')
        if start == -1 or end <= start:
            raise ConversionError('The conversion came back in an unreadable format.')
        try:
            data = json.loads(body[start:end + 1])
        except json.JSONDecodeError as exc:
            raise ConversionError('The conversion came back in an unreadable format.') from exc

    if not isinstance(data, dict):
        raise ConversionError('The conversion came back in an unreadable format.')
    return {
        'subject':   str(data.get('subject') or '')[:500],
        'preheader': str(data.get('preheader') or '')[:255],
        'html':      str(data.get('html') or ''),
        'text':      str(data.get('text') or ''),
        'notes':     str(data.get('notes') or ''),
    }


# ── Making the HTML safe to send ─────────────────────────────────────────────

_SCRIPTISH = re.compile(r'<\s*(script|iframe|object|embed|form|link)\b.*?<\s*/\s*\1\s*>',
                        re.IGNORECASE | re.DOTALL)
_SCRIPTISH_SOLO = re.compile(r'<\s*(script|iframe|object|embed|form|link)\b[^>]*/?>',
                             re.IGNORECASE)
_EVENT_ATTR = re.compile(r'\son[a-z]+\s*=\s*(".*?"|\'.*?\'|[^\s>]+)', re.IGNORECASE | re.DOTALL)
_JS_URL     = re.compile(r'(href|src)\s*=\s*(["\'])\s*javascript:.*?\2', re.IGNORECASE | re.DOTALL)


def sanitize(html):
    """Strip anything that has no business in an email and would trip filters."""
    if not html:
        return ''
    cleaned = _SCRIPTISH.sub('', html)
    cleaned = _SCRIPTISH_SOLO.sub('', cleaned)
    cleaned = _EVENT_ATTR.sub('', cleaned)
    cleaned = _JS_URL.sub(r'\1="#"', cleaned)
    return cleaned.strip()


_BLOCK_END = re.compile(r'</\s*(p|div|tr|table|h[1-6]|li|blockquote)\s*>', re.IGNORECASE)


def html_to_text(html):
    """A readable fallback for the text/plain part when the model skips it."""
    import html as _html

    text = re.sub(r'<\s*(head|style|title)\b.*?<\s*/\s*\1\s*>', '', html,
                  flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<\s*br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = _BLOCK_END.sub('\n\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = _html.unescape(text)
    # &nbsp; and friends are a layout tool; in the text/plain part they are just
    # characters that render as mojibake in older clients.
    text = text.replace('\xa0', ' ').replace('\u200b', '').replace('\u2060', '')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n\s*\n\s*\n+', '\n\n', text)
    return text.strip()
