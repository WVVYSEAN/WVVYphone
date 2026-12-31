import os
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from crm.models import Contact


class Command(BaseCommand):
    help = 'Preview or remove contacts with no phone digits from this database.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--expected-project', required=True)

    def handle(self, **options):
        if os.environ.get('RAILWAY_PROJECT_ID') != options['expected_project']:
            raise CommandError('Railway project does not match the requested cleanup target.')
        missing = Contact.objects.exclude(phone__regex=r'[0-9]')
        self.stdout.write(f'Contacts without phone numbers: {missing.count()}')
        if not options['apply']:
            self.stdout.write('Preview only; pass --apply to delete.')
            return
        deleted = 0
        with transaction.atomic():
            while True:
                ids = list(missing.select_for_update().order_by('pk').values_list('pk', flat=True)[:500])
                if not ids:
                    break
                _, counts = Contact.objects.filter(pk__in=ids).delete()
                deleted += counts.get('crm.Contact', 0)
        self.stdout.write(f'Deleted contacts: {deleted}; remaining contacts: {Contact.objects.count()}')
