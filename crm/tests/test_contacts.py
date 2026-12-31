from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from crm.models import Contact, HeatSettings, Workspace, WorkspaceMembership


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


class ContactsPageTests(TestCase):
    def setUp(self):
        self.workspace, self.user = _workspace('contacts')
        self.other_workspace, _ = _workspace('other-contacts')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()

    def test_contacts_are_workspace_scoped_and_newest_first(self):
        older = Contact.objects.create(
            workspace=self.workspace,
            name='Older Contact',
            email='older@example.com',
        )
        newer = Contact.objects.create(
            workspace=self.workspace,
            name='Newer Contact',
            email='newer@example.com',
        )
        Contact.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=2),
        )
        Contact.objects.create(
            workspace=self.other_workspace,
            name='Other Workspace',
            email='private@example.com',
        )

        response = self.client.get('/contacts/')

        self.assertEqual(response.status_code, 200)
        contacts = list(response.context['page_obj'].object_list)
        self.assertEqual([contact.pk for contact in contacts], [newer.pk, older.pk])
        self.assertNotContains(response, 'Other Workspace')

    def test_default_table_has_useful_identity_and_activity_columns(self):
        Contact.objects.create(workspace=self.workspace, name='Dana Reed', email='dana@example.com', location='Austin, Texas, United States')
        html = self.client.get('/contacts/').content.decode()
        for label in ('Name and email', 'City', 'Stage', 'Campaign', 'Last touch'):
            self.assertIn(label, html)
        self.assertIn('Dana Reed', html)
        self.assertIn('Austin', html)
        self.assertIn('Needs a reply', html)
        self.assertIn('id="contacts-bulk"', html)

    def test_available_sort_fields_are_preserved(self):
        response = self.client.get('/contacts/')
        keys = [key for key, label in response.context['sort_options']]
        self.assertIn('email', keys)
        self.assertIn('company', keys)
        self.assertIn('city', keys)
        self.assertContains(response, 'id="contacts-sort"')

    def test_a_column_sort_orders_the_full_result(self):
        Contact.objects.create(
            workspace=self.workspace,
            name='Zulu',
            email='zulu@example.com',
        )
        Contact.objects.create(
            workspace=self.workspace,
            name='Alpha',
            email='alpha@example.com',
        )

        response = self.client.get('/contacts/?sort=email&dir=asc')

        contacts = list(response.context['page_obj'].object_list)
        self.assertEqual(
            [contact.email for contact in contacts],
            ['alpha@example.com', 'zulu@example.com'],
        )

    def test_country_sort_uses_the_country_not_the_city(self):
        Contact.objects.create(
            workspace=self.workspace,
            name='Austin Contact',
            location='Austin, Texas, United States',
        )
        Contact.objects.create(
            workspace=self.workspace,
            name='Zurich Contact',
            location='Zurich, Zurich, Switzerland',
        )

        response = self.client.get('/contacts/?sort=country&dir=asc')

        contacts = list(response.context['page_obj'].object_list)
        self.assertEqual(
            [contact.list_country for contact in contacts],
            ['Switzerland', 'United States'],
        )

    def test_contact_names_open_the_existing_detail_view(self):
        contact = Contact.objects.create(
            workspace=self.workspace,
            name='Dana Reed',
            email='dana@example.com',
        )

        html = self.client.get('/contacts/').content.decode()

        self.assertIn(f'href="/contact/{contact.pk}/"', html)

    def test_search_filters_contacts_across_the_useful_identity_fields(self):
        Contact.objects.create(
            workspace=self.workspace,
            name='Dana Reed',
            email='dana@example.com',
            company='Northstar Labs',
            role='COO',
            location='Austin, Texas, United States',
        )
        Contact.objects.create(
            workspace=self.workspace,
            name='Marcus Hale',
            email='marcus@example.com',
            company='Acme',
            role='CFO',
            location='London, United Kingdom',
        )

        response = self.client.get('/contacts/?q=northstar')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Dana Reed')
        self.assertNotContains(response, 'Marcus Hale')
        self.assertEqual(response.context['query'], 'northstar')

    def test_search_form_preserves_the_query_and_sort_state(self):
        Contact.objects.create(workspace=self.workspace, name='Dana Reed')

        html = self.client.get('/contacts/?q=Dana&sort=name&dir=asc').content.decode()

        self.assertIn('id="contacts-search"', html)
        self.assertIn('name="q"', html)
        self.assertIn('value="Dana"', html)
        self.assertIn('value="name" selected', html)
        self.assertIn('value="asc" selected', html)
        self.assertIn('q=Dana', html)

    def test_visible_navigation_links_to_contacts(self):
        html = self.client.get('/').content.decode()
        nav = html.split('aria-label="Main"', 1)[1].split('</nav>', 1)[0]
        self.assertIn('href="/contacts/"', nav)
        self.assertIn('Contacts</a>', nav)



class ContactsPageSizeTests(TestCase):
    def setUp(self):
        self.workspace, self.user = _workspace('sizes')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()
        Contact.objects.bulk_create([
            Contact(workspace=self.workspace, name=f'Person {i}', email=f'p{i}@example.com')
            for i in range(520)
        ])

    def _shown(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response, len(response.context['page_obj'].object_list)

    def test_defaults_to_100(self):
        response, shown = self._shown('/contacts/')
        self.assertEqual(shown, 100)
        self.assertEqual(response.context['per'], '100')

    def test_each_size_is_honoured(self):
        for per, expected in (('200', 200), ('500', 500), ('all', 520)):
            with self.subTest(per=per):
                _, shown = self._shown(f'/contacts/?per={per}')
                self.assertEqual(shown, expected)

    def test_all_is_a_single_page(self):
        response, _ = self._shown('/contacts/?per=all')
        self.assertFalse(response.context['page_obj'].has_other_pages())

    def test_all_with_no_matches_does_not_error(self):
        _, shown = self._shown('/contacts/?per=all&q=nobody-matches-this')
        self.assertEqual(shown, 0)

    def test_unknown_size_falls_back_to_100(self):
        for per in ('7', '100000', 'abc', ''):
            with self.subTest(per=per):
                _, shown = self._shown(f'/contacts/?per={per}')
                self.assertEqual(shown, 100)

    def test_size_survives_paging_sorting_and_search(self):
        from html import unescape
        from urllib.parse import parse_qs, urlsplit
        import re
        html = self.client.get('/contacts/?per=200&q=Person').content.decode()
        link = next(unescape(href) for href in re.findall(r'href="([^"]+)"', html) if 'page=2' in href)
        query = parse_qs(urlsplit(link).query)
        self.assertEqual(query['per'], ['200'])
        self.assertEqual(query['q'], ['Person'])
        self.assertEqual(query['sort'], ['created_at'])
        self.assertIn('value="200" selected', html)
