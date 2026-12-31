"""Initialize a private dev deployment from a sanitized local snapshot."""
import os
import gzip
import json
import shutil
import tempfile
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from crm.models import Campaign, Contact, HeatSettings


class Command(BaseCommand):
    help = 'Load a sanitized snapshot once, and configure the hosted dev account.'

    def add_arguments(self, parser):
        parser.add_argument('--fixture', required=True)
        parser.add_argument('--media')

    def handle(self, **options):
        if settings.APP_ENV != 'development' or os.environ.get('RAILWAY_ENVIRONMENT_NAME') != 'dev':
            raise CommandError('This command only runs in the Railway dev environment.')
        if settings.OUTBOUND_EMAIL_ENABLED:
            raise CommandError('Disable outbound email before initializing dev.')
        password = os.environ.get('DEV_LOGIN_PASSWORD', '')
        if len(password) < 24:
            raise CommandError('A development password of at least 24 characters is required.')
        if not Contact.objects.exists():
            # Some legacy PostgreSQL FKs are immediate rather than deferrable.
            # Load parents before children, unlike dumpdata's app-model order.
            with gzip.open(options['fixture'], 'rt', encoding='utf-8') as source:
                records = json.load(source)
            winners = {}
            for row in records:
                if row['model'] == 'crm.campaign' and row['fields'].get('drift_winner_variant'):
                    winners[row['pk']] = row['fields']['drift_winner_variant']
                    row['fields']['drift_winner_variant'] = None
            labels = {row['model'] for row in records}
            dependencies = {}
            for label in labels:
                model = apps.get_model(label)
                dependencies[label] = {
                    field.related_model._meta.label_lower
                    for field in [*model._meta.concrete_fields, *model._meta.many_to_many]
                    if field.is_relation and field.related_model
                    and field.related_model._meta.label_lower in labels
                    and not (label == 'crm.campaign' and field.name == 'drift_winner_variant')
                }
            ordered = []
            while len(ordered) < len(labels):
                ready = sorted(label for label in labels - set(ordered)
                               if dependencies[label] <= set(ordered))
                if not ready:
                    raise CommandError('Snapshot has an unsupported dependency cycle.')
                ordered.extend(ready)
            rank = {label: i for i, label in enumerate(ordered)}
            records.sort(key=lambda row: rank[row['model']])
            with tempfile.TemporaryDirectory() as folder:
                fixture = Path(folder) / 'ordered.json.gz'
                with gzip.open(fixture, 'wt', encoding='utf-8') as target:
                    json.dump(records, target)
                with transaction.atomic():
                    call_command('loaddata', str(fixture), verbosity=0)
                    for campaign_id, variant_id in winners.items():
                        Campaign.objects.filter(pk=campaign_id).update(drift_winner_variant_id=variant_id)
            self.stdout.write('Loaded the WVVY workspace snapshot.')
        # Fail closed if a future snapshot accidentally contains sending keys.
        HeatSettings.objects.update(resend_api_key='', prospeo_api_key='',
            resend_webhook_secret='', outreach_enabled=False, ai_review_mode=True)
        User = get_user_model()
        user = User.objects.get(email='seanconormcdonnell@gmail.com')
        if not user.check_password(password):
            user.set_password(password)
            user.save(update_fields=['password'])
        if options['media'] and Path(options['media']).is_dir():
            shutil.copytree(options['media'], settings.MEDIA_ROOT, dirs_exist_ok=True)
        self.stdout.write(self.style.SUCCESS('Development account ready. Email sending is disabled.'))
