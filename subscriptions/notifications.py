"""Subscription push notifications; queue in DB transactions, send in a worker.

No Expo network calls inside Stripe webhook or subscription database transactions.
The existing utils.expo_notifications.py module is used through configurable imports.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from hmac import compare_digest

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.module_loading import import_string

from .models import Subscription, SubscriptionNotification

logger = logging.getLogger(__name__)

TRIAL_STARTED = 'trial_started'
PAYMENT_PAID = 'payment_paid'
PAYMENT_FAILED = 'payment_failed'
CANCEL_SCHEDULED = 'cancel_scheduled'
SUBSCRIPTION_ENDED = 'subscription_ended'
TRIAL_ENDING = 'trial_ending'
CANCEL_ENDING = 'cancel_ending'
RENEWAL_UPCOMING = 'renewal_upcoming'
REMINDER_KINDS = {TRIAL_ENDING, CANCEL_ENDING, RENEWAL_UPCOMING}


@dataclass(frozen=True)
class SubscriptionSnapshot:
    status: str
    stripe_id: str | None
    cancellation_scheduled: bool
    end_at: datetime | None


@dataclass(frozen=True)
class Reminder:
    kind: str
    stage: str
    end_at: datetime
    title: str
    body: str


def enabled():
    return getattr(settings, 'SUBSCRIPTION_PUSH_ENABLED', True)


def cancellation_scheduled(sub):
    return bool(sub.cancel_at_period_end or sub.cancel_at)


def access_end(sub):
    return sub.cancel_at or (
        sub.trial_end if sub.status == Subscription.Status.TRIALING
        else sub.current_period_end
    )


def snapshot_subscription(sub):
    return SubscriptionSnapshot(
        status=sub.status,
        stripe_id=sub.stripe_subscription_id,
        cancellation_scheduled=cancellation_scheduled(sub),
        end_at=access_end(sub),
    )


def stamp(value):
    return value.isoformat() if value else 'none'


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def notice_key(sub, kind, reference):
    # Include user-local subscription row and remote subscription identity.
    return digest(f'{sub.pk}|{sub.stripe_subscription_id or ""}|{kind}|{reference}')


def queue_notice(sub, kind, reference, title, body, *, reference_at=None,
                 expires_at=None, source_ref=''):
    if not enabled():
        return False
    _, created = SubscriptionNotification.objects.get_or_create(
        dedupe_key=notice_key(sub, kind, reference),
        defaults={
            'subscription': sub,
            'kind': kind,
            'stripe_subscription_id': sub.stripe_subscription_id or '',
            'source_ref': source_ref,
            'reference_at': reference_at,
            'title': title,
            'body': body,
            'expires_at': expires_at or (timezone.now() + timedelta(hours=24)),
        },
    )
    return created


def queue_subscription_changes(previous, sub):
    """Called in apply_remote after the verified state is saved with its row lock."""
    if not enabled() or not sub.stripe_subscription_id:
        return

    changed_subscription = previous.stripe_id != sub.stripe_subscription_id
    if (
        sub.status == Subscription.Status.TRIALING
        and sub.has_access
        and (changed_subscription or previous.status != Subscription.Status.TRIALING)
    ):
        queue_notice(
            sub, TRIAL_STARTED, stamp(sub.trial_start),
            'Your free trial has started',
            'Welcome to Noir Premium! Enjoy your free trial and manage your subscription anytime.',
            reference_at=sub.trial_start,
        )

    # A period-end cancellation turns off renewal; it does not end access now.
    if (
        sub.status in (Subscription.Status.TRIALING, Subscription.Status.ACTIVE)
        and sub.has_access
        and cancellation_scheduled(sub)
        and (changed_subscription or not previous.cancellation_scheduled
             or previous.end_at != access_end(sub))
    ):
        end_at = access_end(sub)
        queue_notice(
            sub, CANCEL_SCHEDULED, stamp(end_at),
            'Subscription cancellation scheduled',
            'Your Premium access remains available until the end of your current period. '
            'Automatic renewal is turned off.',
            reference_at=end_at,
            expires_at=min(end_at, timezone.now() + timedelta(hours=24)) if end_at else None,
        )

    if (
        sub.status == Subscription.Status.CANCELED
        and (changed_subscription or previous.status != Subscription.Status.CANCELED)
        # Avoid a misleading first-time notice for an old canceled subscription
        # imported when an account was never locally observed.
        and (previous.stripe_id == sub.stripe_subscription_id or
             previous.status in (Subscription.Status.TRIALING, Subscription.Status.ACTIVE,
                                 Subscription.Status.PAST_DUE, Subscription.Status.UNPAID))
    ):
        queue_notice(
            sub, SUBSCRIPTION_ENDED, 'ended',
            'Your subscription has ended',
            'Your Noir Premium membership has ended. Visit your subscription screen to subscribe again.',
        )


def stripe_object_id(value):
    return value.get('id') if isinstance(value, dict) else value


def invoice_subscription_id(invoice):
    # Stripe moved the subscription reference on recent invoice API versions.
    legacy = stripe_object_id(invoice.get('subscription'))
    parent = invoice.get('parent') or {}
    details = parent.get('subscription_details') or {}
    return legacy or stripe_object_id(details.get('subscription'))


def queue_invoice_notice(event_type, invoice, sub, *, current_invoice=None):
    """Only queue an invoice related to the selected, configured Noir plan.

    For failures, webhook processing retrieves the latest invoice first to
    avoid a stale failure notification after the invoice was already paid.
    """
    if not enabled():
        return False
    invoice_id = invoice.get('id')
    remote_id = invoice_subscription_id(invoice)
    if not invoice_id or not remote_id or remote_id != sub.stripe_subscription_id:
        return False
    if stripe_object_id(invoice.get('customer')) != sub.stripe_customer_id:
        return False

    if event_type == 'invoice.paid':
        # The zero-dollar invoice produced when a trial begins is not a charge.
        if invoice.get('status') != 'paid' or (invoice.get('amount_paid') or 0) <= 0:
            return False
        return queue_notice(
            sub, PAYMENT_PAID, invoice_id,
            'Subscription payment successful',
            'Your Noir Premium subscription payment was successful. View your membership details in the app.',
            source_ref=invoice_id,
        )

    if event_type in {'invoice.payment_failed', 'invoice.payment_action_required'}:
        if current_invoice is None:
            return False
        if (
            current_invoice.get('id') != invoice_id
            or invoice_subscription_id(current_invoice) != remote_id
            or stripe_object_id(current_invoice.get('customer')) != sub.stripe_customer_id
            or current_invoice.get('status') != 'open'
            or (current_invoice.get('amount_remaining') or 0) <= 0
        ):
            return False
        # Distinct Stripe retry/action-required events for the same invoice
        # produce just one failure notice, not one notification per retry.
        return queue_notice(
            sub, PAYMENT_FAILED, invoice_id,
            'Your subscription payment needs attention',
            'We could not complete your subscription payment. Open Noir to review your billing details.',
            source_ref=invoice_id,
        )
    return False


def due_reminder(sub, now=None):
    """Pure eligibility rules. The more urgent reminder takes priority."""
    now = now or timezone.now()
    if not sub.stripe_subscription_id or not sub.has_access:
        return None
    end_at = access_end(sub)
    if not end_at:
        return None
    left = end_at - now
    if left <= timedelta(0):
        return None

    if cancellation_scheduled(sub):
        if left <= timedelta(days=2):
            final = left <= timedelta(days=1)
            window = '24' if final else '48'
            return Reminder(CANCEL_ENDING, 'final' if final else 'early', end_at,
                            'Your Premium access ends soon',
                            f'Your cancelled subscription ends within {window} hours. Open Noir to manage it.')
        return None

    if sub.status == Subscription.Status.TRIALING:
        if left <= timedelta(days=2):
            final = left <= timedelta(days=1)
            window = '24' if final else '48'
            return Reminder(TRIAL_ENDING, 'final' if final else 'early', end_at,
                            'Your free trial ends soon',
                            f'Your free trial ends within {window} hours. Your subscription is set to renew '
                            'automatically unless cancelled before it ends.')
        return None

    if sub.status == Subscription.Status.ACTIVE and left <= timedelta(days=3):
        return Reminder(RENEWAL_UPCOMING, 'upcoming', end_at,
                        'Upcoming subscription renewal',
                        'Your Noir Premium subscription is scheduled to renew within 3 days.')
    return None


def reminder_reference(reminder):
    return f'{stamp(reminder.end_at)}:{reminder.stage}'


def queue_due_for_subscription(sub, now=None):
    notice = due_reminder(sub, now)
    if not notice:
        return False
    return queue_notice(
        sub, notice.kind, reminder_reference(notice), notice.title, notice.body,
        reference_at=notice.end_at, expires_at=notice.end_at,
    )


def queue_due_reminders():
    """Cron/Celery calls this. Reconcile only newly-due candidate cycles."""
    if not enabled():
        return 0
    from .services import sync_locked  # local import prevents circular imports

    now = timezone.now()
    end = now + timedelta(days=3)
    dates = (
        Q(trial_end__gt=now, trial_end__lte=end)
        | Q(current_period_end__gt=now, current_period_end__lte=end)
        | Q(cancel_at__gt=now, cancel_at__lte=end)
    )
    ids = (Subscription.objects.filter(dates, user__is_active=True,
                status__in=[Subscription.Status.TRIALING, Subscription.Status.ACTIVE])
           .exclude(stripe_subscription_id__isnull=True)
           .exclude(user__notification_token__isnull=True)
           .exclude(user__notification_token='')
           .values_list('pk', flat=True))
    count = 0
    for pk in ids.iterator(chunk_size=500):
        try:
            with transaction.atomic():
                sub = Subscription.objects.select_for_update().get(pk=pk)
                notice = due_reminder(sub, timezone.now())
                if not notice:
                    continue
                key = notice_key(sub, notice.kind, reminder_reference(notice))
                if SubscriptionNotification.objects.filter(dedupe_key=key).exists():
                    continue
                # Webhook outages must not turn stale local status into a false reminder.
                sub = sync_locked(sub)
                count += int(queue_due_for_subscription(sub))
        except Exception:
            logger.exception('Could not reconcile subscription reminder for row %s', pk)
    return count


def is_valid_token(token):
    return isinstance(token, str) and bool(
        re.fullmatch(r'(?:ExponentPushToken|ExpoPushToken)\[[^\[\]\s]+\]', token)
    )


def current_notice_is_relevant(record, sub, now):
    if record.expires_at <= now:
        return False
    if record.stripe_subscription_id != (sub.stripe_subscription_id or ''):
        return False
    if record.kind in REMINDER_KINDS:
        reminder = due_reminder(sub, now)
        return bool(reminder and reminder.kind == record.kind
                    and reminder.end_at == record.reference_at
                    and record.dedupe_key == notice_key(
                        sub, reminder.kind, reminder_reference(reminder)))
    if record.kind == TRIAL_STARTED:
        return sub.status == Subscription.Status.TRIALING and sub.has_access
    if record.kind == CANCEL_SCHEDULED:
        return cancellation_scheduled(sub) and sub.has_access and access_end(sub) == record.reference_at
    if record.kind == SUBSCRIPTION_ENDED:
        return sub.status == Subscription.Status.CANCELED
    if record.kind == PAYMENT_FAILED:
        return not SubscriptionNotification.objects.filter(
            subscription=sub, stripe_subscription_id=record.stripe_subscription_id,
            kind=PAYMENT_PAID, source_ref=record.source_ref,
        ).exists()
    return True


def disable_token(user_id, token_hash):
    """Do not clear a newly-registered device token because an older token failed."""
    user = get_user_model().objects.filter(pk=user_id).values('notification_token').first()
    token = (user or {}).get('notification_token')
    if is_valid_token(token) and token_hash and compare_digest(digest(token), token_hash):
        get_user_model().objects.filter(pk=user_id, notification_token=token).update(notification_token=None)


def claim_pending(pk):
    """Claim atomically, then release the row lock before calling Expo."""
    with transaction.atomic():
        record = SubscriptionNotification.objects.select_for_update().filter(
            pk=pk, state=SubscriptionNotification.State.PENDING,
        ).first()
        if not record:
            return None
        sub = Subscription.objects.select_related('user').get(pk=record.subscription_id)
        now = timezone.now()
        token = sub.user.notification_token
        if not sub.user.is_active or not is_valid_token(token):
            record.state = SubscriptionNotification.State.SKIPPED
            record.last_error = 'No registered push device'
        elif not current_notice_is_relevant(record, sub, now):
            record.state = SubscriptionNotification.State.SKIPPED
            record.last_error = 'Notice no longer relevant'
        else:
            record.state = SubscriptionNotification.State.SENDING
            record.claimed_at = now
            record.token_digest = digest(token)
            record.save(update_fields=['state', 'claimed_at', 'token_digest'])
            return record, token, sub.user_id
        record.save(update_fields=['state', 'last_error'])
    return None


def finish_send(record, *, state, error='', ticket_id=''):
    SubscriptionNotification.objects.filter(
        pk=record.pk, state=SubscriptionNotification.State.SENDING,
    ).update(state=state, last_error=error, expo_ticket_id=ticket_id, sent_at=timezone.now())


def dispatch_pending_notifications(limit=200):
    """At-most-one send attempt; don't retry ambiguous HTTP timeouts blindly."""
    if not enabled():
        return 0
    send = import_string(getattr(settings, 'SUBSCRIPTION_PUSH_SENDER',
                                 'utils.expo_notifications.send_push_notification'))
    url = getattr(settings, 'SUBSCRIPTION_PUSH_URL', 'noirl://subscription')
    # A worker crash after claiming may have already sent the push. Record
    # uncertainty instead of blindly resending and risking duplicate notices.
    SubscriptionNotification.objects.filter(
        state=SubscriptionNotification.State.SENDING,
        claimed_at__lt=timezone.now() - timedelta(minutes=15),
    ).update(state=SubscriptionNotification.State.UNKNOWN, last_error='Interrupted send')

    ids = list(SubscriptionNotification.objects.filter(
        state=SubscriptionNotification.State.PENDING,
    ).values_list('pk', flat=True)[:limit])
    accepted = 0
    for pk in ids:
        claim = claim_pending(pk)
        if claim is None:
            continue
        record, token, user_id = claim
        try:
            kwargs = {
                'token': token, 'title': record.title, 'body': record.body,
                'data': {
                    'url': url,
                    'type': 'subscription',
                    'event': record.kind,
                    'notification_id': str(record.pk),
                },
            }
            channel = getattr(settings, 'SUBSCRIPTION_PUSH_CHANNEL_ID', None)
            if channel:
                kwargs['channel_id'] = channel
            ticket = send(**kwargs)
        except Exception:
            # Never let messaging failures disrupt subscription entitlements.
            logger.error('Expo push send threw an exception for notice %s', record.pk)
            finish_send(record, state=SubscriptionNotification.State.UNKNOWN, error='Send result unknown')
            continue

        if not isinstance(ticket, dict):
            finish_send(record, state=SubscriptionNotification.State.UNKNOWN, error='No Expo ticket')
        elif ticket.get('status') == 'ok' and isinstance(ticket.get('id'), str) and ticket['id']:
            finish_send(record, state=SubscriptionNotification.State.ACCEPTED, ticket_id=ticket['id'])
            accepted += 1
        elif ticket.get('status') == 'error':
            code = str((ticket.get('details') or {}).get('error') or 'ExpoTicketError')[:120]
            finish_send(record, state=SubscriptionNotification.State.FAILED, error=code)
            if code == 'DeviceNotRegistered':
                disable_token(user_id, record.token_digest)
        else:
            finish_send(record, state=SubscriptionNotification.State.UNKNOWN, error='Unexpected Expo ticket')
    return accepted


