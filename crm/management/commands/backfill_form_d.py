from datetime import date
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models.functions import Lower, Trim
from django.utils import timezone
from crm.models import Company, Contact, Workspace, CompanyFormDCoverage, SECFormDDocument
from crm.services.form_d_history import plans, advance, import_document
from crm.services.sec_edgar import EdgarError
from crm.services.locks import exclusive


class Command(BaseCommand):
    help = 'Discover historical Form D filings for every workspace company, then parse issuer data; never confirm search associations.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int, required=True)
        parser.add_argument('--retry-errors', action='store_true')

    def handle(self, **options):
        workspace_id = options['workspace']
        with exclusive(f'crm.form_d.backfill.{workspace_id}') as acquired:
            if not acquired:
                self.stdout.write('A workspace Form D backfill is already running.')
                return
            # Inventory all employers, including companies without a SEC CIK.
            with transaction.atomic():
                Workspace.objects.select_for_update().get(pk=workspace_id)
                existing = {c.company_name.strip().lower(): c for c in Company.objects.filter(workspace_id=workspace_id).order_by('-pk')}
                for key, name in Contact.objects.filter(workspace_id=workspace_id).annotate(key=Lower(Trim('company'))).values_list('key', 'company').distinct():
                    if key and key not in existing:
                        employers = Contact.objects.filter(workspace_id=workspace_id).annotate(key=Lower(Trim('company'))).filter(key=key)
                        domains = list(employers.exclude(company_domain='').values_list('company_domain', flat=True).distinct())
                        industries = list(employers.exclude(industry='').values_list('industry', flat=True).distinct())
                        website = domains[0].strip() if len(domains) == 1 else ''
                        if website and '://' not in website:
                            website = 'https://' + website
                        if website and not website.startswith(('http://', 'https://')):
                            website = ''
                        existing[key] = Company.objects.create(workspace_id=workspace_id, company_name=name.strip(),
                            website=website[:200], industry=industries[0][:200] if len(industries) == 1 else '')
            end = timezone.localdate()
            for company in existing.values():
                CompanyFormDCoverage.objects.get_or_create(company=company, defaults={
                    'query': company.company_name[:200], 'start_date': date(2001,1,1), 'end_date': end,
                    'checkpoints': plans(company, end)})
            coverage = CompanyFormDCoverage.objects.filter(company__workspace_id=workspace_id)
            documents = SECFormDDocument.objects.filter(company_candidates__company__workspace_id=workspace_id).distinct()
            if options['retry_errors']:
                coverage.filter(status='error').update(status='running', error='')
                documents.filter(status='error').update(status='pending', error='')
            self.stdout.write(f'companies_queued={coverage.count()} start=2001-01-01 end={end}')

            def parse_one():
                document = documents.filter(status='pending').order_by('-filing_date', 'pk').first()
                if not document:
                    return False
                try:
                    import_document(document)
                    self.stdout.write(f'document={document.accession} status={document.status}')
                except EdgarError as error:
                    document.status='error';document.error=str(error)[:500];document.checked_at=timezone.now();document.save()
                    self.stderr.write(f'document={document.accession}: {error}')
                    if 'HTTP 403' in str(error) or 'HTTP 429' in str(error):
                        raise
                self.stdout.flush()
                return True

            try:
                # Round-robin pagination prevents one large manager's history
                # from blocking discovery for every other company.
                while coverage.filter(status__in=['pending','running']).exists():
                    for row in coverage.filter(status__in=['pending','running']).select_related('company').order_by('pk').iterator():
                        try:
                            advance(row)
                            self.stdout.write(f'company={row.company_id} discovery={row.status} candidates={row.discovered}')
                        except EdgarError as error:
                            row.status='error';row.error=str(error)[:500];row.checked_at=timezone.now();row.save()
                            self.stderr.write(f'company={row.company_id}: {error}')
                            if 'HTTP 403' in str(error) or 'HTTP 429' in str(error):
                                raise
                        parse_one()
                        self.stdout.flush()
                while parse_one():
                    pass
            except EdgarError:
                self.stderr.write('SEC access limited. Backfill stopped with checkpoints preserved; retry after access recovers.')
                return
            self.stdout.write(f'discovery_complete={coverage.filter(status="complete").count()} discovery_errors={coverage.filter(status="error").count()} documents_imported={documents.filter(status="imported").count()} documents_unsupported={documents.filter(status="unsupported").count()} document_errors={documents.filter(status="error").count()}')
