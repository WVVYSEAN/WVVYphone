"""
Tests for the bulk contact-delete endpoint (POST /api/contacts/bulk-delete/).
Run with: python manage.py test crm.tests.test_bulk_delete
"""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from crm.models import Contact, EmailThread, Workspace, WorkspaceMembership

User = get_user_model()


def _make_workspace(name):
    user = User.objects.create_user(username=f'u_{name}', email=f'{name}@test.com', password='x')
    ws   = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role='owner')
    return ws, user


class BulkDeleteContactsTests(TestCase):

    def setUp(self):
        self.ws, self.user = _make_workspace('bd')
        self.url = reverse('bulk_delete_contacts')
        # Authenticate and select the workspace (mirrors _api_workspace_required).
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _post(self, ids):
        return self.client.post(self.url, data=json.dumps({'ids': ids}),
                                content_type='application/json')

    def test_deletes_selected_contacts(self):
        a = Contact.objects.create(workspace=self.ws, name='A', email='a@x.com')
        b = Contact.objects.create(workspace=self.ws, name='B', email='b@x.com')
        keep = Contact.objects.create(workspace=self.ws, name='Keep', email='k@x.com')

        resp = self._post([a.pk, b.pk])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'ok': True, 'deleted': 2})

        self.assertFalse(Contact.objects.filter(pk__in=[a.pk, b.pk]).exists())
        self.assertTrue(Contact.objects.filter(pk=keep.pk).exists())

    def test_cascades_related_rows(self):
        c = Contact.objects.create(workspace=self.ws, name='C', email='c@x.com')
        EmailThread.objects.create(contact=c, direction='outbound', subject='hi', body='yo')
        self.assertEqual(EmailThread.objects.filter(contact=c).count(), 1)

        self._post([c.pk])
        self.assertFalse(Contact.objects.filter(pk=c.pk).exists())
        self.assertEqual(EmailThread.objects.filter(contact_id=c.pk).count(), 0)

    def test_cannot_delete_other_workspace_contacts(self):
        other_ws, _ = _make_workspace('other')
        victim = Contact.objects.create(workspace=other_ws, name='Victim', email='v@x.com')

        resp = self._post([victim.pk])
        self.assertEqual(resp.status_code, 200)
        # ids outside the active workspace are silently ignored, not deleted
        self.assertEqual(resp.json()['deleted'], 0)
        self.assertTrue(Contact.objects.filter(pk=victim.pk).exists())

    def test_empty_selection_is_rejected(self):
        resp = self._post([])
        self.assertEqual(resp.status_code, 400)

    def test_non_integer_ids_ignored(self):
        c = Contact.objects.create(workspace=self.ws, name='C', email='c@x.com')
        resp = self._post(['not-a-number', c.pk])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['deleted'], 1)
        self.assertFalse(Contact.objects.filter(pk=c.pk).exists())

    def test_requires_workspace_session(self):
        # Without an active workspace the API decorator must reject the request.
        session = self.client.session
        del session['active_workspace_id']
        session.save()
        c = Contact.objects.create(workspace=self.ws, name='C', email='c@x.com')
        resp = self._post([c.pk])
        self.assertIn(resp.status_code, (401, 403))
        self.assertTrue(Contact.objects.filter(pk=c.pk).exists())
