"""
Management command: the whole daily outreach job, under one shared send budget.
This is what the cron should call:

  python manage.py run_outreach

`drain_hopper` and `run_sequences` each apply HeatSettings.cold_lead_emails_per_day
on their own, so running them back to back would spend the cap twice and send up to
double the intended volume in a day. A daily cap that only holds when you don't use
both halves of the product isn't a cap, and on a warming domain the overshoot is
exactly what gets a sender throttled.

Follow-ups go first and first touches get what's left. Someone already receiving a
sequence was promised the rest of it, whereas a lead sitting in the hopper has been
promised nothing and loses only a day. Starting new conversations at the expense of
finishing existing ones is also the worse trade for replies.

Both halves remain available separately for manual and targeted runs.

The run holds an advisory lock, because a cap enforced inside one process means
nothing if two processes run at once: both read the same head of the queue and
both email it. See crm.services.locks.

This is also where the warming ramp is evaluated, once per workspace per day and
before any of the budget is spent. Warming deliberately has no cron of its own: a
second Railway service is a second thing that can be misconfigured, and that is
exactly how the sender came to spend a week running a web server. See crm.warming.
"""

import logging
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.utils import timezone

logger = logging.getLogger(__name__)

# Sends go out at 9am US Eastern, the start of the business day for the audience
# these campaigns are aimed at. Cron only speaks UTC, and 9am Eastern is 13:00 UTC
# in summer and 14:00 UTC in winter, so railway.outreach.toml fires at both and the
# --scheduled run here keeps whichever one is actually 9am in New York. The clock
# change is handled by the timezone database, not by anyone remembering to edit a
# cron line twice a year.
SEND_TZ   = ZoneInfo('America/New_York')
SEND_HOUR = 9


class Command(BaseCommand):
    help = 'Run follow-up steps then first-touch outreach, sharing one daily cap.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--force', action='store_true',
            help='Run even if today is Saturday or Sunday.',
        )
        parser.add_argument(
            '--scheduled', action='store_true',
            help='Only send if it is now 9am US Eastern. The cron passes this; a '
                 'manual run leaves it off and sends whenever it is run.',
        )
        parser.add_argument(
            '--workspace', type=int, default=None,
            help='Run only the workspace with this pk (default: all).',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help="Override the workspace's daily cap for this run.",
        )

    def handle(self, *args, **options):
        from crm.services.locks import OUTREACH, exclusive

        # Held across the whole run, not just the two halves separately, so a
        # second run cannot slip in between follow-ups and first touches and
        # spend the cap again. The lock is re-entrant within a connection, so the
        # calls below take it again harmlessly.
        with exclusive(OUTREACH) as acquired:
            if not acquired:
                self.stdout.write(self.style.WARNING(
                    'Another outreach run is already in progress — skipping.'
                ))
                return
            self._run(**options)

    def _run(self, **options):
        from crm.models import Workspace
        from crm.services import hopper
        from crm import batch_copies, batch_report, sequences, warming

        if options.get('scheduled'):
            now = timezone.localtime(timezone=SEND_TZ)
            if now.hour != SEND_HOUR:
                self.stdout.write(
                    f'Not sending — it is {now:%H:%M} in New York, and the scheduled '
                    f'send is at {SEND_HOUR}:00. The other daily trigger covers it.'
                )
                return

        # The business day is Eastern, so a weekend is too.
        today = timezone.localdate(timezone=SEND_TZ)
        if options['workspace']:
            workspaces = Workspace.objects.filter(pk=options['workspace'])
        else:
            workspaces = Workspace.objects.all()

        grand_total = 0

        for workspace in workspaces:
            weekend_plan = warming.plan_for(workspace)
            if (not options['force'] and today.weekday() >= 5
                    and not (weekend_plan and weekend_plan.enabled
                             and weekend_plan.send_weekends)):
                self.stdout.write(self.style.WARNING(
                    f'workspace={workspace.pk} skipping weekend outreach.'
                ))
                continue
            # Before a single email goes out, so the cap the two halves below
            # spend is the one today's decision produced. An explicit --limit is
            # still evaluated against, because the ramp should record what
            # happened at the volume it was watching even on a manual run.
            plan = warming.evaluate(workspace)
            if plan is not None:
                self.stdout.write(
                    f'workspace={workspace.pk} warming stage={plan.stage + 1} '
                    f'cap={plan.current_cap()} status={plan.status}'
                    + (f' — {plan.hold_reason}' if plan.hold_reason else '')
                )

            cap = warming.daily_cap(workspace) if options['limit'] is None else options['limit']
            if cap <= 0:
                continue

            # Anything already sent today — a manual send, an AI reply, a drip —
            # has spent the same reputation this cap exists to protect, so it
            # comes out of the budget rather than being sent on top of it.
            cap = max(0, cap - warming.sent_today(workspace))
            if cap <= 0:
                self.stdout.write(
                    f'workspace={workspace.pk} budget already spent today — skipping'
                )
                continue

            batch_started = timezone.now()
            followups = sequences.run(workspace, limit=cap)
            spent = followups['sent']

            remaining = cap - spent
            first_touches = {'promoted': 0, 'sent': 0, 'failed': 0, 'reason': 'cap_spent'}
            if remaining > 0:
                first_touches = hopper.drain(workspace, limit=remaining)

            total = spent + first_touches['sent']
            grand_total += total

            if first_touches.get('reason') == 'sends_failing':
                self.stderr.write(self.style.ERROR(
                    f'workspace={workspace.pk} sending is broken, no leads used '
                    f'({first_touches.get("error", "unknown")})'
                ))

            failed = followups['failed'] + first_touches['failed']
            if total or failed:
                self.stdout.write(
                    f'workspace={workspace.pk} cap={cap} '
                    f'followups={spent} first_touches={first_touches["sent"]} '
                    f'failed={failed}'
                )
                # The admins hear about every batch — above all one that sent
                # nothing, which is otherwise indistinguishable from a quiet day.
                reached = batch_report.send(
                    workspace, sent=total, failed=failed,
                    error=(first_touches.get('error', '')
                           if first_touches.get('reason') == 'sends_failing' else ''),
                )
                self.stdout.write(f'workspace={workspace.pk} batch report sent to {reached} admin(s)')
                copies = batch_copies.send(workspace, since=batch_started)
                if copies:
                    self.stdout.write(f'workspace={workspace.pk} {copies} template copy(ies) sent for review')

        self.stdout.write(self.style.SUCCESS(
            f'run_outreach complete — sent={grand_total}'
        ))
