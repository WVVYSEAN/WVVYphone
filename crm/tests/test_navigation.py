from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import HeatSettings, Workspace, WorkspaceMembership


User = get_user_model()


class NavigationDrawerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='nav-user',
            email='nav@example.com',
            password='pw',
            first_name='Nav',
        )
        self.workspace = Workspace.objects.create(name='Nav Workspace', owner=self.user)
        WorkspaceMembership.objects.create(
            workspace=self.workspace,
            user=self.user,
            role='owner',
        )
        HeatSettings.get_for_workspace(self.workspace)
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()

    def test_primary_navigation_and_account_destinations(self):
        html=self.client.get('/').content.decode()
        self.assertIn('aria-label="Main"',html)
        self.assertIn('aria-label="Open account and admin menu"',html)
        for href in ('/','/leads/search/','/campaigns/','/drafts/','/settings/','/lists/'):
            self.assertIn(f'href="{href}"',html)
        self.assertIn('Nav Workspace',html)
        self.assertIn('action="/auth/logout/"',html)

    def test_member_navigation_does_not_advertise_admin_controls(self):
        WorkspaceMembership.objects.filter(workspace=self.workspace,user=self.user).update(role='member')
        html=self.client.get('/').content.decode()
        header=html.split('<header',1)[1].split('</header>',1)[0]
        self.assertNotIn('href="/settings/"',header)
        self.assertIn('href="/contacts/"',header)
