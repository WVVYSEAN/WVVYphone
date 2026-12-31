from unittest.mock import patch
from django.test import TestCase, SimpleTestCase
from django.contrib.auth import get_user_model
from django.urls import reverse
from crm.models import Company, Contact, ContactList, SocialScan, Workspace, WorkspaceMembership
from crm.services.social_discovery import discover, social_url, public_url


class DiscoveryTests(SimpleTestCase):
    def test_profile_validation(self):
        self.assertEqual(social_url('https://www.linkedin.com/company/acme/?x=1'), ('linkedin', 'https://linkedin.com/company/acme'))
        for url in ['https://instagram.com/p/post', 'https://facebook.com/sharer.php?u=x', 'https://linkedin.com.evil.test/company/acme', 'https://linkedin.com/in/jane']:
            self.assertIsNone(social_url(url))
        self.assertIsNotNone(social_url('https://linkedin.com/in/jane', True))

    def test_private_network_rejected(self):
        with self.assertRaises(ValueError):
            public_url('http://127.0.0.1/')

    @patch('crm.services.social_discovery.fetch')
    def test_person_does_not_inherit_company_socials(self, fetch):
        fetch.side_effect = [('https://acme.test/robots.txt', 'User-agent: *\nAllow: /'), ('https://acme.test/', '<a href="https://instagram.com/acme">Instagram</a><a href="/team/jane-doe">Jane</a>'), ('https://acme.test/team/jane-doe', '<a href="https://linkedin.com/in/jane-doe">Jane</a>')]
        candidates, _ = discover({'kind':'contact', 'name':'Jane Doe', 'website':'https://acme.test'})
        self.assertEqual([c['network'] for c in candidates], ['linkedin'])


class SocialViewsTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username='social')
        self.ws = Workspace.objects.create(name='Social', owner=user)
        WorkspaceMembership.objects.create(user=user, workspace=self.ws, role='member')
        self.client.force_login(user)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_list_is_manual_and_deduplicated(self):
        listing = ContactList.objects.create(workspace=self.ws, name='Prospects')
        listing.contacts.add(Contact.objects.create(workspace=self.ws, name='A', company='Acme'), Contact.objects.create(workspace=self.ws, name='B', company=' ACME '))
        self.client.get(reverse('contact_list_detail', args=[listing.pk]))
        self.assertFalse(SocialScan.objects.exists())
        response = self.client.post(reverse('social_start'), {'kind':'list', 'pk':listing.pk})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(SocialScan.objects.get().targets), 1)

    def test_review_preserves_existing_and_scopes_workspace(self):
        company = Company.objects.create(workspace=self.ws, company_name='Acme', linkedin='https://linkedin.com/company/original')
        scan = SocialScan.objects.create(workspace=self.ws, status='complete', results=[{'target':{'kind':'company','name':'Acme','website':''},'candidates':[{'network':'linkedin','url':'https://linkedin.com/company/other','saved':False}, {'network':'instagram','url':'https://instagram.com/acme','saved':False}]}])
        endpoint = reverse('social_accept', args=[scan.pk])
        self.assertEqual(self.client.post(endpoint, {'result':0,'candidate':0}).status_code, 400)
        self.assertEqual(self.client.post(endpoint, {'result':0,'candidate':1}).status_code, 302)
        company.refresh_from_db()
        self.assertEqual(company.instagram, 'https://instagram.com/acme')
        self.assertEqual(company.linkedin, 'https://linkedin.com/company/original')
        other = Workspace.objects.create(name='Other', owner=self.ws.owner)
        scan.workspace = other
        scan.save()
        self.assertEqual(self.client.get(reverse('social_scan', args=[scan.pk])).status_code, 404)

    def test_scan_pages_render_for_each_status(self):
        target = {'kind': 'company', 'name': 'Acme', 'website': 'https://acme.test'}
        result = {'target': target, 'note': '', 'candidates': [
            {'network': 'linkedin', 'url': 'https://linkedin.com/company/acme',
             'source': 'https://acme.test', 'saved': False}]}
        for status in ('queued', 'running', 'complete', 'failed'):
            with self.subTest(status=status):
                scan = SocialScan.objects.create(workspace=self.ws, status=status,
                    targets=[target], results=[result] if status == 'complete' else [])
                response = self.client.get(reverse('social_scan', args=[scan.pk]))
                self.assertContains(response, 'Find Socials')
                if status == 'complete':
                    self.assertContains(response, 'Save reviewed link')
        self.assertEqual(self.client.get(reverse('social_history')).status_code, 200)
