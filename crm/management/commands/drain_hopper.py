"""
Management command: send the next batch of first-touch outreach for each
workspace and promote those contacts out of the hopper. Intended to run once
per weekday via Railway Cron Jobs:

  python manage.py drain_hopper

This only ever touches contacts whose sequence was started from the Hopper
page — a lead that nobody pressed "Start Sequence" on sits in the hopper
indefinitely, so this command is a no-op on a workspace that never uses the
button. The batch size per workspace is HeatSettings.cold_lead_emails_per_day;
0 means paused and skips the workspace entirely.

By default the command no-ops on weekends. Pass --force to ignore that guard
(useful when manually testing the drain on a Saturday).
"""

import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Send first-touch outreach to started hopper contacts, per workspace.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--force', action='store_true',
            help='Run even if today is Saturday or Sunday.',
        )
        parser.add_argument(
            '--workspace', type=int, default=None,
            help='Drain only the workspace with this pk (default: all).',
        )

    def handle(self, *args, **options):
        from crm.models import Workspace
        from crm.services import hopper

        # Weekend guard. weekday(): Mon=0 .. Sun=6
        today = timezone.localdate()
        if not options['force'] and today.weekday() >= 5:
            self.stdout.write(self.style.WARNING(
                f'Skipping drain — {today:%A} is a weekend. Use --force to override.'
            ))
            return

        if options['workspace']:
            workspaces = Workspace.objects.filter(pk=options['workspace'])
        else:
            workspaces = Workspace.objects.all()

        total_promoted = 0
        total_failures = 0

        for workspace in workspaces:
            result = hopper.drain(workspace)
            if not result['promoted']:
                if result['reason'] == 'sends_failing':
                    # Nothing was spent, but nothing will go out until someone
                    # looks at it — usually an unverified domain or a bad key.
                    self.stderr.write(self.style.ERROR(
                        f'workspace={workspace.pk} sending is broken, no leads used '
                        f'({result.get("error", "unknown")})'
                    ))
                elif result['reason'] not in (None, 'nothing_started'):
                    self.stdout.write(
                        f'workspace={workspace.pk} skipped ({result["reason"]})'
                    )
                continue

            total_promoted += result['promoted']
            total_failures += result['failed']
            self.stdout.write(
                f'workspace={workspace.pk} promoted={result["promoted"]} '
                f'sent={result["sent"]} failed={result["failed"]}'
            )

        self.stdout.write(self.style.SUCCESS(
            f'drain_hopper complete — promoted={total_promoted} failures={total_failures}'
        ))
