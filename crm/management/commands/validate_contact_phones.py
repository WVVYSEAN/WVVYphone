import os
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from crm.models import Contact
from crm.services.twilio_lookup import credentials, lookup, LookupConfigurationError


class Command(BaseCommand):
    help = 'Resumable Twilio Basic Lookup. Keeps original numbers and never deletes contacts.'

    def add_arguments(self, parser):
        parser.add_argument('--expected-project', required=True)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--workspace', type=int)
        parser.add_argument('--country', default='', help='Explicit ISO country for national numbers only.')
        parser.add_argument('--limit', type=int, default=0)
        parser.add_argument('--refresh', action='store_true')

    def handle(self, **options):
        if os.environ.get('RAILWAY_PROJECT_ID') != options['expected_project']:
            raise CommandError('Railway project does not match the requested target.')
        country = options['country'].upper()
        if country and (len(country) != 2 or not country.isascii() or not country.isalpha()):
            raise CommandError('Country must be a two-letter ISO code.')
        if options['limit'] < 0:
            raise CommandError('Limit must be nonnegative.')
        contacts = Contact.objects.exclude(phone='').order_by('pk')
        if options['workspace'] is not None:
            contacts = contacts.filter(workspace_id=options['workspace'])
        self.stdout.write(f'Contacts in scope: {contacts.count()}')
        if not options['apply']:
            self.stdout.write('Preview only. Pass --apply for free Basic Lookup; no paid packages requested.')
            return
        try:
            credentials()
        except LookupConfigurationError as exc:
            raise CommandError(str(exc)) from exc
        counts = Counter()
        cache = {}
        processed = 0
        consecutive_errors = 0
        for contact in contacts.iterator(chunk_size=200):
            previous = contact.phone_lookup or {}
            hint = '' if contact.phone.strip().startswith('+') else country
            key = (contact.phone, hint)
            if (not options['refresh'] and previous.get('input') == contact.phone
                    and previous.get('country_hint', '') == hint
                    and previous.get('status') in ('valid', 'invalid', 'needs_country')):
                cache[key] = previous
                counts['already_checked'] += 1
                continue
            if options['limit'] and processed >= options['limit']:
                break
            try:
                result = cache.get(key) or lookup(contact.phone, hint)
            except LookupConfigurationError as exc:
                raise CommandError(str(exc)) from exc
            if result['status'] != 'error':
                cache[key] = result
            # Do not attach a result to a phone number edited while Lookup was running.
            saved = Contact.objects.filter(pk=contact.pk, phone=contact.phone).update(phone_lookup=result)
            counts[result['status'] if saved else 'changed_during_lookup'] += 1
            processed += 1
            consecutive_errors = consecutive_errors + 1 if result['status'] == 'error' else 0
            if processed % 100 == 0:
                self.stdout.write(f'Processed {processed}: {dict(counts)}')
                self.stdout.flush()
            if consecutive_errors >= 5:
                raise CommandError(f'Stopped after five consecutive provider errors; rerun to resume. {dict(counts)}')
        self.stdout.write(f'Finished: {dict(counts)}')
