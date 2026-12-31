import json
from django.core.management.base import BaseCommand
from crm.services.identity_audit import inventory


class Command(BaseCommand):
    help = 'Inventory company identity evidence; do not change legal identities, locations or SEC matches.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int, required=True)
        parser.add_argument('--save', action='store_true')

    def handle(self, **options):
        self.stdout.write(json.dumps(inventory(options['workspace'], save=options['save'])))
