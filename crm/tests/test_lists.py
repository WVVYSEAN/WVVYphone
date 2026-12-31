import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import (
    Campaign,
    Contact,
    ContactList,
    EmailThread,
    EmailVariant,
    HeatSettings,
    ListCampaignEnrollment,
    VariantSend,
    Workspace,
    WorkspaceMembership,
)


User = get_user_model()


def _workspace(name):
    user = User.objects.create_user(
        username=f'{name}-user',
        email=f'{name}@example.com',
        password='pw',
    )
    workspace = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(
        workspace=workspace,
        user=user,
        role='owner',
    )
    HeatSettings.get_for_workspace(workspace)
    return workspace, user


class ContactListTests(TestCase):
    def setUp(self):
        self.workspace, self.user = _workspace('lists')
        self.other_workspace, _ = _workspace('other-lists')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()

    def test_contacts_can_belong_to_multiple_workspace_lists(self):
        from crm.models import ContactList

        contact = Contact.objects.create(workspace=self.workspace, name='Dana Reed')
        first = ContactList.objects.create(workspace=self.workspace, name='Founders')
        second = ContactList.objects.create(workspace=self.workspace, name='Texas')

        first.contacts.add(contact)
        second.contacts.add(contact)

        self.assertEqual(set(contact.contact_lists.all()), {first, second})

    def test_lists_page_creates_and_scopes_named_lists(self):
        from crm.models import ContactList

        ContactList.objects.create(workspace=self.other_workspace, name='Private')

        response = self.client.post('/lists/', {'name': 'Founders'}, follow=True)

        self.assertEqual(response.status_code, 200)
        contact_list = ContactList.objects.get(
            workspace=self.workspace, name='Founders',
        )
        self.assertEqual(contact_list.created_by, self.user)
        self.assertContains(response, 'Founders')
        self.assertNotContains(response, 'Private')

    def test_lists_page_shows_contact_counts(self):
        from crm.models import ContactList

        contact_list = ContactList.objects.create(
            workspace=self.workspace, name='Founders',
        )
        contact_list.contacts.add(
            Contact.objects.create(workspace=self.workspace, name='Dana Reed'),
            Contact.objects.create(workspace=self.workspace, name='Marcus Hale'),
        )

        response = self.client.get('/lists/')

        self.assertContains(response, 'Founders')
        self.assertContains(response, '2 contacts')

    def test_duplicate_list_names_are_rejected_with_a_useful_message(self):
        from crm.models import ContactList

        ContactList.objects.create(workspace=self.workspace, name='Founders')

        response = self.client.post('/lists/', {'name': 'Founders'})

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'already exists', status_code=400)
        self.assertEqual(ContactList.objects.filter(workspace=self.workspace).count(), 1)

    def test_navigation_drawer_links_to_lists(self):
        html = self.client.get('/').content.decode()
        drawer = html.split('class="cole-account-menu"', 1)[1].split('</details>', 1)[0]

        self.assertIn('href="/lists/"', drawer)
        self.assertIn('>Lists</a>', drawer)

    def test_bulk_add_places_selected_workspace_contacts_on_one_list(self):
        from crm.models import ContactList

        contact_list = ContactList.objects.create(
            workspace=self.workspace, name='Founders',
        )
        first = Contact.objects.create(workspace=self.workspace, name='Dana Reed')
        second = Contact.objects.create(workspace=self.workspace, name='Marcus Hale')
        outsider = Contact.objects.create(
            workspace=self.other_workspace, name='Private Contact',
        )

        response = self.client.post(
            '/api/contact-lists/add-contacts/',
            data=json.dumps({
                'list_id': contact_list.pk,
                'contact_ids': [first.pk, second.pk, outsider.pk],
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['added'], 2)
        self.assertEqual(set(contact_list.contacts.all()), {first, second})

    def test_another_workspaces_list_cannot_be_changed(self):
        from crm.models import ContactList

        private_list = ContactList.objects.create(
            workspace=self.other_workspace, name='Private',
        )
        contact = Contact.objects.create(workspace=self.workspace, name='Dana Reed')

        response = self.client.post(
            '/api/contact-lists/add-contacts/',
            data=json.dumps({
                'list_id': private_list.pk,
                'contact_ids': [contact.pk],
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(private_list.contacts.exists())

    def test_bulk_add_rejects_non_object_json(self):
        response = self.client.post(
            '/api/contact-lists/add-contacts/',
            data=json.dumps([]),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_contacts_page_has_row_selection_and_list_menu(self):
        from crm.models import ContactList

        ContactList.objects.create(workspace=self.workspace, name='Founders')
        contact = Contact.objects.create(workspace=self.workspace, name='Dana Reed')

        html = self.client.get('/contacts/').content.decode()

        self.assertIn('id="contact-select-all"', html)
        self.assertIn(f'value="{contact.pk}"', html)
        self.assertIn('id="bulk-list"', html)
        self.assertIn('Add to list', html)
        self.assertIn('Founders', html)

    def test_contact_detail_sidebar_can_add_the_contact_to_a_list(self):
        from crm.models import ContactList

        ContactList.objects.create(workspace=self.workspace, name='Founders')
        contact = Contact.objects.create(workspace=self.workspace, name='Dana Reed')

        html = self.client.get(f'/contact/{contact.pk}/').content.decode()

        self.assertIn('id="contact-list-select"', html)
        self.assertIn('Founders', html)
        self.assertIn('id="list-form"', html)
        self.assertIn('cole-contact.js', html)


class ContactListDetailTests(TestCase):
    def setUp(self):
        self.workspace, self.user = _workspace('list-detail')
        self.other_workspace, _ = _workspace('other-list-detail')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()
        self.contact_list = ContactList.objects.create(
            workspace=self.workspace,
            name='Founders',
            created_by=self.user,
        )

    def _campaign(self, name='Founder Outreach'):
        campaign = Campaign.objects.create(
            workspace=self.workspace, name=name, status='active',
        )
        EmailVariant.objects.create(
            workspace=self.workspace,
            campaign=campaign,
            label='A',
            subject_line='Hello',
            body='Hello',
            status='active',
            review_status='approved',
        )
        return campaign

    def test_detail_lists_every_active_campaign_and_disables_ones_with_no_active_email(self):
        ready = self._campaign('Founder Outreach')
        waiting = self._campaign('Glow Up')
        waiting.variants.update(status='paused')

        html = self.client.get(f'/lists/{self.contact_list.pk}/').content.decode()

        self.assertIn(f'<option value="{ready.pk}">Founder Outreach</option>', html)
        self.assertIn(f'value="{waiting.pk}" disabled', html)
        self.assertIn('Glow Up — no active emails yet', html)

    def test_lists_page_links_each_list_to_its_detail_page(self):
        html = self.client.get('/lists/').content.decode()

        self.assertIn(f'href="/lists/{self.contact_list.pk}/"', html)

    def test_detail_shows_only_workspace_list_people_as_names_and_emails(self):
        dana = Contact.objects.create(
            workspace=self.workspace, name='Dana Reed', email='dana@example.com',
            company='Acme', role='COO',
        )
        marcus = Contact.objects.create(
            workspace=self.workspace, name='Marcus Hale', email='marcus@example.com',
        )
        private = Contact.objects.create(
            workspace=self.other_workspace, name='Private Person', email='private@example.com',
        )
        self.contact_list.contacts.add(dana, marcus, private)

        response = self.client.get(f'/lists/{self.contact_list.pk}/')
        html = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Dana Reed')
        self.assertContains(response, 'dana@example.com')
        self.assertContains(response, 'Marcus Hale')
        self.assertNotContains(response, 'Private Person')
        self.assertNotIn('Acme', html)
        self.assertNotIn('COO', html)

    def test_detail_paginates_contacts(self):
        contacts = [
            Contact(
                workspace=self.workspace,
                name=f'Person {index:03d}',
                email=f'person{index:03d}@example.com',
            )
            for index in range(101)
        ]
        Contact.objects.bulk_create(contacts)
        self.contact_list.contacts.add(*Contact.objects.filter(workspace=self.workspace))

        first_page = self.client.get(f'/lists/{self.contact_list.pk}/')
        second_page = self.client.get(f'/lists/{self.contact_list.pk}/?page=2')

        self.assertContains(first_page, 'Person 000')
        self.assertNotContains(first_page, 'Person 100')
        self.assertContains(second_page, 'Person 100')
        self.assertContains(second_page, '101 contacts')

    def test_detail_sidebar_shows_creator_created_date_and_campaign_history(self):
        campaign = self._campaign()
        ListCampaignEnrollment.objects.create(
            workspace=self.workspace,
            contact_list=self.contact_list,
            campaign=campaign,
            created_by=self.user,
            queue_position='front',
            eligible_count=4,
            queued_count=3,
            skipped_count=1,
        )

        response = self.client.get(f'/lists/{self.contact_list.pk}/')

        self.assertContains(response, self.user.email)
        self.assertContains(response, self.contact_list.created_at.strftime('%b'))
        self.assertContains(response, 'Founder Outreach')
        self.assertContains(response, '3 queued')

    def test_another_workspace_cannot_view_the_list(self):
        private = ContactList.objects.create(
            workspace=self.other_workspace, name='Private',
        )

        response = self.client.get(f'/lists/{private.pk}/')

        self.assertEqual(response.status_code, 404)

    def test_whole_list_enrollment_queues_eligible_contacts_at_the_front(self):
        campaign = self._campaign()
        eligible = Contact.objects.create(
            workspace=self.workspace, name='Eligible', email='eligible@example.com',
            stage='cold_lead',
        )
        suppressed = Contact.objects.create(
            workspace=self.workspace, name='Suppressed', email='stop@example.com',
            unsubscribed=True,
        )
        missing_email = Contact.objects.create(
            workspace=self.workspace, name='Missing Email', email='',
        )
        self.contact_list.contacts.add(eligible, suppressed, missing_email)

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['queued'], 1)
        self.assertEqual(response.json()['skipped'], 2)
        eligible.refresh_from_db()
        self.assertEqual(eligible.assigned_campaign, campaign)
        self.assertEqual(eligible.stage, 'hopper')
        self.assertTrue(eligible.sequence_started)
        self.assertEqual(eligible.queue_priority, 1)
        suppressed.refresh_from_db()
        self.assertIsNone(suppressed.assigned_campaign)
        self.assertEqual(EmailThread.objects.count(), 0)

    def test_whole_list_enrollment_can_queue_at_the_back(self):
        campaign = self._campaign()
        contact = Contact.objects.create(
            workspace=self.workspace, name='Eligible', email='eligible@example.com',
        )
        self.contact_list.contacts.add(contact)

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'back'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        contact.refresh_from_db()
        self.assertEqual(contact.queue_priority, -1)

    @patch('crm.views.Contact.objects.bulk_update')
    def test_whole_list_enrollment_uses_set_based_update(self, bulk_update):
        campaign = self._campaign()
        contacts = [
            Contact(workspace=self.workspace, name=f'Person {index}', email=f'p{index}@example.com')
            for index in range(3)
        ]
        Contact.objects.bulk_create(contacts)
        self.contact_list.contacts.add(*Contact.objects.filter(workspace=self.workspace))

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['queued'], 3)
        bulk_update.assert_not_called()

    def test_whole_list_enrollment_skips_whitespace_only_email(self):
        campaign = self._campaign()
        contacts = [
            Contact(workspace=self.workspace, name='Spaces', email='   '),
            Contact(workspace=self.workspace, name='Tabs', email='\t\n'),
            Contact(workspace=self.workspace, name='Non-breaking', email='\u00a0'),
        ]
        Contact.objects.bulk_create(contacts)
        self.contact_list.contacts.add(*Contact.objects.filter(workspace=self.workspace))

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['queued'], 0)
        self.assertEqual(response.json()['skipped'], 3)

    def test_whole_list_enrollment_skips_contacts_already_sent_that_campaign(self):
        campaign = self._campaign()
        contact = Contact.objects.create(
            workspace=self.workspace, name='Already Sent', email='sent@example.com',
        )
        self.contact_list.contacts.add(contact)
        variant = campaign.variants.get()
        VariantSend.objects.create(
            workspace=self.workspace,
            variant=variant,
            contact=contact,
            subject_line_used='Hello',
            open_tracking_token='list-sent-token',
        )

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['queued'], 0)
        self.assertEqual(response.json()['skipped'], 1)

    def test_lists_page_count_excludes_cross_workspace_memberships(self):
        local = Contact.objects.create(
            workspace=self.workspace, name='Local', email='local@example.com',
        )
        private = Contact.objects.create(
            workspace=self.other_workspace, name='Private', email='private@example.com',
        )
        self.contact_list.contacts.add(local, private)

        response = self.client.get('/lists/')

        self.assertContains(response, '1 contact')
        self.assertNotContains(response, '2 contacts')

    def test_whole_list_enrollment_rejects_malformed_campaign_id(self):
        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': 'abc', 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    @patch('crm.services.locks.exclusive')
    def test_whole_list_enrollment_retries_when_outreach_is_running(self, exclusive):
        class BusyLock:
            def __enter__(self):
                return False

            def __exit__(self, exc_type, exc, traceback):
                return False

        exclusive.return_value = BusyLock()
        campaign = self._campaign()

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(ListCampaignEnrollment.objects.count(), 0)

    def test_whole_list_enrollment_rejects_cross_workspace_campaigns(self):
        campaign = Campaign.objects.create(
            workspace=self.other_workspace, name='Private Campaign', status='active',
        )

        response = self.client.post(
            f'/api/contact-lists/{self.contact_list.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)
