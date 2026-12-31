"""Run due scheduled imports. Invoke periodically from a persistent scheduler."""
from django.core.management.base import BaseCommand
from django.utils import timezone

from crm.models import ProspeoSchedule
from crm.services.prospeo_schedules import run_due_schedule


class Command(BaseCommand):
    help = 'Claim and run due Prospeo imports, respecting workspace and account limits.'

    def handle(self, *args, **options):
        due = list(ProspeoSchedule.objects.filter(
            enabled=True, next_run_at__lte=timezone.now()).order_by('next_run_at', 'pk').values_list('pk', flat=True))
        count = 0
        for pk in due:
            count += bool(run_due_schedule(pk))
        self.stdout.write(f'Prospeo: {count} scheduled import(s) run.')
