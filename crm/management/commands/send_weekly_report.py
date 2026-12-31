"""
Management command: mail every member of each workspace its weekly sending report.

  python manage.py send_weekly_report               # only acts Friday 6pm Central
  python manage.py send_weekly_report --dry-run     # print, send nothing, any time
  python manage.py send_weekly_report --force       # send now regardless of the clock
  python manage.py send_weekly_report --to me@x.com  # test: every report to one address, now

Railway cron runs in UTC and does not follow daylight saving, so 6pm Central is
23:00 UTC for most of the year and 00:00 UTC the following day in winter. The
weekly-report service's cron (0 0,23 * * 5,6, set on the service in Railway) fires
at both, and this command decides which one is
real by looking at the clock in Chicago. Keeping the rule here rather than in two
seasonal cron expressions means nobody has to remember to edit the schedule in
March and November.

Sent the same way as the per-batch report (crm/batch_report.py): system key and
address, no EmailThread so warming never counts it, one message per member, and
tagged so the bounce webhook ignores it.
"""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)

REPORT_TZ = ZoneInfo('America/Chicago')
REPORT_WEEKDAY = 4  # Friday
REPORT_HOUR = 18


class Command(BaseCommand):
    help = "Mail every member of each workspace its weekly sending report."

    def add_arguments(self, parser):
        parser.add_argument(
            '--force', action='store_true',
            help='Send now, whatever the time in Chicago.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Print each report and its recipients without sending.',
        )
        parser.add_argument(
            '--to', default=None,
            help='Send every report to this one address instead of the members, '
                 'now, with [Test] in the subject.',
        )
        parser.add_argument(
            '--workspace', type=int, default=None,
            help='Report only the workspace with this pk (default: all).',
        )

    def handle(self, *args, **options):
        from crm import weekly_report
        from crm.models import Workspace
        from crm.services.resend import send as _resend_send
        from crm.views import _auth_mail_credentials

        now = datetime.now(REPORT_TZ)
        on_time = now.weekday() == REPORT_WEEKDAY and now.hour == REPORT_HOUR
        if not (on_time or options['force'] or options['dry_run'] or options['to']):
            self.stdout.write(
                f'Not report time in Chicago ({now:%A %H:%M %Z}) — skipping.'
            )
            return

        today = now.date()
        workspaces = Workspace.objects.all().order_by('pk')
        if options['workspace']:
            workspaces = workspaces.filter(pk=options['workspace'])

        sent = failed = skipped = 0
        for workspace in workspaces:
            report = weekly_report.build(workspace, today=today)
            if not weekly_report.should_send(report):
                skipped += 1
                continue

            to = [options['to']] if options['to'] else weekly_report.recipients(workspace)
            if not to:
                self.stdout.write(f'workspace={workspace.pk} has no member with an email address')
                skipped += 1
                continue

            subject, body = weekly_report.render(report)
            if options['to']:
                subject = f'[Test] {subject}'

            if options['dry_run']:
                self.stdout.write(f'--- workspace={workspace.pk} to={", ".join(to)}')
                self.stdout.write(f'Subject: {subject}\n')
                self.stdout.write(body)
                continue

            key, from_addr = _auth_mail_credentials(to[0], workspace=workspace)
            if not key:
                self.stderr.write(self.style.ERROR(
                    f'workspace={workspace.pk} no Resend key — set AUTH_RESEND_API_KEY'
                ))
                failed += len(to)
                continue

            # One message per admin rather than one with every admin in To, so
            # nobody's address is shown to the others and one rejected mailbox
            # does not take the rest down with it.
            for address in to:
                try:
                    _resend_send(
                        key, from_addr=from_addr, to=[address],
                        subject=subject, text=body,
                        custom_variables={'model_type': 'weekly_report'},
                    )
                    sent += 1
                except Exception as exc:
                    failed += 1
                    logger.exception('weekly report to %s failed', address)
                    self.stderr.write(self.style.ERROR(
                        f'workspace={workspace.pk} to={address} failed: {exc}'
                    ))

        self.stdout.write(self.style.SUCCESS(
            f'send_weekly_report complete — sent={sent} failed={failed} skipped={skipped}'
        ))
