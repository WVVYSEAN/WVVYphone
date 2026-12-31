import time
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from crm.models import Company
from crm.services.company_enrichment import enrich, record_attempt, TEXT_FIELDS, FINANCIAL_FIELDS


class Command(BaseCommand):
    help='Finite, checkpointed official-source enrichment of missing company fields.'

    def add_arguments(self,parser):
        parser.add_argument('--workspace',type=int,required=True)
        parser.add_argument('--limit',type=int,default=1745)
        parser.add_argument('--pass-name',default='initial',help='Named finite pass; restart skips attempts already recorded for this name.')

    def handle(self,**options):
        lock=88018000+options['workspace']
        if connection.vendor=='postgresql':
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s)',[lock])
                if not cursor.fetchone()[0]:
                    self.stdout.write('An enrichment pass is already running.');return
        count=0
        failures=0
        try:
            companies=list(Company.objects.filter(workspace_id=options['workspace']).exclude(website='').order_by('pk'))
            # Finish previously unprocessed companies first, then revisit remaining gaps.
            companies.sort(key=lambda company: bool((company.gleif_data or {}).get('advanced_enrichment')))
            for company in companies:
                state=(company.gleif_data or {}).get('advanced_enrichment') or {}
                pass_name=options['pass_name']
                if (pass_name=='initial' and state.get('status') in ('complete','error')) or any(
                    attempt.get('pass_name')==pass_name for attempt in state.get('attempts',[])
                ):
                    continue
                if all(getattr(company,field) not in ('',None) for field in TEXT_FIELDS | FINANCIAL_FIELDS):
                    continue
                if count>=options['limit']:break
                try:
                    changed=enrich(company,pass_name=pass_name)
                    failures=0
                    self.stdout.write(f'company={company.pk} enriched={len(changed)} fields={changed}')
                except Exception as error:
                    failures+=1
                    # Never persist SDK exceptions that may contain request details.
                    with transaction.atomic():
                        current=Company.objects.select_for_update().get(pk=company.pk)
                        data=dict(current.gleif_data or {})
                        data['advanced_enrichment']=record_attempt(data.get('advanced_enrichment'),
                            pass_name=pass_name,status='error',error_type=type(error).__name__)
                        current.gleif_data=data;current.save(update_fields=['gleif_data'])
                    self.stdout.write(f'company={company.pk} status=error type={type(error).__name__}')
                    if failures>=3 or type(error).__name__ in ('AuthenticationError','PermissionDeniedError','RateLimitError'):
                        break
                count+=1;self.stdout.flush();time.sleep(2)
        finally:
            if connection.vendor=='postgresql':
                with connection.cursor() as cursor:cursor.execute('SELECT pg_advisory_unlock(%s)',[lock])
        self.stdout.write(f'Companies researched this pass: {count}')
