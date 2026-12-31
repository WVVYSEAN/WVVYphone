"""
Turn an uploaded HTML mockup of an email into HTML that survives inboxes.

A mockup built in a browser usually looks right in a browser and nowhere else.
The usual casualties, in order of how often they bite:

- Images embedded as `data:` URIs. Gmail strips them and Outlook shows a broken
  box, so a mockup that looks finished arrives with every picture missing.
  They are lifted out here and hosted, and the markup points at the hosted copy.
- Styles in a `<style>` block. Outlook desktop and several webmail clients ignore
  class rules, so they are inlined onto each element. Media queries stay in the
  head, where the clients that support them look for them.
- Layout built with flexbox, grid, floats or positioned divs. Outlook renders
  with Word and has none of those; the only portable layout is tables. That one
  cannot be fixed mechanically, so the markup goes to Claude to be rebuilt.

The rebuild is the exception, not the rule. A mockup that is already table-based
(what an email designer hands over) is kept byte-for-byte apart from the image
URLs and inlined styles: running it through a model would only risk the copy and
the spacing the designer chose. What the import could not fix is reported as notes
on the import, so the reviewer sees it before approving the email.
"""
import base64
import hashlib
import html as _html
import io
import logging
import os
import re
from html.parser import HTMLParser

from .pdf_email import MODEL, ConversionError, sanitize

logger = logging.getLogger(__name__)

MAX_BYTES        = 20 * 1024 * 1024
MAX_REBUILD_CHARS = 250_000     # markup, after images are lifted out
MAX_TOKENS       = 32000
_MAX_IMAGE_WIDTH = 1200         # 2× a 600px column; anything wider is dead weight
_HEAVY_IMAGE     = 1024 * 1024

_DATA_URI = re.compile(
    r'data:image/(?P<type>[a-z0-9.+-]+);base64,(?P<data>[A-Za-z0-9+/=\s]+)',
    re.IGNORECASE,
)
_TOKEN = '__wvvy_image_{}__'


# ── Reading the upload ───────────────────────────────────────────────────────

def decode(raw):
    """Bytes → text, refusing anything that isn't recognisably an HTML email."""
    if not raw:
        raise ConversionError('That file is empty.')
    if len(raw) > MAX_BYTES:
        raise ConversionError(
            f'That file is {len(raw) / 1024 / 1024:.0f} MB — the limit is '
            f'{MAX_BYTES // 1024 // 1024} MB.')
    for encoding in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not re.search(r'<\s*(html|body|table|div|p)\b', text, re.IGNORECASE):
        raise ConversionError("That file doesn't look like HTML — there's no markup in it.")
    return text


# ── Embedded images ──────────────────────────────────────────────────────────

def lift_images(html):
    """Swap every `data:` image for a placeholder and return the decoded images.

    Returns (html, images). The same picture used twice is hosted once. WebP is
    converted — Outlook desktop can't show it — and anything wider than twice the
    email column is scaled down, since a 4000px photo in a 600px slot is only
    weight on the recipient's connection.
    """
    images, seen = [], {}

    def swap(match):
        raw = re.sub(r'\s+', '', match.group('data'))
        try:
            data = base64.b64decode(raw, validate=False)
        except Exception:
            return match.group(0)
        digest = hashlib.sha1(data).hexdigest()
        if digest not in seen:
            image = _prepare_image(data, match.group('type').lower(), len(images) + 1)
            if image is None:
                return match.group(0)
            seen[digest] = len(images)
            images.append(image)
        return _TOKEN.format(seen[digest])

    return _DATA_URI.sub(swap, html), images


def _prepare_image(data, mime, n):
    if mime == 'svg+xml':
        return {'name': f'image{n}.svg', 'data': data, 'ext': 'svg',
                'width': 0, 'height': 0, 'kind': 'embedded'}

    from PIL import Image

    try:
        pil = Image.open(io.BytesIO(data))
        pil.load()
    except Exception:
        logger.warning('html_email: an embedded image could not be read')
        return None

    ext = {'jpeg': 'jpg', 'jpg': 'jpg', 'png': 'png', 'gif': 'gif'}.get(mime)
    resized = False
    # An animated GIF is re-encoded as its first frame by Pillow, so leave GIFs be.
    if ext != 'gif' and pil.width > _MAX_IMAGE_WIDTH:
        ratio = _MAX_IMAGE_WIDTH / float(pil.width)
        pil = pil.resize((_MAX_IMAGE_WIDTH, max(1, int(pil.height * ratio))), Image.LANCZOS)
        resized = True

    if ext is None or resized:
        buf = io.BytesIO()
        if pil.mode in ('RGBA', 'LA') or 'transparency' in pil.info:
            pil.convert('RGBA').save(buf, format='PNG', optimize=True)
            ext = 'png'
        else:
            pil.convert('RGB').save(buf, format='JPEG', quality=86, optimize=True)
            ext = 'jpg'
        data = buf.getvalue()

    return {'name': f'image{n}.{ext}', 'data': data, 'ext': ext,
            'width': pil.width, 'height': pil.height, 'kind': 'embedded'}


