import gzip
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import serializers
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from crm.models import Campaign, Contact, EmailVariant, Workspace


class BootstrapDevTests(TestCase):
    @override_settings(APP_ENV='production', OUTBOUND_EMAIL_ENABLED=False)
    def test_refuses_production(self):
        with self.assertRaisesMessage(CommandError, 'only runs in the Railway dev'):
            call_command('bootstrap_dev', fixture='not-read.json.gz')

    @override_settings(APP_ENV='development', OUTBOUND_EMAIL_ENABLED=False)
    @patch.dict(os.environ, {'RAILWAY_ENVIRONMENT_NAME': 'dev', 'DEV_LOGIN_PASSWORD': 'long-development-password-for-tests'})
    def test_out_of_order_snapshot_restores_contacts_and_circular_winner(self):
        user, _ = get_user_model().objects.get_or_create(
            email='seanconormcdonnell@gmail.com', defaults={'username': 'bootstrap-sean'})
        workspace = Workspace.objects.create(name='Snapshot test', owner=user)
        campaign = Campaign.objects.create(workspace=workspace, name='Snapshot campaign')
        variant = EmailVariant.objects.create(workspace=workspace, campaign=campaign, label='Winner')
        campaign.drift_winner_variant = variant
        campaign.save()
        contact = Contact.objects.create(workspace=workspace, name='Snapshot contact',
            assigned_campaign=campaign, campaign=campaign, variant=variant)
        campaign_pk, variant_pk, contact_pk = campaign.pk, variant.pk, contact.pk
        # Deliberately put children before parents, like the original dump.
        payload = serializers.serialize('json', [contact, variant, campaign, workspace])
        workspace.delete()
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / 'snapshot.json.gz'
            with gzip.open(fixture, 'wt', encoding='utf-8') as file:
                file.write(payload)
            call_command('bootstrap_dev', fixture=str(fixture), verbosity=0)
            self.assertEqual(Contact.objects.get(pk=contact_pk).assigned_campaign_id, campaign_pk)
            self.assertEqual(Campaign.objects.get(pk=campaign_pk).drift_winner_variant_id, variant_pk)
            # An existing snapshot must not be re-imported on the next deploy.
            call_command('bootstrap_dev', fixture='does-not-exist.json.gz', verbosity=0)
        user.refresh_from_db()
        self.assertTrue(user.check_password(os.environ['DEV_LOGIN_PASSWORD']))
