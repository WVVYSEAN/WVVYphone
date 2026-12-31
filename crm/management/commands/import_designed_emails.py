"""
Management command: import designed emails exported from the email build system.

  python manage.py import_designed_emails crm/data/designed_emails/casa-series.json --workspace 1

The JSON is produced by `email export <campaign>` in the visit-zihua repo, which
resolves every merge field from its campaign defaults and rewrites image paths to
hosted URLs before writing. So what arrives here is finished: nothing in this
command renders, substitutes or rewrites content, and it should stay that way —
the build system owns Outlook compatibility and this side owns delivery.

Re-running is safe. Variants are matched on their label within the campaign, so
a corrected export updates in place instead of duplicating. Client review state
is deliberately preserved on update unless --reset-review is passed: re-importing
to fix a typo should not silently discard an approval, and shipping a changed
email as still-approved is the mistake worth guarding against, so a changed body
moves an approved email back to pending.

Sequence structure comes from the export too. Each entry carries the `day` it goes
out on and the A/B `track` it belongs to, which is enough to reconstruct step
numbers and per-step gaps. Without this a four-email sequence would import as four
variants all sitting at step 1, and the round-robin would hand someone the closing
letter as their first contact.

Structure and cadence are treated differently on re-import. Step numbers and tracks
always follow the export, because they describe the sequence the designer built.
Gaps are only taken from the export when a variant is first created, because the
campaign screen exists precisely so someone can retune the timing; silently
reverting their spacing on the next content fix would be its own bug. Pass
--reset-timing to take the export's cadence anyway.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


def sequence_plan(emails):
    """
    Work out each email's step number and the gap in days before it.

    Days in the export are cumulative from the first email, while `delay_days` is
    the wait after the previous step, so 0/7/14 becomes 0/7/7. Emails sharing a day
    share a step, which is what an A/B pair is.

    @param emails: list[dict] Entries from the export payload.
    @returns: dict[int, tuple[int, int]] Index in `emails` -> (step_number, delay_days).
              Empty when the export carries no day information, leaving the model
              defaults — a single-step A/B test — untouched.
    """
    days = sorted({e['day'] for e in emails if e.get('day') is not None})
    if not days:
        return {}

    step_of = {day: i + 1 for i, day in enumerate(days)}
    gap_of = {}
    previous = 0
    for day in days:
        gap_of[day] = max(0, day - previous)
        previous = day

    plan = {}
    for i, entry in enumerate(emails):
        day = entry.get('day')
        if day is None:
            # Nothing to place it against; leave it as a first touch.
            plan[i] = (1, 0)
        else:
            plan[i] = (step_of[day], gap_of[day])
    return plan


class Command(BaseCommand):
    help = 'Import designed emails (HTML + plain text) into a campaign as A/B variants.'

    def add_arguments(self, parser):
        parser.add_argument('path', help='Path to the export JSON.')
        parser.add_argument(
            '--workspace', type=int, required=True,
            help='Workspace pk to import into.',
        )
        parser.add_argument(
            '--campaign', default=None,
            help='Campaign name to create or update (default: the name in the export).',
        )
        parser.add_argument(
            '--status', default='paused', choices=['active', 'paused'],
            help='Variant status on import. Defaults to paused so an import cannot '
                 'put unreviewed email into the send rotation.',
        )
        parser.add_argument(
            '--reset-review', action='store_true',
            help='Return every imported email to "awaiting review", discarding prior sign-off.',
        )
        parser.add_argument(
            '--reset-timing', action='store_true',
            help="Overwrite per-step gaps with the export's, discarding any retuning "
                 'done on the campaign screen.',
        )

    def handle(self, *args, **options):
        from crm.models import Campaign, EmailVariant, Workspace

        path = Path(options['path'])
        if not path.exists():
            raise CommandError(f'No export file at {path}')

        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except json.JSONDecodeError as exc:
            raise CommandError(f'{path} is not valid JSON: {exc}')

        emails = payload.get('emails') or []
        if not emails:
            raise CommandError(f'{path} contains no emails.')

        try:
            workspace = Workspace.objects.get(pk=options['workspace'])
        except Workspace.DoesNotExist:
            available = ', '.join(
                f'{w.pk}={w.name}' for w in Workspace.objects.all()[:20]
            ) or 'none'
            raise CommandError(
                f'No workspace with pk={options["workspace"]}. Available: {available}'
            )

        name = options['campaign'] or payload.get('campaign', {}).get('name') or path.stem
        # Campaign names are not unique in the schema, so match on name within the
        # workspace and take the existing one rather than accumulating duplicates
        # every time this runs.
        campaign = Campaign.objects.filter(workspace=workspace, name=name).first()
        if campaign is None:
            campaign = Campaign.objects.create(workspace=workspace, name=name)
            self.stdout.write(f'Created campaign "{name}" (pk={campaign.pk})')
        else:
            self.stdout.write(f'Updating campaign "{name}" (pk={campaign.pk})')

        created = updated = reset = 0
        plan = sequence_plan(emails)

        with transaction.atomic():
            for index, entry in enumerate(emails):
                step_number, delay_days = plan.get(index, (1, 0))
                # Stored lower case to match what the sequence engine assigns to a
                # contact; a track comparison that is case sensitive would silently
                # strand everyone mid-sequence.
                track = (entry.get('track') or '').strip().lower()[:20]

                label = (entry.get('label') or entry.get('id') or '')[:100]
                if not label:
                    raise CommandError(f'An email in {path} has neither label nor id.')

                html = entry.get('html') or ''
                text = entry.get('text') or ''
                if not html or not text:
                    raise CommandError(
                        f'{label} is missing its {"HTML" if not html else "plain-text"} part. '
                        'Every email must ship both.'
                    )

                variant = EmailVariant.objects.filter(campaign=campaign, label=label).first()

                if variant is None:
                    EmailVariant.objects.create(
                        workspace    = workspace,
                        campaign     = campaign,
                        label        = label,
                        subject_line = (entry.get('subject') or '')[:500],
                        body         = text,
                        body_html    = html,
                        preheader    = (entry.get('preheader') or '')[:255],
                        status       = options['status'],
                        step_number  = step_number,
                        track        = track,
                        delay_days   = delay_days,
                    )
                    created += 1
                    continue

                content_changed = (
                    variant.body_html != html
                    or variant.body != text
                    or variant.subject_line != (entry.get('subject') or '')[:500]
                )

                variant.subject_line = (entry.get('subject') or '')[:500]
                variant.body         = text
                variant.body_html    = html
                variant.preheader    = (entry.get('preheader') or '')[:255]
                variant.step_number  = step_number
                variant.track        = track

                fields = [
                    'subject_line', 'body', 'body_html', 'preheader',
                    'step_number', 'track', 'last_edited_at',
                ]

                if options['reset_timing']:
                    variant.delay_days = delay_days
                    fields.append('delay_days')

                # An approval applies to the email that was approved. If the
                # content moved, the approval no longer describes what would go
                # out, so it is withdrawn rather than carried forward.
                if options['reset_review'] or (content_changed and variant.review_status != 'pending'):
                    variant.review_status  = 'pending'
                    variant.review_comment = ''
                    variant.reviewed_at    = None
                    variant.reviewed_by    = ''
                    fields += ['review_status', 'review_comment', 'reviewed_at', 'reviewed_by']
                    reset += 1

                variant.save(update_fields=fields)
                updated += 1

        self.stdout.write(self.style.SUCCESS(
            f'import_designed_emails complete — created={created} updated={updated} '
            f'review_reset={reset} campaign_pk={campaign.pk}'
        ))
        self.stdout.write(f'Preview at /campaigns/{campaign.pk}/preview/')