def place_images(html, urls):
    """Put the hosted URLs where the placeholders are, in lifting order."""
    for index, url in enumerate(urls):
        html = html.replace(_TOKEN.format(index), url)
    return html


# ── Subject and preheader ────────────────────────────────────────────────────

def read_meta(html):
    """The subject and preview line the mockup declares, or '' for either.

    Designers note these in a comment (`SUBJECT: …`) or the <title>; the preview
    line is often the hidden div at the top of the body, which is where inboxes
    read it from anyway.
    """
    def from_comment(key):
        for comment in re.findall(r'<!--(.*?)-->', html, re.DOTALL):
            found = re.search(rf'^\s*{key}\s*:\s*(.+?)\s*$', comment,
                              re.IGNORECASE | re.MULTILINE)
            if found:
                return _html.unescape(found.group(1)).strip()
        return ''

    subject = from_comment('subject')
    if not subject:
        title = re.search(r'<title[^>]*>(.*?)</title>', html, re.IGNORECASE | re.DOTALL)
        subject = _html.unescape(title.group(1)).strip() if title else ''

    preheader = from_comment('preheader')
    if not preheader:
        hidden = re.search(
            r'<(div|span|p)\b[^>]*style\s*=\s*["\'][^"\']*display\s*:\s*none[^>]*>(.*?)</\1>',
            html, re.IGNORECASE | re.DOTALL)
        if hidden:
            preheader = _clean_text(_html.unescape(re.sub(r'<[^>]+>', '', hidden.group(2))))

    return subject[:500], preheader[:255]


# ── Styles ───────────────────────────────────────────────────────────────────

def inline_styles(html):
    """Move <style> rules onto the elements they target. Media queries stay put."""
    if not re.search(r'<style\b', html, re.IGNORECASE):
        return html
    import css_inline

    try:
        inliner = css_inline.CSSInliner(keep_at_rules=True, load_remote_stylesheets=False)
        return inliner.inline(html)
    except Exception:
        logger.exception('html_email: could not inline styles')
        return html


# ── What will break ──────────────────────────────────────────────────────────

# Each of these changes the layout in Outlook, so the markup has to be rebuilt.
_LAYOUT = [
    (re.compile(r'display\s*:\s*(inline-)?flex', re.I),
     'flexbox layout, which Outlook ignores'),
    (re.compile(r'display\s*:\s*(inline-)?grid', re.I),
     'CSS grid layout, which Outlook ignores'),
    (re.compile(r'(?<![-\w])float\s*:\s*(left|right)', re.I),
     'floated columns, which collapse in Outlook'),
    (re.compile(r'position\s*:\s*(absolute|fixed|sticky)', re.I),
     'absolutely positioned elements, which most email clients drop'),
    (re.compile(r'var\(\s*--', re.I),
     'CSS variables, which Gmail and Outlook don\'t support'),
    (re.compile(r'<\s*svg\b', re.I),
     'inline SVG, which Gmail and Outlook don\'t render'),
    (re.compile(r'<\s*(video|audio|canvas)\b', re.I),
     'video, audio or canvas elements, which email clients don\'t play'),
]


