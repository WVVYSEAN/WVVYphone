from django.core.management.base import BaseCommand
from crm.models import CompanyActivity
from crm.services.form_d import import_activity
from crm.services.sec_edgar import EdgarError
from crm.services.locks import exclusive


class Command(BaseCommand):
    help = 'Import structured Form D issuer data from existing SEC notices, without assigning company identities.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int, required=True)
        parser.add_argument('--limit', type=int, default=100)
        parser.add_argument('--include-unreviewed', action='store_true')

    def handle(self, **options):
        with exclusive('crm.form_d.import') as acquired:
            if not acquired:
                self.stdout.write('Another Form D import is running.')
                return
            q = CompanyActivity.objects.filter(company__workspace_id=options['workspace'], source='sec_edgar', document_form__in=['D', 'D/A'], form_d__isnull=True).select_related('company').order_by('-filing_date')
            imported = failed = skipped = 0
            for activity in q[:max(0, min(options['limit'], 1000))]:
                review = activity.company.gleif_data.get('sec_identity_review', {})
                if not options['include_unreviewed'] and not (review.get('confirmed') and review.get('cik') == activity.company.sec_cik):
                    skipped += 1
                    continue
                try:
                    filing = import_activity(activity)
                    imported += 1
                    self.stdout.write(f'filing={activity.external_id} imported issuer_cik={filing.issuer_cik} identity_confirmed={filing.identity_confirmed}')
                except EdgarError as error:
                    failed += 1
                    self.stderr.write(f'filing={activity.external_id}: {error}')
                    if 'HTTP 403' in str(error) or 'HTTP 429' in str(error):
                        break
            self.stdout.write(f'imported={imported} failed={failed} identity_review_skipped={skipped}')
