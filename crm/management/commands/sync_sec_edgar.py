from django.core.management.base import BaseCommand, CommandError
from django.db.models import F
from crm.models import Company
from crm.services.locks import exclusive
from crm.services.sec_edgar import EdgarError, sync_company
from crm.services.acquisitions import analyze_company, discover_acquisitions


class Command(BaseCommand):
    help = 'Sync the last year of relevant SEC filing notices for reviewed, enabled company matches.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int)
        parser.add_argument('--company', type=int)
        parser.add_argument('--skip-analysis', action='store_true')
        parser.add_argument('--analysis-limit', type=int, default=25)
        parser.add_argument('--discovery-limit', type=int, default=10)

    def handle(self, **options):
        with exclusive('crm.sec_edgar.sync') as acquired:
            if not acquired:
                self.stdout.write('Another SEC sync is already running.')
                return
            companies = Company.objects.filter(sec_sync_enabled=True, sec_verified_at__isnull=False,
                sec_verified_cik=F('sec_cik')).exclude(sec_cik='').order_by('pk')
            if options['workspace']:
                companies = companies.filter(workspace_id=options['workspace'])
            if options['company']:
                companies = companies.filter(pk=options['company'])
            failed = 0
            for company in companies:
                try:
                    count = sync_company(company)
                    self.stdout.write(f'company={company.pk} new_filings={count}')
                    if not options['skip_analysis']:
                        checked, signals = analyze_company(company, limit=max(1, min(options['analysis_limit'], 100)))
                        self.stdout.write(f'company={company.pk} documents_checked={checked} deal_evidence={signals}')
                        checked, signals = discover_acquisitions(company, limit=max(1, min(options['discovery_limit'], 100)))
                        self.stdout.write(f'company={company.pk} search_documents_checked={checked} deal_evidence={signals}')
                except EdgarError as error:
                    failed += 1
                    self.stderr.write(f'company={company.pk}: {error}')
            if failed:
                raise CommandError(f'{failed} SEC company sync(s) failed; previous activity was preserved.')
