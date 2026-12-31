"""
Management command: send whichever sequence steps are due, per workspace.
Intended to run once per weekday via Railway Cron Jobs:

  python manage.py run_sequences

This is the follow-up half of outreach. `drain_hopper` sends step 1 to leads
somebody released from the hopper; this sends steps 2 and beyond once each step's
delay has elapsed. A contact who replied, unsubscribed, complained or hard-bounced
is skipped, so the sequence stops the moment there is a reason to stop.

Nothing here can start a sequence. A contact only becomes eligible after step 1
has gone out, which means a workspace where nobody pressed "Start Sequence" is
untouched by this command.

Like the drain it no-ops at weekends unless --force is passed, and it spends the
same HeatSettings.cold_lead_emails_per_day budget — the two commands share one cap
because the sending domain does not care which of them sent an email.
"""

import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Send due follow-up steps for campaign sequences, per workspace.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--force', action='store_true',
            help='Run even if today is Saturday or Sunday.',
        )
        parser.add_argument(
            '--workspace', type=int, default=None,
            help='Run only the workspace with this pk (default: all).',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help="Override the workspace's daily cap for this run.",
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what is due without sending anything.',
        )

    def handle(self, *args, **options):
        from crm.models import Workspace
        from crm import sequences

        today = timezone.localdate()
        if not options['force'] and today.weekday() >= 5:
            self.stdout.write(self.style.WARNING(
                f'Skipping sequences — {today:%A} is a weekend. Use --force to override.'
            ))
            return

        if options['workspace']:
            workspaces = Workspace.objects.filter(pk=options['workspace'])
        else:
            workspaces = Workspace.objects.all()

        total_sent = 0
        total_failed = 0

        for workspace in workspaces:
            if options['dry_run']:
                pending = sequences.due(workspace, limit=options['limit'])
                self.stdout.write(
                    f'workspace={workspace.pk} due={len(pending)} (dry run, nothing sent)'
                )
                for contact in pending[:20]:
                    campaign = contact.assigned_campaign or contact.campaign
                    variant = (sequences.variant_for(campaign, contact)
                               if campaign else None)
                    self.stdout.write(
                        f'   {contact.email} step={contact.sequence_step} '
                        f'track={contact.sequence_track or "-"} '
                        f'next={variant.label[:40] if variant else "(nothing active)"}'
                    )
                continue

            result = sequences.run(workspace, limit=options['limit'])

            if result['reason'] in ('daily_cap_is_zero', 'no_resend_api_key'):
                self.stdout.write(f'workspace={workspace.pk} skipped ({result["reason"]})')
                continue
            if result['reason'] == 'nothing_due':
                continue

            total_sent += result['sent']
            total_failed += result['failed']
            self.stdout.write(
                f'workspace={workspace.pk} sent={result["sent"]} '
                f'failed={result["failed"]} finished={result["finished"]} '
                f'skipped={result["skipped"]}'
            )

        if not options['dry_run']:
            self.stdout.write(self.style.SUCCESS(
                f'run_sequences complete — sent={total_sent} failed={total_failed}'
            ))
