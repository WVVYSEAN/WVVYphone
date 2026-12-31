import io
from unittest.mock import Mock, patch
from django.test import TestCase, SimpleTestCase
from django.core.management import call_command, CommandError
from crm.models import Contact
from crm.services.twilio_lookup import lookup, LookupConfigurationError


@patch.dict('os.environ', {'TWILIO_API_KEY_SID': 'test', 'TWILIO_API_KEY_SECRET': 'secret'})
class LookupTests(SimpleTestCase):
    @patch('crm.services.twilio_lookup.requests.get')
    def test_basic_only_and_explicit_validity(self, get):
        get.return_value = Mock(status_code=200)
        get.return_value.json.return_value = {'valid': True, 'phone_number': '+14155552671'}
        self.assertEqual(lookup('+14155552671')['status'], 'valid')
        self.assertEqual(get.call_args.kwargs['params'], {})
        get.return_value.json.return_value = {'valid': False, 'validation_errors': ['TOO_SHORT']}
        self.assertEqual(lookup('+123')['status'], 'invalid')
        get.return_value.json.return_value = {'valid': 'false'}
        self.assertEqual(lookup('+123')['status'], 'error')

    @patch('crm.services.twilio_lookup.requests.get')
    def test_country_required_and_auth_failure(self, get):
        self.assertEqual(lookup('4155552671')['status'], 'needs_country')
        get.assert_not_called()
        get.return_value = Mock(status_code=401)
        with self.assertRaises(LookupConfigurationError):
            lookup('4155552671', 'US')
        self.assertEqual(get.call_args.kwargs['params'], {'CountryCode': 'US'})

    @patch('crm.services.twilio_lookup.time.sleep')
    @patch('crm.services.twilio_lookup.requests.get')
    def test_rate_limit_bounded_and_not_invalid(self, get, sleep):
        get.return_value = Mock(status_code=429)
        self.assertEqual(lookup('+123')['status'], 'error')
        self.assertEqual(get.call_count, 3)


@patch.dict('os.environ', {'RAILWAY_PROJECT_ID': 'phone', 'TWILIO_API_KEY_SID': 'test', 'TWILIO_API_KEY_SECRET': 'secret'})
class BatchTests(TestCase):
    def run_batch(self, **kwargs):
        call_command('validate_contact_phones', expected_project='phone', stdout=io.StringIO(), **kwargs)

    @patch('crm.management.commands.validate_contact_phones.lookup')
    def test_preview_resume_and_duplicate_cache(self, lookup):
        a = Contact.objects.create(name='A', phone='+123')
        b = Contact.objects.create(name='B', phone='+123')
        lookup.return_value = {'input': '+123', 'status': 'valid', 'country_hint': ''}
        self.run_batch()
        lookup.assert_not_called()
        self.run_batch(apply=True)
        self.assertEqual(lookup.call_count, 1)
        self.run_batch(apply=True)
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(Contact.objects.count(), 2)
        a.refresh_from_db()
        self.assertIn('Valid', a.phone_lookup_label)
        a.phone = '+456'
        self.assertEqual(a.phone_lookup_label, 'Not checked')

    @patch('crm.management.commands.validate_contact_phones.lookup')
    def test_edited_phone_not_updated(self, lookup):
        a = Contact.objects.create(name='A', phone='+123')
        def change(*args):
            Contact.objects.filter(pk=a.pk).update(phone='+456')
            return {'input': '+123', 'status': 'invalid'}
        lookup.side_effect = change
        self.run_batch(apply=True)
        a.refresh_from_db()
        self.assertEqual(a.phone_lookup, {})

    def test_project_guard(self):
        with self.assertRaises(CommandError):
            call_command('validate_contact_phones', expected_project='source', apply=True)
