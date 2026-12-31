from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings
from unittest.mock import patch
from django.core.cache import cache


@override_settings(DEBUG=True, LOCAL_DEV_LOGIN=True, ALLOWED_HOSTS=['localhost', 'wvvy.pro', 'testserver'])
class LocalLoginTests(TestCase):
    def setUp(self):
        self.user, _ = get_user_model().objects.get_or_create(
            email='seanconormcdonnell@gmail.com', defaults={'username': 'sean'})

    def test_local_sign_in_uses_fixed_account(self):
        response = self.client.post('/auth/local/', {'email': 'other@example.com'},
                                    HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

    def test_denied_outside_explicit_local_debug_mode(self):
        for debug, enabled, host, peer in [
            (False, True, 'localhost', '127.0.0.1'),
            (True, False, 'localhost', '127.0.0.1'),
            (True, True, 'wvvy.pro', '127.0.0.1'),
            (True, True, 'localhost', '192.0.2.1'),
        ]:
            with self.subTest(debug=debug, enabled=enabled, host=host, peer=peer):
                with override_settings(DEBUG=debug, LOCAL_DEV_LOGIN=enabled):
                    response = self.client.post('/auth/local/', HTTP_HOST=host,
                                                REMOTE_ADDR=peer)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn('_auth_user_id', self.client.session)

    def test_requires_post_and_csrf(self):
        self.assertEqual(self.client.get('/auth/local/', HTTP_HOST='localhost').status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(
            '/auth/local/', HTTP_HOST='localhost').status_code, 403)

    def test_inactive_account_cannot_sign_in(self):
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.client.post('/auth/local/', HTTP_HOST='localhost').status_code, 404)


@override_settings(APP_ENV='development', DEV_PASSWORD_LOGIN=True)
class HostedDevLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, _ = get_user_model().objects.get_or_create(
            email='seanconormcdonnell@gmail.com', defaults={'username': 'hosted-sean'})
        self.user.set_password('test-development-password')
        self.user.save()

    def test_password_is_required_and_correct_password_signs_in(self):
        self.client.post('/auth/dev/', {'password': 'wrong'})
        self.assertNotIn('_auth_user_id', self.client.session)
        response = self.client.post('/auth/dev/', {'password': 'test-development-password'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

    @override_settings(APP_ENV='production')
    def test_disabled_in_production_even_if_flag_is_enabled(self):
        self.assertEqual(self.client.post('/auth/dev/', {'password': 'test-development-password'}).status_code, 404)
        self.assertNotContains(self.client.get('/auth/login/'), 'Development password')

    def test_login_rejects_get_and_missing_csrf(self):
        self.assertEqual(self.client.get('/auth/dev/').status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post('/auth/dev/', {'password': 'test-development-password'}).status_code, 403)

    def test_repeated_failed_attempts_are_throttled(self):
        for _ in range(10):
            self.client.post('/auth/dev/', {'password': 'wrong'})
        self.assertEqual(self.client.post('/auth/dev/', {'password': 'wrong'}).status_code, 429)


class DevSendingTests(SimpleTestCase):
    @override_settings(OUTBOUND_EMAIL_ENABLED=False)
    def test_disabled_transport_makes_no_external_request(self):
        from crm.services.resend import send
        with patch('crm.services.resend._requests.post') as request:
            with self.assertRaisesMessage(RuntimeError, 'Email sending is disabled'):
                send('test-token', from_addr='dev@example.com', to=['test@example.com'], subject='Test')
        request.assert_not_called()
