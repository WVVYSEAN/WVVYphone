from collections import Counter
from django.core.management.base import BaseCommand
from django.db.models.functions import Lower, Trim
from crm.models import Company, Contact
from crm.services.company_identity import resolve


class Command(BaseCommand):
    help = 'Preload source-backed GLEIF identities. Uncertain identities remain unresolved.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int, required=True)
        parser.add_argument('--name', default='')
        parser.add_argument('--limit', type=int, default=100)
        parser.add_argument('--retry', action='store_true')

    def handle(self, **options):
        contacts = Contact.objects.filter(workspace_id=options['workspace']).exclude(company='').annotate(key=Lower(Trim('company')))
        names = {key: name.strip() for key, name in contacts.values_list('key', 'company') if key}
        profiles = Company.objects.filter(workspace_id=options['workspace'])
        for c in profiles:
            names[c.company_name.strip().lower()] = c.company_name
        counts = Counter()
        for key, name in sorted(names.items()):
            if options['name'] and key != options['name'].strip().lower():
                continue
            company = profiles.annotate(key=Lower(Trim('company_name'))).filter(key=key).order_by('pk').first()
            if company and (company.lei or company.gleif_data.get('entities') or (company.gleif_data.get('checked_at') and not options['retry'])):
                continue
            if sum(counts.values()) >= options['limit']:
                break
            if company is None:
                company = Company(workspace_id=options['workspace'], company_name=name)
            if not company.website:
                domains = list(contacts.filter(key=key).exclude(company_domain='').values_list('company_domain', flat=True).distinct())
                if len(domains) == 1:
                    company.website = domains[0] if '://' in domains[0] else 'https://' + domains[0]
            company.save()
            status = resolve(company)
            counts[status] += 1
            self.stdout.write(f'company={company.pk} status={status}')
            self.stdout.flush()
        self.stdout.write(str(dict(counts)))
