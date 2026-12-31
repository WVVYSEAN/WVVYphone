from django.core.management.base import BaseCommand
from django.db.models import F
from crm.models import Company
from crm.services.company_locations import save_business_location
from crm.services.sec_edgar import fetch_submissions, EdgarError


class Command(BaseCommand):
    help = 'Fill empty company locations from reviewed SEC entities; preserve existing data.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int, required=True)

    def handle(self, **options):
        companies = Company.objects.filter(workspace_id=options['workspace'], hq_location='',
            sec_verified_at__isnull=False, sec_verified_cik=F('sec_cik')).exclude(sec_cik='').order_by('pk')
        added = skipped = failed = 0
        for company in companies:
            try:
                data = fetch_submissions(company.sec_cik)
                if save_business_location(company, data):
                    added += 1
                else:
                    skipped += 1
            except EdgarError as error:
                failed += 1
                self.stderr.write(f'company={company.pk}: {error}')
                if any(word in str(error) for word in ('limited', 'HTTP 403', 'HTTP 429')):
                    break
        self.stdout.write(f'locations_added={added} skipped={skipped} failed={failed}')
