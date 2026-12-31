import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import (
    ApifySearch,
    ContactList,
    HeatSettings,
    Workspace,
    WorkspaceMembership,
)


User = get_user_model()


class ApifyListSelectionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='apify-list-user', email='apify-list@example.com', password='pw',
        )
        self.workspace = Workspace.objects.create(name='Apify Lists', owner=self.user)
        WorkspaceMembership.objects.create(
            workspace=self.workspace, user=self.user, role='owner',
        )
        HeatSettings.get_for_workspace(self.workspace)
        self.search = ApifySearch.objects.create(
            workspace=self.workspace, user=self.user, name='Founders', filters={},
        )
        self.contact_list = ContactList.objects.create(
            workspace=self.workspace, name='Founders',
        )
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()

    def test_manual_run_records_the_chosen_list_on_the_search_and_run(self):
        with patch('crm.services.apify.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'data': {'id': 'run-1'}}
            response = self.client.post(
                f'/apify/search/{self.search.pk}/run/',
                data=json.dumps({'list_id': self.contact_list.pk}),
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.search.refresh_from_db()
        self.assertEqual(self.search.contact_list, self.contact_list)
        self.assertEqual(self.search.runs.get().contact_list, self.contact_list)

    def test_another_workspaces_list_is_rejected(self):
        outsider = User.objects.create_user(
            username='outsider', email='outsider@example.com', password='pw',
        )
        other = Workspace.objects.create(name='Other', owner=outsider)
        WorkspaceMembership.objects.create(workspace=other, user=outsider, role='owner')
        private = ContactList.objects.create(workspace=other, name='Private')

        response = self.client.post(
            f'/apify/search/{self.search.pk}/run/',
            data=json.dumps({'list_id': private.pk}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_manual_run_rejects_non_object_json(self):
        response = self.client.post(
            f'/apify/search/{self.search.pk}/run/',
            data=json.dumps([]),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_manual_run_rejects_invalid_json_without_calling_apify(self):
        with patch('crm.services.apify.requests.post') as post:
            response = self.client.post(
                f'/apify/search/{self.search.pk}/run/',
                data='{',
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 400)
        post.assert_not_called()

    def test_manual_run_rejects_non_scalar_list_id(self):
        response = self.client.post(
            f'/apify/search/{self.search.pk}/run/',
            data=json.dumps({'list_id': {}}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_selecting_no_list_clears_a_saved_search_list(self):
        self.search.contact_list = self.contact_list
        self.search.save(update_fields=['contact_list'])

        with patch('crm.services.apify.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'data': {'id': 'run-without-list'}}
            response = self.client.post(
                f'/apify/search/{self.search.pk}/run/',
                data=json.dumps({'list_id': None}),
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.search.refresh_from_db()
        self.assertIsNone(self.search.contact_list)
        self.assertIsNone(self.search.runs.get().contact_list)

    def test_scheduled_run_uses_the_list_saved_on_the_search(self):
        self.search.contact_list = self.contact_list
        self.search.save(update_fields=['contact_list'])

        with patch('crm.services.apify.requests.post') as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {'data': {'id': 'scheduled-run'}}
            from crm.services.apify import trigger_apify_run
            run = trigger_apify_run(
                self.search, self.user, 'schedule', self.workspace,
            )

        self.assertEqual(run.contact_list, self.contact_list)

    def test_lead_search_modal_offers_workspace_lists(self):
        response = self.client.get('/leads/search/')

        self.assertContains(response, 'id="modal-list-select"')
        self.assertContains(response, 'Founders')