def check(html):
    """Return (layout_problems, warnings) for markup about to be sent."""
    body = re.search(r'<body\b.*', html, re.IGNORECASE | re.DOTALL)
    body = body.group(0) if body else html

    problems = [label for pattern, label in _LAYOUT if pattern.search(body)]
    if re.search(r'<\s*(div|section|p|h[1-6])\b', body, re.I) and not re.search(r'<\s*table\b', body, re.I):
        problems.append('no table structure, so widths and columns won\'t hold in Outlook')

    warnings = []
    srcs = re.findall(r'<img\b[^>]*\bsrc\s*=\s*["\']([^"\']*)["\']', body, re.I)
    relative = [s for s in srcs if s and not re.match(r'(https?:|cid:|\{\{)', s, re.I)
                and not s.startswith(_TOKEN.split('{')[0])]
    if relative:
        warnings.append(f'{len(relative)} image(s) point at a file on the designer\'s computer '
                        f'({relative[0][:60]}) and will be broken — embed or upload them')
    if re.search(r'\.svg(["\'?#]|$)', body, re.I) or 'image/svg' in body:
        warnings.append('SVG images won\'t show in Gmail or Outlook — use PNG')
    no_width = [t for t in re.findall(r'<img\b[^>]*>', body, re.I)
                if not re.search(r'\bwidth\s*=', t, re.I)]
    if no_width:
        warnings.append(f'{len(no_width)} image(s) have no width attribute and may render '
                        f'at full size in Outlook')
    if re.search(r'@font-face|fonts\.googleapis|use\.typekit', html, re.I):
        warnings.append('web fonts fall back to a system font in Outlook and Gmail')
    if re.search(r'<link\b[^>]*stylesheet', html, re.I):
        warnings.append('an external stylesheet was removed — styles from it are lost')
    if re.search(r'background(-image)?\s*:[^;"]*url\(', body, re.I):
        warnings.append('CSS background images don\'t show in Outlook desktop — keep text '
                        'readable on the background colour alone')
    if '{{unsubscribe_url}}' not in html and 'unsubscribe' not in body.lower():
        warnings.append('there is no unsubscribe link — add one pointing at '
                        '{{unsubscribe_url}} before this goes into rotation')
    return problems, warnings


# ── Rebuilding the layout ────────────────────────────────────────────────────

_SYSTEM = """\
You convert an HTML mockup of a marketing email into production email HTML that
renders the same in Gmail, Apple Mail and Outlook desktop (which uses Word to
render and supports no modern CSS layout).

Return ONLY the finished HTML document — no prose, no code fence. If anything
could not be reproduced, say so in ONE comment placed straight after the doctype:
<!-- conversion-notes: ... -->

Rules:
- A complete document: <!DOCTYPE html>, <html>, <head> with <meta charset>, <body>.
- Nested tables for all layout, role="presentation", cellpadding/cellspacing="0".
  No flexbox, grid, float, position, CSS variables or inline SVG.
- A 600px centred content column; keep any background colour behind it.
- Inline styles on every element. Keep only a small <style> block in the head,
  and only for media queries.
- Every <img> keeps its src exactly as given, and has width, alt and
  style="display:block;border:0".
- Buttons are a table cell with a background colour and a padded <a>.
- Reproduce the design faithfully: the same colours (by hex), type sizes, weights,
  letter-spacing, spacing and order of sections. It must look like the mockup.
- Keep every word of copy exactly as written. Keep every href exactly as written.
- Leave any {{merge_tag}} exactly where it is.
- Keep a hidden preheader element if the mockup has one.
"""


def rebuild(html, problems, *, api_key=None):
    """Have Claude rewrite the layout in tables. Returns (html, notes)."""
    import anthropic

    api_key = api_key or os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        raise ConversionError(
            'This mockup uses layout Outlook cannot render ('
            + '; '.join(problems) + '), and no Anthropic API key is configured to rebuild it.')
    if len(html) > MAX_REBUILD_CHARS:
        raise ConversionError(
            'This mockup needs its layout rebuilt for email ('
            + '; '.join(problems) + '), but its markup is too large to convert in one go. '
            'Remove unused sections or styles and try again.')

    prompt = ('Problems found in this mockup: ' + '; '.join(problems) +
              '.\n\nRebuild it for email:\n\n' + html)
    try:
        client = anthropic.Anthropic(api_key=api_key)
        with client.messages.stream(
            model=MODEL, max_tokens=MAX_TOKENS, system=_SYSTEM,
            messages=[{'role': 'user', 'content': prompt}],
        ) as stream:
            response = stream.get_final_message()
    except Exception as exc:
        logger.exception('html_email: Claude call failed')
        raise ConversionError(f'The conversion service failed: {exc}') from exc

    if response.stop_reason == 'max_tokens':
        raise ConversionError('The rebuilt email was too long to finish. Try a shorter mockup.')

    raw = ''.join(block.text for block in response.content
                  if getattr(block, 'type', '') == 'text').strip()
    raw = re.sub(r'^```(?:html)?\s*|\s*```$', '', raw).strip()
    start = raw.lower().find('<!doctype')
    if start == -1:
        start = raw.lower().find('<html')
    if start == -1:
        raise ConversionError('The conversion came back without an HTML document.')
    raw = raw[start:]

    notes = ''
    found = re.search(r'<!--\s*conversion-notes\s*:(.*?)-->', raw, re.IGNORECASE | re.DOTALL)
    if found:
        notes = ' '.join(found.group(1).split())
        raw = raw.replace(found.group(0), '', 1)
    return raw.strip(), notes


