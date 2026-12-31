"""Compatibility coverage for the retired workspace overview route."""
from django.contrib.auth.models import User
from django.test import TestCase
from crm.models import HeatSettings, Workspace, WorkspaceMembership


def _workspace(name='feed'):
    owner = User.objects.create_user(f'{name}-owner', f'{name}@example.com', 'pw')
    ws = Workspace.objects.create(name=name, owner=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role='owner')
    HeatSettings.get_for_workspace(ws)
    return ws, owner


class OverviewCompatibilityTests(TestCase):
    def setUp(self):
        self.ws,self.owner=_workspace()
        self.client.force_login(self.owner)
        session=self.client.session;session['active_workspace_id']=self.ws.pk;session.save()

    def test_retired_overview_redirects_to_warming(self):
        self.assertRedirects(self.client.get('/overview/workspace/'),'/warming/')

    def test_overview_requires_authentication(self):
        self.client.logout()
        response=self.client.get('/overview/workspace/')
        self.assertEqual(response.status_code,302)
        self.assertIn('/auth/login/',response.url)
