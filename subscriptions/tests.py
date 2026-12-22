from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import StripeWebhookEvent, Subscription, SubscriptionLink
from .services import BillingError, consume_link, create_link
from .webhooks import process_event


class SubscriptionTests(TestCase):
    def setUp(self):
        # Adapt this fixture if your custom User model needs additional fields.
        User = get_user_model()
        fields = {User.USERNAME_FIELD: 'test@example.com' if User.USERNAME_FIELD == 'email' else 'test-user'}
        if User.USERNAME_FIELD != 'email':
            fields['email'] = 'test@example.com'
        self.user = User.objects.create_user(password='Test-only-password-123!', **fields)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_status_envelope(self):
        response = self.client.get(reverse('subscriptions:status'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['status'], 'inactive')
        self.assertFalse(response.data['data']['has_access'])
        self.assertIn('message', response.data)

    def test_trial_access_expires(self):
        sub = Subscription(user=self.user, status='trialing', trial_end=timezone.now() + timedelta(hours=1))
        self.assertTrue(sub.has_access)
        sub.trial_end = timezone.now() - timedelta(seconds=1)
        self.assertFalse(sub.has_access)

    def test_paid_access_and_past_due(self):
        sub = Subscription(user=self.user, status='active', current_period_end=timezone.now() + timedelta(days=5))
        self.assertTrue(sub.has_access)
        sub.status = 'past_due'
        self.assertFalse(sub.has_access)

    def test_link_is_single_use(self):
        link = create_link(self.user, 'checkout')
        token = parse_qs(urlsplit(link['url']).fragment)['token'][0]
        user, purpose = consume_link(token)
        self.assertEqual(user, self.user)
        self.assertEqual(purpose, 'checkout')
        with self.assertRaises(BillingError):
            consume_link(token)

    @override_settings(FRONTEND_URL='https://pay.example.com/')
    def test_create_link_url_includes_encoded_email_and_token(self):
        self.user.email = 'test+trial@example.com'
        self.user.save(update_fields=['email'])
        response = self.client.post(
            reverse('subscriptions:create-link'), {'purpose': 'checkout'}, format='json'
        )
        self.assertEqual(response.status_code, 201)
        self.assertIn('message', response.data)
        url = urlsplit(response.data['data']['url'])
        self.assertEqual(url.path, '/subscription')
        self.assertEqual(url.query, '')
        fields = parse_qs(url.fragment)
        self.assertEqual(fields['email'], [self.user.email])
        self.assertRegex(fields['token'][0], r'^[A-Za-z0-9_-]{43}$')
        self.assertIn('test%2Btrial%40example.com', url.fragment)
        self.assertNotEqual(SubscriptionLink.objects.get(user=self.user).token_hash, fields['token'][0])

    @patch('subscriptions.views.create_checkout', return_value={'url': None, 'client_secret': 'cs_test_secret', 'session_id': 'cs_test', 'trial_days': 7})
    def test_exchange_returns_envelope(self, mocked):
        link = create_link(self.user, 'checkout')
        token = parse_qs(urlsplit(link['url']).fragment)['token'][0]
        self.client = APIClient()
        response = self.client.post(reverse('subscriptions:exchange-token'), {'token': token, 'email': self.user.email}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['session_id'], 'cs_test')
        self.assertEqual(response.data['data']['account_email'], self.user.email)
        self.assertEqual(response.data['data']['client_secret'], 'cs_test_secret')
        self.assertEqual(response.data['data']['purpose'], 'checkout')
        self.assertEqual(response.data['data']['trial_days'], 7)
        self.assertIn('message', response.data)
        mocked.assert_called_once_with(self.user)
        replay = self.client.post(reverse('subscriptions:exchange-token'), {'token': token}, format='json')
        self.assertEqual(replay.status_code, 400)
        self.assertIn('message', replay.data)

    def test_webhook_signature_required(self):
        self.client = APIClient()
        response = self.client.post(reverse('subscriptions:webhook'), {}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('message', response.data)

    @patch('subscriptions.webhooks.sync_locked')
    def test_webhook_deduplication(self, mocked):
        Subscription.objects.create(user=self.user, stripe_customer_id='cus_test')
        event = {'id': 'evt_test', 'type': 'customer.subscription.updated',
                 'data': {'object': {'customer': 'cus_test'}}}
        self.assertEqual(process_event(event), 'processed')
        self.assertEqual(process_event(event), 'duplicate')
        self.assertEqual(StripeWebhookEvent.objects.count(), 1)
        mocked.assert_called_once()

    @patch('subscriptions.services.stripe.checkout.Session.create')
    @patch('subscriptions.services.stripe.checkout.Session.list')
    @patch('subscriptions.services.stripe.Subscription.list')
    @patch('subscriptions.services.stripe.Customer.create')
    def test_first_checkout_requires_card_and_trial(self, customer, subscriptions, sessions, checkout):
        customer.return_value.id = 'cus_test'
        subscriptions.return_value.auto_paging_iter.return_value = []
        sessions.return_value.auto_paging_iter.return_value = []
        checkout.return_value = {'id': 'cs_test', 'url': 'https://checkout.stripe.com/test'}
        response = self.client.post(reverse('subscriptions:create-checkout'), {}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['session_id'], 'cs_test')
        kwargs = checkout.call_args.kwargs
        self.assertEqual(kwargs['payment_method_collection'], 'always')
        self.assertEqual(kwargs['subscription_data']['trial_period_days'], 7)
        self.assertEqual(kwargs['mode'], 'subscription')
        self.assertTrue(kwargs['idempotency_key'])

    @patch('subscriptions.services.stripe.checkout.Session.create')
    @patch('subscriptions.services.stripe.checkout.Session.list')
    @patch('subscriptions.services.stripe.Subscription.list')
    def test_used_trial_not_repeated(self, subscriptions, sessions, checkout):
        Subscription.objects.create(user=self.user, stripe_customer_id='cus_test', has_used_trial=True)
        subscriptions.return_value.auto_paging_iter.return_value = []
        sessions.return_value.auto_paging_iter.return_value = []
        checkout.return_value = {'id': 'cs_test', 'url': 'https://checkout.stripe.com/test'}
        response = self.client.post(reverse('subscriptions:create-checkout'), {}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('trial_period_days', checkout.call_args.kwargs['subscription_data'])

    @patch('subscriptions.services.stripe.checkout.Session.create')
    @patch('subscriptions.services.stripe.Subscription.list')
    def test_existing_subscription_blocks_checkout(self, subscriptions, checkout):
        from django.conf import settings
        Subscription.objects.create(user=self.user, stripe_customer_id='cus_test')
        period_end = int((timezone.now() + timedelta(days=30)).timestamp())
        subscriptions.return_value.auto_paging_iter.return_value = [{
            'id': 'sub_test', 'customer': 'cus_test', 'status': 'active', 'created': 100,
            'items': {'data': [{'price': {'id': settings.STRIPE_PRICE_ID}, 'current_period_end': period_end}]},
        }]
        response = self.client.post(reverse('subscriptions:create-checkout'), {}, format='json')
        self.assertEqual(response.status_code, 409)
        checkout.assert_not_called()
        sub = Subscription.objects.get(user=self.user)
        self.assertTrue(sub.has_access)

    def test_email_must_match_link_owner(self):
        link = create_link(self.user, 'checkout')
        url = urlsplit(link['url'])
        self.assertEqual(parse_qs(url.fragment)['email'][0], self.user.email)
        token = parse_qs(url.fragment)['token'][0]
        with self.assertRaises(BillingError):
            consume_link(token, 'wrong@example.com')
        user, purpose = consume_link(token, self.user.email)
        self.assertEqual(user, self.user)

    @patch('subscriptions.services.stripe.checkout.Session.create')
    @patch('subscriptions.services.stripe.checkout.Session.list')
    @patch('subscriptions.services.stripe.Subscription.list')
    def test_embedded_checkout_has_client_secret_and_trial(self, subscriptions, sessions, checkout):
        Subscription.objects.create(user=self.user, stripe_customer_id='cus_test')
        subscriptions.return_value.auto_paging_iter.return_value = []
        sessions.return_value.auto_paging_iter.return_value = []
        checkout.return_value = {'id': 'cs_test', 'url': None, 'client_secret': 'cs_test_secret',
                                 'metadata': {'trial_days': '7'}}
        response = self.client.post(reverse('subscriptions:create-checkout'), {}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['client_secret'], 'cs_test_secret')
        self.assertEqual(response.data['data']['trial_days'], 7)
        self.assertEqual(checkout.call_args.kwargs['ui_mode'], 'embedded_page')
        self.assertIn('return_url', checkout.call_args.kwargs)
        self.assertNotIn('success_url', checkout.call_args.kwargs)

    @patch('subscriptions.services.stripe.PaymentMethod.list')
    @patch('subscriptions.services.stripe.Customer.retrieve')
    def test_payment_methods_masked(self, customer, methods):
        Subscription.objects.create(user=self.user, stripe_customer_id='cus_test')
        customer.return_value = {'invoice_settings': {'default_payment_method': 'pm_test'}}
        methods.return_value.auto_paging_iter.return_value = [
            {'id': 'pm_test', 'card': {'brand': 'visa', 'last4': '4242', 'exp_month': 12, 'exp_year': 2030,
                                      'fingerprint': 'not-returned'}}
        ]
        response = self.client.get(reverse('subscriptions:payment-methods'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data'][0], {
            'id': 'pm_test', 'brand': 'visa', 'last4': '4242',
            'exp_month': 12, 'exp_year': 2030, 'is_default': True,
        })
        methods.assert_called_once_with(customer='cus_test', type='card', limit=100)
