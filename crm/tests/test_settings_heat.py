"""
Saving settings must not recalculate heat inside the request.
Run with: python manage.py test crm.tests.test_settings_heat
"""
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import Contact, HeatSettings, Workspace, WorkspaceMembership
from crm.tasks import recalculate_heat

User = get_user_model()


class SettingsHeatTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='heat', email='heat@test.com', password='x')
        self.ws = Workspace.objects.create(name='heat', owner=self.user)
        WorkspaceMembership.objects.create(workspace=self.ws, user=self.user, role='owner')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    @mock.patch('crm.tasks.recalculate_heat')
    def test_save_returns_immediately_and_recalculates_after_commit(self, recalc):
        with mock.patch('threading.Thread') as thread, \
             self.captureOnCommitCallbacks(execute=True) as callbacks:
            resp = self.client.post('/api/settings/', data=json.dumps({'prospeo_api_key': 'k'}),
                                    content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(HeatSettings.get_for_workspace(self.ws).prospeo_api_key, 'k')
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(thread.call_args.kwargs['args'], (self.ws.pk,))
        thread.return_value.start.assert_called_once()

    def test_recalculate_heat_updates_only_changed_rows(self):
        stale = Contact.objects.create(workspace=self.ws, name='Stale', heat='active')
        pinned = Contact.objects.create(workspace=self.ws, name='Pinned', heat='active', heat_override=True)
        with mock.patch('crm.models.auto_heat', return_value='cold'):
            recalculate_heat(self.ws.pk)
        stale.refresh_from_db()
        pinned.refresh_from_db()
        self.assertEqual(stale.heat, 'cold')
        self.assertEqual(pinned.heat, 'active')  # overrides are left alone
