"""Operational usage totals without exposing conversation content."""
import json
from datetime import timedelta
from decimal import Decimal
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Sum, Avg
from django.utils import timezone
from crm.models import AssistantRun


class Command(BaseCommand):
    help = 'Report assistant tokens and active execution latency; optional model-specific rates estimate cost.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=7)
        parser.add_argument('--workspace', type=int)
        parser.add_argument('--model')
        parser.add_argument('--input-per-million', type=Decimal)
        parser.add_argument('--output-per-million', type=Decimal)

    def handle(self, *args, **options):
        if options['days'] < 1:
            raise CommandError('days must be positive')
        rates = [options['input_per_million'], options['output_per_million']]
        if any(r is not None for r in rates) and (not options['model'] or any(r is None or r < 0 for r in rates)):
            raise CommandError('Cost estimates require --model and both nonnegative rates.')
        qs = AssistantRun.objects.filter(created_at__gte=timezone.now()-timedelta(days=options['days']))
        if options['workspace']:
            qs = qs.filter(thread__workspace_id=options['workspace'])
        if options['model']:
            qs = qs.filter(model=options['model'])
        rows = list(qs.values('model', 'origin', 'status').annotate(
            runs=Count('pk'), input_tokens=Sum('input_tokens'), output_tokens=Sum('output_tokens'),
            active_duration_ms_avg=Avg('duration_ms')).order_by('model', 'origin', 'status'))
        if all(r is not None for r in rates):
            for row in rows:
                row['estimated_usd'] = str((row['input_tokens']*rates[0]+row['output_tokens']*rates[1])/Decimal(1000000))
        self.stdout.write(json.dumps({'days': options['days'], 'groups': rows,
            'note': 'Active execution time excludes approval/queue waits. Cost estimates exclude embedding, cached-input discounts, and external providers.'}))
