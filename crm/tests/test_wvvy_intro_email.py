"""
Tests for setup_wvvy_intro_email — the one-shot glow-up campaign loader.
Run with: python manage.py test crm.tests.test_wvvy_intro_email
"""
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from crm.models import Campaign, EmailVariant, Workspace, WorkspaceMembership

User = get_user_model()
_MEDIA = tempfile.mkdtemp(prefix='wvvy-intro-')


@override_settings(MEDIA_ROOT=_MEDIA, BASE_URL='https://wvvy.pro')
class SetupWvvyIntroEmailTests(TestCase):

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        # Migration 0011 seeds a WVVYReach workspace; reuse it so auto-detect
        # and the production default stay aligned.
        self.ws = Workspace.objects.filter(name__iexact='WVVYReach').first()
        if self.ws is None:
            user = User.objects.create_user(
                username='wvvy_u', email='sean@wvvy.pro', password='x',
            )
            self.ws = Workspace.objects.create(name='WVVYReach', owner=user)
        user = self.ws.owner
        WorkspaceMembership.objects.get_or_create(
            workspace=self.ws, user=user, defaults={'role': 'owner'},
        )

    def test_creates_a_designed_active_campaign(self):
        call_command('setup_wvvy_intro_email')

        campaign = Campaign.objects.get(workspace=self.ws, name='9/21/26 intro email')
        variant = campaign.variants.get()
        self.assertEqual(variant.label, 'Intro — glow up')
        self.assertTrue(variant.is_designed)
        self.assertEqual(variant.status, 'active')
        self.assertIn('Your brand called', variant.subject_line)
        self.assertIn('https://wvvy.pro/media/email_images/', variant.body_html)
        self.assertIn('{{unsubscribe_url}}', variant.body_html)
        self.assertIn('width="600"', variant.body_html)
        self.assertIn('glow up', variant.body.lower())
        self.assertEqual(self.ws.email_images.count(), 1)

    def test_re_running_updates_in_place(self):
        call_command('setup_wvvy_intro_email')
        call_command('setup_wvvy_intro_email')
        self.assertEqual(
            Campaign.objects.filter(workspace=self.ws, name='9/21/26 intro email').count(),
            1,
        )
        self.assertEqual(
            EmailVariant.objects.filter(workspace=self.ws, campaign__name='9/21/26 intro email').count(),
            1,
        )
        # Each run hosts a fresh page image so the HTML URL stays current.
        self.assertEqual(self.ws.email_images.count(), 2)

    def test_workspace_flag_selects_explicitly(self):
        other_user = User.objects.create_user(username='other', email='o@x.com', password='x')
        other = Workspace.objects.create(name='Other', owner=other_user)
        call_command('setup_wvvy_intro_email', workspace=other.pk)
        self.assertTrue(
            Campaign.objects.filter(workspace=other, name='9/21/26 intro email').exists()
        )
        self.assertFalse(
            Campaign.objects.filter(workspace=self.ws, name='9/21/26 intro email').exists()
        )
