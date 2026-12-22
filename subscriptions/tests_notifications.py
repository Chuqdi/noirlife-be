"""Regression tests for lifecycle notifications; no live Stripe/Expo requests."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Subscription, SubscriptionNotification
from .notifications import (
    CANCEL_ENDING, CANCEL_SCHEDULED, PAYMENT_FAILED, PAYMENT_PAID, RENEWAL_UPCOMING,
    SUBSCRIPTION_ENDED, TRIAL_ENDING, TRIAL_STARTED,
    dispatch_pending_notifications, due_reminder, process_push_receipts,
    queue_due_for_subscription, queue_due_reminders, queue_invoice_notice,
    queue_subscription_changes, snapshot_subscription,
)
from .webhooks import process_event


TOKEN = 'ExpoPushToken[test-notification-device]'


@override_settings(
    SUBSCRIPTION_PUSH_ENABLED=True,
    SUBSCRIPTION_PUSH_URL='noirl://subscription',
    SUBSCRIPTION_PUSH_SENDER='subscriptions.tests_notifications.fake_send',
    SUBSCRIPTION_PUSH_RECEIPTS='subscriptions.tests_notifications.fake_receipts',
)
class SubscriptionNotificationTests(TestCase):
    def setUp(self):
        # Adjust this fixture if the actual custom User model has other required fields.
        User = get_user_model()
        fields = {
            User.USERNAME_FIELD: 'notice@example.com' if User.USERNAME_FIELD == 'email' else 'notice-user',
            'notification_token': TOKEN,
            'is_active': True,
        }
        if User.USERNAME_FIELD != 'email':
            fields['email'] = 'notice@example.com'
        if any(f.name == 'phone_number' for f in User._meta.get_fields()):
            fields['phone_number'] = '+2348000000000'
        self.user = User.objects.create_user(password='Test-only-password-123!', **fields)
        self.sub = Subscription.objects.create(
            user=self.user, stripe_customer_id='cus_test',
            stripe_subscription_id='sub_test',
        )

    def activate_trial(self, remaining=timedelta(days=7)):
        previous = snapshot_subscription(self.sub)
        self.sub.status = Subscription.Status.TRIALING
        self.sub.trial_start = timezone.now() - (timedelta(days=7) - remaining)
        self.sub.trial_end = timezone.now() + remaining
        self.sub.current_period_end = self.sub.trial_end
        self.sub.save()
        queue_subscription_changes(previous, self.sub)

    def paid_invoice(self, invoice_id='in_paid', **overrides):
        invoice = {
            'id': invoice_id, 'customer': 'cus_test', 'status': 'paid',
            'amount_paid': 499, 'amount_remaining': 0,
            'parent': {'subscription_details': {'subscription': 'sub_test'}},
        }
        invoice.update(overrides)
        return invoice

    def test_trial_start_once(self):
        self.activate_trial()
        queue_subscription_changes(snapshot_subscription(self.sub), self.sub)
        self.assertEqual(SubscriptionNotification.objects.filter(kind=TRIAL_STARTED).count(), 1)

    def test_payment_success_once_per_nonzero_invoice(self):
        self.activate_trial()
        self.assertFalse(queue_invoice_notice('invoice.paid', self.paid_invoice('in_zero', amount_paid=0), self.sub))
        invoice = self.paid_invoice()
        self.assertTrue(queue_invoice_notice('invoice.paid', invoice, self.sub))
        self.assertFalse(queue_invoice_notice('invoice.paid', invoice, self.sub))
        self.assertTrue(queue_invoice_notice('invoice.paid', self.paid_invoice('in_renewal'), self.sub))
        self.assertEqual(SubscriptionNotification.objects.filter(kind=PAYMENT_PAID).count(), 2)

    def test_unrelated_invoice_and_stale_failure_are_ignored(self):
        invoice = self.paid_invoice('in_other', parent={'subscription_details': {'subscription': 'sub_other'}})
        self.assertFalse(queue_invoice_notice('invoice.paid', invoice, self.sub))
        failure = self.paid_invoice('in_fail', status='open', amount_paid=0, amount_remaining=499)
        self.assertFalse(queue_invoice_notice('invoice.payment_failed', failure, self.sub,
                                             current_invoice=self.paid_invoice('in_fail')))
        self.assertTrue(queue_invoice_notice('invoice.payment_failed', failure, self.sub,
                                            current_invoice=failure))
        self.assertFalse(queue_invoice_notice('invoice.payment_action_required', failure, self.sub,
                                             current_invoice=failure))
        self.assertEqual(SubscriptionNotification.objects.filter(kind=PAYMENT_FAILED).count(), 1)

    def test_cancellation_and_actual_end(self):
        self.activate_trial()
        before = snapshot_subscription(self.sub)
        self.sub.cancel_at_period_end = True
        self.sub.save()
        queue_subscription_changes(before, self.sub)
        self.assertEqual(SubscriptionNotification.objects.filter(kind=CANCEL_SCHEDULED).count(), 1)
        self.assertTrue(self.sub.has_access)
        before = snapshot_subscription(self.sub)
        self.sub.status = Subscription.Status.CANCELED
        self.sub.save()
        queue_subscription_changes(before, self.sub)
        self.assertEqual(SubscriptionNotification.objects.filter(kind=SUBSCRIPTION_ENDED).count(), 1)
        self.assertFalse(self.sub.has_access)

    def test_reminders_are_once_per_stage_and_cycle(self):
        self.activate_trial(timedelta(hours=36))
        now = timezone.now()
        self.assertEqual(due_reminder(self.sub, now).kind, TRIAL_ENDING)
        self.assertTrue(queue_due_for_subscription(self.sub, now))
        self.assertFalse(queue_due_for_subscription(self.sub, now))
        final = now + timedelta(hours=13)
        self.assertEqual(due_reminder(self.sub, final).stage, 'final')
        self.assertTrue(queue_due_for_subscription(self.sub, final))
        self.assertFalse(queue_due_for_subscription(self.sub, final))
        self.assertEqual(SubscriptionNotification.objects.filter(kind=TRIAL_ENDING).count(), 2)

    def test_cancellation_reminder_precedes_renewal(self):
        self.activate_trial(timedelta(hours=20))
        self.sub.cancel_at_period_end = True
        self.sub.save()
        self.assertEqual(due_reminder(self.sub).kind, CANCEL_ENDING)
        self.sub.status = Subscription.Status.ACTIVE
        self.sub.cancel_at_period_end = False
        self.sub.current_period_end = timezone.now() + timedelta(days=2)
        self.sub.save()
        self.assertEqual(due_reminder(self.sub).kind, RENEWAL_UPCOMING)

    def test_scheduler_reconciles_only_new_due_stage(self):
        self.activate_trial(timedelta(hours=40))
        with patch('subscriptions.services.sync_locked', side_effect=lambda sub: sub) as sync:
            self.assertEqual(queue_due_reminders(), 1)
            self.assertEqual(queue_due_reminders(), 0)
            self.assertEqual(sync.call_count, 1)

    @patch('subscriptions.tests_notifications.fake_send', return_value={'status': 'ok', 'id': 'ticket_1'})
    def test_push_accepted_once_and_deep_link(self, send):
        self.activate_trial()
        self.assertEqual(dispatch_pending_notifications(), 1)
        self.assertEqual(dispatch_pending_notifications(), 0)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs['token'], TOKEN)
        self.assertEqual(send.call_args.kwargs['data']['url'], 'noirl://subscription')
        notice = SubscriptionNotification.objects.get(kind=TRIAL_STARTED)
        self.assertEqual(notice.state, SubscriptionNotification.State.ACCEPTED)
        self.assertEqual(notice.expo_ticket_id, 'ticket_1')
        self.assertNotEqual(notice.token_digest, TOKEN)

    @patch('subscriptions.tests_notifications.fake_send', return_value=None)
    def test_ambiguous_send_is_not_blindly_retried(self, send):
        self.activate_trial()
        self.assertEqual(dispatch_pending_notifications(), 0)
        self.assertEqual(dispatch_pending_notifications(), 0)
        send.assert_called_once()
        self.assertEqual(SubscriptionNotification.objects.get(kind=TRIAL_STARTED).state,
                         SubscriptionNotification.State.UNKNOWN)

    @patch('subscriptions.tests_notifications.fake_send', return_value={'status': 'ok', 'id': 'ticket_2'})
    @patch('subscriptions.tests_notifications.fake_receipts',
           return_value={'ticket_2': {'status': 'error', 'details': {'error': 'DeviceNotRegistered'}}})
    def test_receipt_does_not_delete_new_device_token(self, receipts, send):
        self.activate_trial()
        dispatch_pending_notifications()
        SubscriptionNotification.objects.update(sent_at=timezone.now() - timedelta(minutes=16))
        self.user.notification_token = 'ExpoPushToken[new-device]'
        self.user.save(update_fields=['notification_token'])
        self.assertEqual(process_push_receipts(), 1)
        self.user.refresh_from_db()
        self.assertEqual(self.user.notification_token, 'ExpoPushToken[new-device]')

    @patch('subscriptions.tests_notifications.fake_send',
           return_value={'status': 'error', 'details': {'error': 'DeviceNotRegistered'}})
    def test_invalid_device_token_cleared_when_unchanged(self, send):
        self.activate_trial()
        dispatch_pending_notifications()
        self.user.refresh_from_db()
        self.assertIsNone(self.user.notification_token)

    @patch('subscriptions.webhooks.sync_locked', side_effect=lambda sub: sub)
    def test_webhook_replay_does_not_queue_duplicate(self, sync):
        self.activate_trial()
        event = {'id': 'evt_paid_1', 'type': 'invoice.paid',
                 'data': {'object': self.paid_invoice()}}
        self.assertEqual(process_event(event), 'processed')
        self.assertEqual(process_event(event), 'duplicate')
        self.assertEqual(SubscriptionNotification.objects.filter(kind=PAYMENT_PAID).count(), 1)


def fake_send(**kwargs):
    raise AssertionError('Mock the Expo sender in this test')


def fake_receipts(ticket_ids):
    raise AssertionError('Mock Expo receipt checks in this test')
