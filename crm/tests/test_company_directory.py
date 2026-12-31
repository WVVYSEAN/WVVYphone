from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from crm.models import Campaign, Company, CompanyActivity, Contact, ContactList, Workspace, WorkspaceMembership


class CompanyDirectoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='directory', email='directory@example.com')
        self.ws = Workspace.objects.create(name='Directory', owner=self.user)
        self.other = Workspace.objects.create(name='Other', owner=self.user)
        WorkspaceMembership.objects.create(user=self.user, workspace=self.ws, role='member')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        self.employee = Contact.objects.create(workspace=self.ws, name='Alex', company=' Acme ', role='Designer', email='alex@example.com')
        Contact.objects.create(workspace=self.ws, name='Blair', company='ACME')
        Contact.objects.create(workspace=self.other, name='Private employee', company='Acme')
        Contact.objects.create(workspace=self.ws, name='No company', company='   ')

    def test_directory_combines_employers_and_company_records_without_duplicates(self):
        Company.objects.create(workspace=self.ws, company_name='Acme', industry='Design')
        Company.objects.create(workspace=self.ws, company_name='Standalone')
        Company.objects.create(workspace=self.other, company_name='Private Company')
        response = self.client.get(reverse('companies'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['company_count'], 2)
        acme = list(response.context['page_obj'])[0]
        self.assertEqual(acme['employees'], 2)
        self.assertEqual(acme['industry'], 'Design')
        self.assertContains(response, '>Companies</a>')
        self.assertNotContains(response, 'Private Company')

    def test_employee_list_is_workspace_scoped_and_links_to_contact(self):
        response = self.client.get(reverse('company_detail'), {'name': ' ACME '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['employee_count'], 2)
        self.assertContains(response, reverse('contact_detail', args=[self.employee.pk]))
        self.assertNotContains(response, 'Private employee')

    def test_search_and_empty_company(self):
        Company.objects.create(workspace=self.ws, company_name='Standalone')
        self.assertEqual(self.client.get(reverse('companies'), {'q': 'standalone'}).context['company_count'], 1)
        response = self.client.get(reverse('company_detail'), {'name': 'Standalone'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No employees added yet')
        response = self.client.get(reverse('company_detail'), {'name': 'acme', 'q': 'Designer'})
        self.assertEqual(len(response.context['page_obj']), 1)

    def test_unknown_and_private_company_are_not_exposed(self):
        Company.objects.create(workspace=self.other, company_name='Private Company')
        for name in ('', 'missing', 'Private Company'):
            self.assertEqual(self.client.get(reverse('company_detail'), {'name': name}).status_code, 404)

    def test_punctuation_in_names_and_paging(self):
        Contact.objects.create(workspace=self.ws, name='Taylor', company='A/B & Partners')
        response = self.client.get(reverse('company_detail'), {'name': 'a/b & partners'})
        self.assertContains(response, 'Taylor')
        Company.objects.bulk_create([Company(workspace=self.ws, company_name=f'Company {i:03}') for i in range(51)])
        response = self.client.get(reverse('companies'), {'page': 2})
        self.assertTrue(response.context['page_obj'].has_previous())

    def test_sign_in_is_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('companies')).status_code, 302)

    def test_company_name_and_count_have_separate_destinations(self):
        response = self.client.get(reverse('companies'))
        self.assertContains(response, reverse('company_profile') + '?name=acme')
        self.assertContains(response, reverse('company_detail') + '?name=acme')

    def test_contact_derived_profile_is_read_only_until_saved(self):
        self.employee.company_domain = 'example.com'
        self.employee.save()
        response = self.client.get(reverse('company_profile'), {'name': ' ACME '})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'https://example.com')
        self.assertContains(response, 'No activity yet')
        self.assertContains(response, 'Not connected')
        self.assertEqual(response.context['employee_count'], 2)
        self.assertContains(response, reverse('contact_detail', args=[self.employee.pk]))
        self.assertFalse(Company.objects.filter(workspace=self.ws).exists())

    def test_profile_details_and_notes_persist_without_duplicate_companies(self):
        WorkspaceMembership.objects.filter(workspace=self.ws, user=self.user).update(role='admin')
        url = reverse('company_profile') + '?name=acme'
        data = {'action': 'profile', 'website': 'https://acme.example', 'email': 'hello@acme.example',
                'phone': '+1 555 0100', 'hq_location': 'Chicago', 'notes': 'Research notes', 'sec_cik': '12345'}
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        company = Company.objects.get(workspace=self.ws)
        self.assertEqual(company.notes, 'Research notes')
        self.assertEqual(company.sec_cik, '0000012345')
        self.assertEqual(company.activities.count(), 2)
        response = self.client.get(url)
        self.assertContains(response, 'hello@acme.example')
        self.assertContains(response, 'Research notes')

    def test_manual_activity_is_saved_and_cannot_choose_external_source(self):
        url = reverse('company_profile') + '?name=acme'
        response = self.client.post(url, {'action': 'activity', 'title': 'Company update',
                                        'summary': '<script>alert(1)</script>', 'source': 'sec_edgar'})
        self.assertEqual(response.status_code, 302)
        item = CompanyActivity.objects.get()
        self.assertEqual(item.source, 'manual')
        self.assertEqual(item.created_by, self.user)
        response = self.client.get(url)
        self.assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')

    def test_profile_rejects_invalid_input_and_other_workspace_companies(self):
        Company.objects.create(workspace=self.other, company_name='Private Company')
        url = reverse('company_profile')
        self.assertEqual(self.client.get(url, {'name': 'Private Company'}).status_code, 404)
        self.assertEqual(self.client.post(url + '?name=private+company', {'action': 'activity', 'title': 'Private'}).status_code, 404)
        self.assertEqual(self.client.post(url + '?name=acme', {'action': 'profile', 'sec_cik': 'not-a-cik'}).status_code, 400)
        self.assertEqual(self.client.post(url + '?name=acme', {'action': 'activity', 'title': ''}).status_code, 400)
        self.assertFalse(Company.objects.filter(workspace=self.ws).exists())

    def test_activity_pagination_is_company_scoped(self):
        company = Company.objects.create(workspace=self.ws, company_name='Acme')
        other = Company.objects.create(workspace=self.other, company_name='Acme')
        CompanyActivity.objects.create(company=other, title='Private activity')
        CompanyActivity.objects.bulk_create([CompanyActivity(company=company, title=f'Update {i}') for i in range(21)])
        preview = self.client.get(reverse('company_profile'), {'name': 'acme', 'page': 2})
        self.assertEqual(len(preview.context['activity_page']), 4)
        self.assertEqual(preview.context['activity_page'][0].title, 'Update 20')
        self.assertContains(preview, 'Show More')
        self.assertContains(preview, reverse('company_activity') + '?name=acme')
        self.assertNotContains(preview, 'Private activity')
        response = self.client.get(reverse('company_activity'), {'name': 'acme', 'page': 2})
        self.assertEqual(len(response.context['activity_page']), 1)
        self.assertNotContains(response, 'Private activity')
        self.assertContains(response, 'Back to company profile')

    def test_activity_page_handles_empty_private_and_unknown_companies(self):
        Company.objects.create(workspace=self.other, company_name='Private Company')
        url = reverse('company_activity')
        for name in ('', 'missing', 'Private Company'):
            self.assertEqual(self.client.get(url, {'name': name}).status_code, 404)
        response = self.client.get(url, {'name': 'acme'})
        self.assertContains(response, 'No activity yet')
        self.assertNotContains(self.client.get(reverse('company_profile'), {'name': 'acme'}), 'Show More')
        self.client.logout()
        self.assertEqual(self.client.get(url, {'name': 'acme'}).status_code, 302)

    def test_list_and_campaign_filters_intersect_on_contacts(self):
        campaign = Campaign.objects.create(workspace=self.ws, name='Launch')
        contact_list = ContactList.objects.create(workspace=self.ws, name='Designers')
        contact_list.contacts.add(self.employee)
        blair = Contact.objects.get(workspace=self.ws, name='Blair')
        blair.assigned_campaign = campaign
        blair.save()
        Company.objects.create(workspace=self.ws, company_name='Standalone')
        url = reverse('companies')
        for params in ({'list': contact_list.pk}, {'campaign': campaign.pk}):
            response = self.client.get(url, params)
            self.assertEqual(response.context['company_count'], 1)
            self.assertEqual(list(response.context['page_obj'])[0]['employees'], 1)
            self.assertContains(response, 'Matching employees')
        params = {'list': contact_list.pk, 'campaign': campaign.pk}
        self.assertEqual(self.client.get(url, params).context['company_count'], 0)
        self.employee.campaign = campaign
        self.employee.save()
        response = self.client.get(url, {**params, 'q': 'acme'})
        self.assertEqual(response.context['company_count'], 1)
        self.assertEqual(list(response.context['page_obj'])[0]['employees'], 1)
        self.assertEqual(self.client.get(url, {**params, 'q': 'missing'}).context['company_count'], 0)

    def test_filters_are_workspace_scoped_and_validate_ids(self):
        private_list = ContactList.objects.create(workspace=self.other, name='Private list')
        private_campaign = Campaign.objects.create(workspace=self.other, name='Private campaign')
        for param, private in (('list', private_list), ('campaign', private_campaign)):
            for value in ('bad', private.pk, '99999999999999999999999999999'):
                self.assertEqual(self.client.get(reverse('companies'), {param: value}).status_code, 404)
        response = self.client.get(reverse('companies'))
        self.assertNotContains(response, 'Private list')
        self.assertNotContains(response, 'Private campaign')

    def test_pagination_preserves_filters_and_search(self):
        campaign = Campaign.objects.create(workspace=self.ws, name='Launch')
        contact_list = ContactList.objects.create(workspace=self.ws, name='Prospects')
        contacts = [Contact.objects.create(workspace=self.ws, name='Person', company=f'Company {i}',
                    assigned_campaign=campaign) for i in range(51)]
        contact_list.contacts.add(*contacts)
        response = self.client.get(reverse('companies'), {'list': contact_list.pk,
                                   'campaign': campaign.pk, 'q': 'Company'})
        self.assertContains(response, f'&list={contact_list.pk}&campaign={campaign.pk}', html=False)
        self.assertEqual(response.context['page_obj'].paginator.num_pages, 2)

