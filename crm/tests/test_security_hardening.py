from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from crm import authflow
from crm.models import Campaign, EmailVariant, ManualImport, Workspace, WorkspaceMembership
from crm.uploads import clean_image


@override_settings(MASTER_EMAIL='')
class SecurityBoundaryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='member', email='')
        self.owner = get_user_model().objects.create_user(username='owner', email='owner@example.com')
        self.workspace = Workspace.objects.create(name='Private', owner=self.owner)
        self.membership = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role='member')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()

    def test_member_cannot_read_or_change_credentials(self):
        self.assertEqual(self.client.get('/settings/').status_code, 403)
        self.assertEqual(self.client.post('/api/settings/', {'resend_api_key': 'replacement'}, content_type='application/json').status_code, 403)
        self.assertEqual(self.client.get('/master/').status_code, 404)

    def test_unrecognized_host_is_rejected(self):
        self.assertEqual(self.client.get('/auth/login/', HTTP_HOST='untrusted.example').status_code, 400)

    def test_admin_retains_settings_access(self):
        self.membership.role = 'admin'
        self.membership.save()
        self.assertEqual(self.client.get('/settings/').status_code, 200)

    def test_missing_membership_does_not_grant_blank_email_operator_access(self):
        self.membership.delete()
        self.assertEqual(self.client.get('/api/campaigns/').status_code, 403)

    @override_settings(APIFY_WEBHOOK_SECRET='')
    def test_unconfigured_webhook_fails_closed(self):
        self.assertEqual(self.client.post('/apify/webhook/', '{}', content_type='application/json').status_code, 401)

    @override_settings(APIFY_WEBHOOK_SECRET='configured')
    def test_webhook_requires_matching_credential(self):
        self.assertEqual(self.client.post('/apify/webhook/?secret=wrong', '{}', content_type='application/json').status_code, 401)
        self.assertEqual(self.client.post('/apify/webhook/?secret=configured', '{}', content_type='application/json').status_code, 200)

    def test_preview_is_sandboxed_even_when_opened_directly(self):
        campaign = Campaign.objects.create(workspace=self.workspace, name='Preview')
        variant = EmailVariant.objects.create(workspace=self.workspace, campaign=campaign, label='A', body='Hello')
        response = self.client.get(f'/variants/{variant.pk}/rendered/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('sandbox;', response['Content-Security-Policy'])
        self.assertNotIn('allow-scripts', response['Content-Security-Policy'])

    def test_private_import_download_requires_membership(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            path = Path(directory) / 'manual_imports' / 'leads.csv'
            path.parent.mkdir()
            path.write_text('email\nprivate@example.com')
            ManualImport.objects.create(workspace=self.workspace, user=self.user, upload='manual_imports/leads.csv')
            response = self.client.get('/media/manual_imports/leads.csv')
            self.assertEqual(response.status_code, 200)
            self.assertIn('attachment', response['Content-Disposition'])
            self.assertEqual(response['Cache-Control'], 'private, no-store')
            response.close()
            self.membership.delete()
            self.assertEqual(self.client.get('/media/manual_imports/leads.csv').status_code, 404)
            self.client.logout()
            self.assertEqual(self.client.get('/media/manual_imports/leads.csv').status_code, 404)

    def test_media_rejects_sibling_directory_traversal(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / 'media'
            root.mkdir()
            sibling = Path(directory) / 'media-private'
            sibling.mkdir()
            (sibling / 'secret.txt').write_text('private')
            with override_settings(MEDIA_ROOT=root):
                self.assertEqual(self.client.get('/media/../media-private/secret.txt').status_code, 404)

    def test_public_active_content_is_download_only(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            path = Path(directory) / 'email_images' / 'old.html'
            path.parent.mkdir()
            path.write_text('<html>old upload</html>')
            self.client.logout()
            response = self.client.get('/media/email_images/old.html')
            self.assertEqual(response.status_code, 200)
            self.assertIn('attachment', response['Content-Disposition'])
            self.assertEqual(response['Content-Type'], 'application/octet-stream')
            response.close()

    def test_image_upload_rejects_disguised_html(self):
        response = self.client.post('/api/email-images/upload/', {'image': SimpleUploadedFile('image.png', b'<html>not an image</html>', content_type='image/png')})
        self.assertEqual(response.status_code, 400)

    def test_image_is_reencoded_with_generated_name(self):
        data = BytesIO()
        Image.new('RGB', (2, 2)).save(data, format='PNG')
        result = clean_image(SimpleUploadedFile('unsafe.html', data.getvalue() + b'extra markup'))
        self.assertTrue(result.name.endswith('.png'))
        self.assertNotIn(b'extra markup', result.read())

    def test_disabled_user_cannot_complete_login(self):
        self.user.is_active = False
        self.user.save()
        from django.test import RequestFactory
        request = RequestFactory().get('/')
        request.session = {}
        with patch('crm.authflow.is_allowed', return_value=True), patch('crm.authflow.get_user_model') as model, patch('crm.authflow.login') as login:
            model.return_value.objects.get_or_create.return_value = (self.user, False)
            authflow.complete_login(request, 'member@example.com')
            login.assert_not_called()