def process_push_receipts(limit=500):
    if not enabled():
        return 0
    now = timezone.now()
    # Expo clears receipts after 24h. Missing receipts are not proof of delivery.
    SubscriptionNotification.objects.filter(
        state=SubscriptionNotification.State.ACCEPTED,
        sent_at__lt=now - timedelta(hours=24),
    ).update(state=SubscriptionNotification.State.UNKNOWN, last_error='Receipt unavailable after 24h')
    outstanding = list(SubscriptionNotification.objects.filter(
        state=SubscriptionNotification.State.ACCEPTED,
        sent_at__lte=now - timedelta(minutes=15),
    ).exclude(expo_ticket_id='').select_related('subscription')
        .order_by('receipt_checked_at', 'sent_at')[:limit])
    if not outstanding:
        return 0
    fetch_receipts = import_string(getattr(settings, 'SUBSCRIPTION_PUSH_RECEIPTS',
                                          'utils.expo_notifications.check_push_receipts'))
    try:
        receipts = fetch_receipts([n.expo_ticket_id for n in outstanding])
    except Exception:
        logger.error('Expo receipt lookup failed')
        return 0
    if not isinstance(receipts, dict):
        return 0

    processed = 0
    for record in outstanding:
        receipt = receipts.get(record.expo_ticket_id)
        changes = {'receipt_checked_at': now}
        if isinstance(receipt, dict):
            if receipt.get('status') == 'ok':
                changes['state'] = SubscriptionNotification.State.RECEIPT_OK
                processed += 1
            elif receipt.get('status') == 'error':
                code = str((receipt.get('details') or {}).get('error') or 'ExpoReceiptError')[:120]
                changes.update(state=SubscriptionNotification.State.FAILED, last_error=code)
                if code == 'DeviceNotRegistered':
                    disable_token(record.subscription.user_id, record.token_digest)
                processed += 1
        SubscriptionNotification.objects.filter(
            pk=record.pk, state=SubscriptionNotification.State.ACCEPTED,
        ).update(**changes)
    return processed


def run_subscription_notifications():
    """Run every minute (or every five minutes) via cron or Celery Beat."""
    return {
        'reminders_queued': queue_due_reminders(),
        'accepted_by_expo': dispatch_pending_notifications(),
        'receipts_processed': process_push_receipts(),
    }