# ── The whole conversion ─────────────────────────────────────────────────────

def convert(html, *, api_key=None):
    """Hosted-image HTML → {subject, preheader, html, text, notes, rebuilt}."""
    subject, preheader = read_meta(html)

    html = inline_styles(html)
    problems, _ = check(html)
    notes, rebuilt = [], False
    if problems:
        html, model_notes = rebuild(html, problems, api_key=api_key)
        rebuilt = True
        notes.append('Layout rebuilt in tables for Outlook (the mockup used '
                     + '; '.join(problems) + ').')
        if model_notes:
            notes.append(model_notes)

    html = sanitize(html)
    if not html:
        raise ConversionError('The email came out empty.')

    remaining, warnings = check(html)
    for problem in remaining:
        warnings.append(f'still contains {problem}')
    if not subject:
        warnings.append('the mockup names no subject line — set one (a <title> or a '
                        '"SUBJECT:" comment is picked up automatically)')
    if warnings:
        notes.append('Check before approving: ' + '; '.join(warnings) + '.')

    return {
        'subject':   subject,
        'preheader': preheader,
        'html':      html,
        'text':      html_to_text(html),
        'notes':     ' '.join(notes),
        'rebuilt':   rebuilt,
    }


# ── The plain-text alternative ───────────────────────────────────────────────

_VOID  = {'img', 'br', 'hr', 'meta', 'link', 'input', 'col', 'area', 'base', 'wbr', 'source'}
_SKIP  = {'head', 'style', 'script', 'title'}
_BLOCK = {'p', 'div', 'tr', 'table', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li',
          'blockquote', 'section', 'ul', 'ol', 'center'}


class _TextWriter(HTMLParser):
    """Reads an email the way a person would: visible words, links spelt out."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.stack, self.hidden, self.links = [], [], 0, []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in _VOID:
            if tag == 'br' and not self.hidden:
                self.out.append('\n')
            elif tag == 'img' and self.links and not self.hidden and attrs.get('alt'):
                # A linked image is a link whose only words are its alt text.
                self.out.append(attrs['alt'])
            return
        style = (attrs.get('style') or '').replace(' ', '').lower()
        hide = tag in _SKIP or 'display:none' in style or 'mso-hide:all' in style
        self.stack.append((tag, hide))
        self.hidden += hide
        if self.hidden:
            return
        if tag in _BLOCK:
            self.out.append('\n\n')
        elif tag == 'td':
            self.out.append(' ')
        if tag == 'a':
            self.links.append((attrs.get('href') or '', len(self.out)))

    def handle_endtag(self, tag):
        if tag in _VOID or not any(t == tag for t, _ in self.stack):
            return
        while self.stack:
            name, hide = self.stack.pop()
            if not self.hidden and name == 'a' and self.links:
                self._close_link()
            self.hidden -= hide
            if name == tag:
                break
        if not self.hidden and tag in _BLOCK:
            self.out.append('\n\n')

    def _close_link(self):
        href, start = self.links.pop()
        label = _clean_text(''.join(self.out[start:]))
        target = href[7:].split('?')[0] if href.lower().startswith('mailto:') else href
        if (target and not target.startswith('#') and target.lower() != label.lower()
                and (re.match(r'(https?:|mailto:|\{\{)', href, re.I))):
            self.out.append(f' ({target})')

    def handle_data(self, data):
        if not self.hidden:
            self.out.append(data)


def html_to_text(html):
    writer = _TextWriter()
    writer.feed(html)
    writer.close()
    lines = [_clean_text(line) for line in ''.join(writer.out).split('\n')]
    text = '\n'.join(lines)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def _clean_text(text):
    text = text.replace('\xa0', ' ').replace('​', '').replace('‌', '').replace('⁠', '')
    return re.sub(r'[ \t\r\f\v]+', ' ', text).strip()
