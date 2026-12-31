"""
One-shot: create the WVVY '9/21/26 intro email' campaign from the glow-up PDF.

  python manage.py setup_wvvy_intro_email
  python manage.py setup_wvvy_intro_email --workspace 1
  python manage.py setup_wvvy_intro_email --status paused

Hosts the designed page as an EmailImage, builds Outlook-safe HTML around it
(with live CTA links + {{unsubscribe_url}}), and writes an active designed
variant on a campaign named '9/21/26 intro email' in the WVVYReach workspace.
Re-running updates in place.
"""

from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


CAMPAIGN_NAME = '9/21/26 intro email'
VARIANT_LABEL = 'Intro — glow up'
SUBJECT = 'Your brand called. It wants a glow up.'
PREHEADER = 'An unsolicited portfolio, delivered with confidence.'

SITE = 'https://wvystudio.com'
MAIL = 'mailto:hello@wvystudio.com'

_ASSET_DIR = (
    Path(__file__).resolve().parents[2] / 'data' / 'designed_emails' / 'wvvy-glowup'
)


def _absolute(url: str) -> str:
    base = (getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    return f'{base}{url}' if url.startswith('/') else url


def _html(image_url: str) -> str:
    alt = (
        'Your brand called. It wants a glow up. '
        'WVVY — a creative studio for brands, websites, campaigns and social.'
    )
    return f'''<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light only" />
  <title>{SUBJECT}</title>
  <!--[if mso]>
  <noscript>
    <xml>
      <o:OfficeDocumentSettings xmlns:o="urn:schemas-microsoft-com:office:office">
        <o:PixelsPerInch>96</o:PixelsPerInch>
      </o:OfficeDocumentSettings>
    </xml>
  </noscript>
  <![endif]-->
  <style type="text/css">
    body, table, td, a {{ -webkit-text-size-adjust: 100%; -ms-text-size-adjust: 100%; }}
    table, td {{ border-collapse: collapse; mso-table-lspace: 0pt; mso-table-rspace: 0pt; }}
    img {{ border: 0; height: auto; line-height: 100%; outline: none; text-decoration: none; -ms-interpolation-mode: bicubic; }}
  </style>
</head>
<body style="margin:0;padding:0;background-color:#0e0d0b;">
  <div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">
    {PREHEADER}&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;
  </div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
         style="background-color:#0e0d0b;">
    <tr>
      <td align="center" style="padding:0;">
        <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
               style="width:600px;max-width:600px;background-color:#0e0d0b;">
          <tr>
            <td style="padding:0;font-size:0;line-height:0;">
              <a href="{SITE}" style="text-decoration:none;">
                <img src="{image_url}" width="600" alt="{alt}"
                     style="display:block;width:100%;max-width:600px;height:auto;border:0;" />
              </a>
            </td>
          </tr>
          <tr>
            <td align="center"
                style="padding:28px 24px 8px 24px;background-color:#0e0d0b;
                       font-family:Arial,Helvetica,sans-serif;font-size:12px;
                       letter-spacing:0.12em;text-transform:uppercase;">
              <a href="{MAIL}"
                 style="color:#ffffff;text-decoration:none;font-weight:bold;">
                Let&rsquo;s talk&nbsp;&rarr;
              </a>
              <span style="color:#666666;">&nbsp;&nbsp;|&nbsp;&nbsp;</span>
              <a href="{SITE}" style="color:#ffffff;text-decoration:none;">
                wvystudio.com
              </a>
              <span style="color:#666666;">&nbsp;&nbsp;|&nbsp;&nbsp;</span>
              <a href="{MAIL}" style="color:#ffffff;text-decoration:none;">
                Reply to this email&nbsp;&rarr;
              </a>
            </td>
          </tr>
          <tr>
            <td align="center"
                style="padding:16px 24px 40px 24px;background-color:#0e0d0b;
                       font-family:Arial,Helvetica,sans-serif;font-size:11px;
                       letter-spacing:0.08em;text-transform:uppercase;color:#777777;">
              Dallas, TX
              &nbsp;&middot;&nbsp;
              <a href="{SITE}" style="color:#777777;text-decoration:underline;">wvystudio.com</a>
              &nbsp;&middot;&nbsp;
              <a href="{MAIL}" style="color:#777777;text-decoration:underline;">hello@wvystudio.com</a>
              <br /><br />
              <a href="{{{{unsubscribe_url}}}}"
                 style="color:#777777;text-decoration:underline;">Unsubscribe</a>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
'''


def _text() -> str:
    return f'''AN UNSOLICITED PORTFOLIO, DELIVERED WITH CONFIDENCE.

Your brand called.
It wants a glow up.

FRESH IDEAS / SEASONED BRAINS / IMPECCABLE TASTE
100+ YEARS OF EXPERIENCE

────────────────────────────────

WE'RE WVVY

We're a creative studio that helps new and existing brands look, feel and
perform like what they're actually capable of.

Whether you're launching something new or giving an existing brand a
much-needed refresh, we're here to make the process simple, fun and
insanely effective.

• Brand identity
• Website design
• Social content
• Campaigns & more

────────────────────────────────

A FEW THINGS WE'VE BEEN UP TO
View more: {SITE}

• Packaging — Brand + Launch
• Beauty — Brand + Packaging
• Sport — Campaign + Print
• Music — Album + Campaign
• Spaces — Experiential + Set
• Gaming — Launch + Social

────────────────────────────────

STRATEGY MEETS GOOD TASTE

We take the work seriously. Ourselves, considerably less so.

No bloated agency nonsense. No creative theater. Just really good people,
smart thinking, and work that makes you look as good as you are.

Let's talk: {MAIL}

────────────────────────────────

GOOD BRANDS / MAKE A BRIGHTER WORLD

Let's build something great together.

If there's anything you're building, launching, refreshing or quietly
embarrassed by, we'd love to take a look.

Reply to this email: {MAIL}

────────────────────────────────

wvvy — creative for a more interesting tomorrow.
Dallas, TX | {SITE}
hello@wvystudio.com

Unsubscribe: {{{{unsubscribe_url}}}}
'''


class Command(BaseCommand):
    help = "Create the WVVYReach '9/21/26 intro email' designed campaign from the glow-up PDF art."

    def add_arguments(self, parser):
        parser.add_argument(
            '--workspace', type=int, default=None,
            help='Workspace pk. Default: first workspace whose name looks like WVVY.',
        )
        parser.add_argument(
            '--status', default='active', choices=['active', 'paused'],
            help='Variant status (default active — ready to send).',
        )
        parser.add_argument(
            '--name', default=CAMPAIGN_NAME,
            help=f'Campaign name (default: {CAMPAIGN_NAME!r}).',
        )

    def handle(self, *args, **options):
        from crm.models import Campaign, EmailImage, EmailVariant, Workspace

        image_path = _ASSET_DIR / 'full.jpg'
        if not image_path.exists():
            raise CommandError(f'Missing artwork at {image_path}')

        workspace = self._workspace(options['workspace'])
        name = options['name']

        with transaction.atomic():
            campaign = Campaign.objects.filter(workspace=workspace, name=name).first()
            if campaign is None:
                campaign = Campaign.objects.create(workspace=workspace, name=name)
                self.stdout.write(f'Created campaign "{name}" (pk={campaign.pk})')
            else:
                self.stdout.write(f'Updating campaign "{name}" (pk={campaign.pk})')

            record = EmailImage.objects.create(
                workspace=workspace,
                name=f'{name} — full page'[:200],
            )
            record.image.save(
                'wvvy-glowup-full.jpg',
                ContentFile(image_path.read_bytes()),
                save=True,
            )
            image_url = _absolute(record.image.url)

            html = _html(image_url)
            text = _text()

            variant = EmailVariant.objects.filter(
                campaign=campaign, label=VARIANT_LABEL,
            ).first()
            if variant is None:
                variant = EmailVariant.objects.create(
                    workspace=workspace,
                    campaign=campaign,
                    label=VARIANT_LABEL,
                    subject_line=SUBJECT,
                    body=text,
                    body_html=html,
                    preheader=PREHEADER,
                    status=options['status'],
                    step_number=1,
                    delay_days=0,
                )
                self.stdout.write(f'Created variant "{VARIANT_LABEL}" (pk={variant.pk})')
            else:
                variant.subject_line = SUBJECT
                variant.body = text
                variant.body_html = html
                variant.preheader = PREHEADER
                variant.status = options['status']
                variant.step_number = 1
                variant.save(update_fields=[
                    'subject_line', 'body', 'body_html', 'preheader',
                    'status', 'step_number', 'last_edited_at',
                ])
                self.stdout.write(f'Updated variant "{VARIANT_LABEL}" (pk={variant.pk})')

        self.stdout.write(self.style.SUCCESS(
            f'Done. Workspace={workspace.pk} ({workspace.name}) '
            f'campaign={campaign.pk} variant={variant.pk} '
            f'designed={variant.is_designed} image={image_url}'
        ))

    def _workspace(self, pk):
        from crm.models import Workspace

        if pk is not None:
            try:
                return Workspace.objects.get(pk=pk)
            except Workspace.DoesNotExist as exc:
                available = ', '.join(
                    f'{w.pk}={w.name}' for w in Workspace.objects.all()[:30]
                ) or 'none'
                raise CommandError(
                    f'No workspace pk={pk}. Available: {available}'
                ) from exc

        # Prefer the studio workspace by exact name; fall back to a unique
        # case-insensitive match so a renamed copy still works.
        preferred = Workspace.objects.filter(name__iexact='WVVYReach').first()
        if preferred is not None:
            return preferred

        matches = list(
            Workspace.objects.filter(name__icontains='wvvy').order_by('pk')
        )
        if len(matches) == 1:
            return matches[0]
        if not matches:
            available = ', '.join(
                f'{w.pk}={w.name}' for w in Workspace.objects.all()[:30]
            ) or 'none'
            raise CommandError(
                'No workspace named WVVYReach. Pass --workspace <pk>. '
                f'Available: {available}'
            )
        choices = ', '.join(f'{w.pk}={w.name}' for w in matches)
        raise CommandError(
            f'More than one WVVY-ish workspace ({choices}). Pass --workspace <pk>.'
        )
