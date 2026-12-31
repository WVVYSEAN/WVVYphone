from django.core.management.base import BaseCommand

from crm.services.newsletters import process_queue


class Command(BaseCommand):
    help = 'Process pending, explicitly queued newsletter deliveries. Safe to run repeatedly.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int)
        parser.add_argument('--broadcast', type=int)
        parser.add_argument('--limit', type=int, default=500)

    def handle(self, **options):
        if options['limit'] < 1:
            from django.core.management.base import CommandError
            raise CommandError('--limit must be positive.')
        count = process_queue(workspace_id=options['workspace'], broadcast_id=options['broadcast'], limit=options['limit'])
        self.stdout.write(f'Processed {count} newsletter deliveries.')
