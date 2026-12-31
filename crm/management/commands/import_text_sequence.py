"""
Management command: import a text-only email sequence into a campaign.

  python manage.py import_text_sequence crm/data/text_sequences/foundersmatch-founders.json --workspace 1

The sibling of `import_designed_emails`, for the copy that arrives as writing
rather than as a build artifact: no HTML, no images, no export pipeline. Each
email carries its position in the sequence — `step`, `track` and `delay_days` —
so a pack describing "three variants then two follow-ups" lands as something the
sequence engine can actually walk rather than a flat list somebody has to wire
up by hand afterwards.

Merge fields are written as `{{first_name}}` and friends in the JSON; nothing
here rewrites content, so what you read in the file is what goes out.

Re-running is safe. Variants match on their label within the campaign, so a
corrected line updates in place instead of duplicating. Review state survives an
update unless the content actually changed, in which case an approval no longer
describes what would send and is withdrawn.

Imports land paused by default: a sequence should be read end to end before any
of it can reach a lead.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = 'Import a text-only email sequence into a campaign as stepped A/B variants.'

    def add_arguments(self, parser):
        parser.add_argument('path', help='Path to the sequence JSON.')
        parser.add_argument(
            '--workspace', type=int, required=True,
            help='Workspace pk to import into.',
        )
        parser.add_argument(
            '--campaign', default=None,
            help='Campaign name to create or update (default: the name in the file).',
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

    def handle(self, *args, **options):
        from crm.models import Campaign, EmailVariant, Workspace

        path = Path(options['path'])
        if not path.exists():
            raise CommandError(f'No sequence file at {path}')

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

        parsed = [self._parse(entry, path) for entry in emails]
        self._check_shape(parsed, path)

        name = options['campaign'] or payload.get('campaign', {}).get('name') or path.stem
        # Campaign names are not unique in the schema, so match on name within the
        # workspace and take the existing one rather than accumulating duplicates.
        campaign = Campaign.objects.filter(workspace=workspace, name=name).first()
        if campaign is None:
            campaign = Campaign.objects.create(workspace=workspace, name=name)
            self.stdout.write(f'Created campaign "{name}" (pk={campaign.pk})')
        else:
            self.stdout.write(f'Updating campaign "{name}" (pk={campaign.pk})')

        created = updated = reset = 0

        with transaction.atomic():
            for entry in parsed:
                variant = EmailVariant.objects.filter(
                    campaign=campaign, label=entry['label'],
                ).first()

                if variant is None:
                    EmailVariant.objects.create(
                        workspace    = workspace,
                        campaign     = campaign,
                        label        = entry['label'],
                        subject_line = entry['subject'],
                        body         = entry['text'],
                        step_number  = entry['step'],
                        track        = entry['track'],
                        delay_days   = entry['delay_days'],
                        status       = options['status'],
                    )
                    created += 1
                    continue

                content_changed = (
                    variant.body != entry['text']
                    or variant.subject_line != entry['subject']
                )

                variant.subject_line = entry['subject']
                variant.body         = entry['text']
                variant.step_number  = entry['step']
                variant.track        = entry['track']
                variant.delay_days   = entry['delay_days']

                fields = ['subject_line', 'body', 'step_number', 'track',
                          'delay_days', 'last_edited_at']

                # An approval applies to the email that was approved. If the copy
                # moved, the approval no longer describes what would go out.
                if options['reset_review'] or (content_changed and variant.review_status != 'pending'):
                    variant.review_status  = 'pending'
                    variant.review_comment = ''
                    variant.reviewed_at    = None
                    variant.reviewed_by    = ''
                    fields += ['review_status', 'review_comment', 'reviewed_at', 'reviewed_by']
                    reset += 1

                variant.save(update_fields=fields)
                updated += 1

        self._describe(parsed)
        self.stdout.write(self.style.SUCCESS(
            f'import_text_sequence complete — created={created} updated={updated} '
            f'review_reset={reset} campaign_pk={campaign.pk}'
        ))
        self.stdout.write(f'Preview at /campaigns/{campaign.pk}/preview/')

    def _parse(self, entry, path):
        label   = (entry.get('label') or '')[:100]
        subject = (entry.get('subject') or '')[:500]
        text    = entry.get('text') or ''

        if not label:
            raise CommandError(f'An email in {path} has no label.')
        if not subject:
            raise CommandError(f'{label} has no subject line.')
        if not text:
            raise CommandError(f'{label} has no body.')

        step = entry.get('step', 1)
        if not isinstance(step, int) or step < 1:
            raise CommandError(f'{label} has step={step!r}; steps start at 1.')

        delay = entry.get('delay_days', 0)
        if not isinstance(delay, int) or delay < 0:
            raise CommandError(f'{label} has delay_days={delay!r}; it cannot be negative.')

        return {
            'label': label, 'subject': subject, 'text': text,
            'step': step, 'track': (entry.get('track') or '')[:20], 'delay_days': delay,
        }

    def _check_shape(self, parsed, path):
        """Catch sequences that would silently never send."""
        steps = sorted({e['step'] for e in parsed})

        if steps[0] != 1:
            raise CommandError(
                f'{path} starts at step {steps[0]}. Step 1 is the first touch the '
                f'hopper sends; without it nothing later becomes due.'
            )

        missing = [s for s in range(1, steps[-1] + 1) if s not in steps]
        if missing:
            raise CommandError(
                f'{path} skips step {", ".join(str(m) for m in missing)}. A contact '
                f'walks the steps in order, so a gap stalls the sequence there.'
            )

        for step in steps:
            at_step = [e for e in parsed if e['step'] == step]
            tracked   = [e for e in at_step if e['track']]
            untracked = [e for e in at_step if not e['track']]
            if tracked and untracked:
                raise CommandError(
                    f'Step {step} in {path} mixes tracked and untracked emails. '
                    f'Untracked emails at a step are the fallback for every track, '
                    f'so the tracked ones there would never be chosen.'
                )

            delays = {e['delay_days'] for e in at_step}
            if len(delays) > 1:
                raise CommandError(
                    f'Step {step} in {path} has more than one delay '
                    f'({sorted(delays)}). Every email at a step goes out on the same '
                    f'schedule, so only one of these would be honoured.'
                )

        first_delay = next(e['delay_days'] for e in parsed if e['step'] == 1)
        if first_delay:
            self.stderr.write(self.style.WARNING(
                f'Step 1 has delay_days={first_delay}, which is ignored — the first '
                f'email goes out when the hopper releases the lead.'
            ))

    def _describe(self, parsed):
        """Print the schedule as it will actually run."""
        day = 0
        for step in sorted({e['step'] for e in parsed}):
            at_step = sorted((e for e in parsed if e['step'] == step),
                             key=lambda e: (e['track'], e['label']))
            day += at_step[0]['delay_days'] if step > 1 else 0
            for entry in at_step:
                track = f'track {entry["track"]}' if entry['track'] else 'all tracks'
                self.stdout.write(
                    f'  step {step}  day {day:<3} {track:<11} {entry["subject"]}'
                )
