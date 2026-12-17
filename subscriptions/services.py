import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone as utc_timezone

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import Subscription, SubscriptionLink

logger = logging.getLogger(__name__)
stripe.api_key = settings.STRIPE_SECRET_KEY

# Treat all non-terminal states as blocking a new checkout. Users with
# payment problems should recover their existing subscription in the portal.
TERMINAL = {'canceled', 'incomplete_expired'}


class BillingError(APIException):
    status_code = 409
    default_code = 'billing_error'

    def __init__(self, message, status_code=409):
        self.status_code = status_code
        super().__init__(message)


def as_dict(obj):
    if isinstance(obj, dict):
        return obj
    # Stripe Python 17 replaced to_dict_recursive() with to_dict().
    if hasattr(obj, 'to_dict'):
        return obj.to_dict()
    return obj.to_dict_recursive()


def stripe_id(value):
    return value.get('id') if isinstance(value, dict) else value


def from_timestamp(value):
    return datetime.fromtimestamp(value, tz=utc_timezone.utc) if value else None


def get_subscription(user):
    return Subscription.objects.get_or_create(user=user)[0]


def locked_subscription(user):
    sub = get_subscription(user)
    return Subscription.objects.select_for_update().get(pk=sub.pk)


def plan_items(remote):
    return [item for item in remote.get('items', {}).get('data', [])
            if stripe_id(item.get('price')) == settings.STRIPE_PRICE_ID]


def apply_remote(sub, remote):
    """Caller holds the subscription row lock; only our price is entitled."""
    items = plan_items(remote)
    if not items or stripe_id(remote.get('customer')) != sub.stripe_customer_id:
        raise BillingError('Subscription does not match the configured plan.', 409)

    # Recent Stripe versions put billing periods on subscription items;
    # use the legacy field as a fallback for older API versions.
    periods = [item.get('current_period_end') for item in items
               if item.get('current_period_end')]
    period_end = min(periods) if periods else remote.get('current_period_end')

    sub.stripe_subscription_id = remote['id']
    sub.status = remote['status']
    sub.trial_start = from_timestamp(remote.get('trial_start'))
    sub.trial_end = from_timestamp(remote.get('trial_end'))
    sub.current_period_end = from_timestamp(period_end)
    sub.cancel_at_period_end = bool(remote.get('cancel_at_period_end'))
    sub.cancel_at = from_timestamp(remote.get('cancel_at'))
    sub.has_used_trial = sub.has_used_trial or bool(remote.get('trial_start'))
    sub.save()
    return sub


def sync_locked(sub):
    """Reconcile from Stripe's current state, not an old webhook payload."""
    if not sub.stripe_customer_id:
        return sub

    remote_subs = stripe.Subscription.list(
        customer=sub.stripe_customer_id, status='all', limit=100,
    ).auto_paging_iter()
    matching = []
    for item in remote_subs:
        remote = as_dict(item)
        if plan_items(remote):
            matching.append(remote)

    if not matching:
        sub.status = Subscription.Status.INACTIVE
        sub.stripe_subscription_id = None
        sub.trial_start = sub.trial_end = sub.current_period_end = sub.cancel_at = None
        sub.cancel_at_period_end = False
        sub.save()
        return sub

    if any(remote.get('trial_start') for remote in matching):
        sub.has_used_trial = True

    live = [remote for remote in matching if remote['status'] not in TERMINAL]
    if len(live) > 1:
        logger.error('Multiple non-terminal subscriptions for local user %s', sub.user_id)

    # Prefer an entitled subscription if older accidental duplicates exist.
    priority = {'active': 5, 'trialing': 4, 'past_due': 3, 'unpaid': 2,
                'paused': 1, 'incomplete': 0}
    chosen = max(live or matching, key=lambda remote: (
        priority.get(remote['status'], -1), remote.get('created', 0), remote['id'],
    ))
    return apply_remote(sub, chosen)


@transaction.atomic
def refresh_subscription(user):
    return sync_locked(locked_subscription(user))


@transaction.atomic
def ensure_customer(user):
    sub = locked_subscription(user)
    if not sub.stripe_customer_id:
        customer = stripe.Customer.create(
            email=user.email or None,
            metadata={'user_id': str(user.pk)},
            idempotency_key=f'premium-customer-{user.pk}',
        )
        sub.stripe_customer_id = customer.id
        sub.save(update_fields=['stripe_customer_id', 'updated_at'])
    return sub


def checkout_conflict(sub):
    return sub.stripe_subscription_id and sub.status not in TERMINAL


def inspect_checkout(sub):
    """Return a reusable open session, or clear a definitively finished one."""
    if not sub.checkout_session_id:
        return None
    session = as_dict(stripe.checkout.Session.retrieve(sub.checkout_session_id))
    if stripe_id(session.get('customer')) != sub.stripe_customer_id:
        raise BillingError('Checkout customer mismatch.')
    if session['status'] == 'open' and session.get('url'):
        return session
    if session['status'] == 'complete':
        # The completed session must have a subscription which is truly terminal
        # before a new session is allowed. Do not trust a browser redirect.
        remote_id = stripe_id(session.get('subscription'))
        if not remote_id:
            raise BillingError('Checkout is being confirmed. Please try again shortly.')
        remote = as_dict(stripe.Subscription.retrieve(remote_id))
        if remote['status'] not in TERMINAL:
            raise BillingError('You already have a subscription. Manage it instead.')
    elif session['status'] != 'expired':
        raise BillingError('Checkout is being confirmed. Please try again shortly.')
    sub.checkout_session_id = None
    sub.checkout_attempt_id = None
    sub.checkout_attempt_started_at = None
    sub.save()
    return None


def find_open_checkout(sub):
    """Recover a session created by a previous request with an ambiguous result."""
    sessions = stripe.checkout.Session.list(
        customer=sub.stripe_customer_id, status='open', limit=100,
    ).auto_paging_iter()
    for item in sessions:
        session = as_dict(item)
        if (session.get('mode') == 'subscription' and session.get('url')
                and session.get('metadata', {}).get('app_plan') == 'premium'):
            sub.checkout_session_id = session['id']
            sub.save(update_fields=['checkout_session_id', 'updated_at'])
            return session
    return None


@transaction.atomic
def prepare_checkout(user):
    sub = sync_locked(locked_subscription(user))
    if checkout_conflict(sub):
        return {'conflict': True}
    existing = inspect_checkout(sub) or find_open_checkout(sub)
    if existing:
        return {'session': existing}
    if (not sub.checkout_attempt_id or not sub.checkout_attempt_started_at
            or sub.checkout_attempt_started_at <= timezone.now() - timedelta(hours=24)):
        sub.checkout_attempt_id = uuid.uuid4()
        sub.checkout_attempt_started_at = timezone.now()
        sub.save(update_fields=['checkout_attempt_id', 'checkout_attempt_started_at', 'updated_at'])
    return {'attempt_id': sub.checkout_attempt_id}


@transaction.atomic
def create_prepared_checkout(user, attempt_id):
    sub = sync_locked(locked_subscription(user))
    if checkout_conflict(sub):
        return {'conflict': True}
    existing = inspect_checkout(sub) or find_open_checkout(sub)
    if existing:
        return {'session': existing}
    if sub.checkout_attempt_id != attempt_id:
        raise BillingError('Checkout changed. Please retry.')

    subscription_data = {'metadata': {'user_id': str(user.pk), 'app_plan': 'premium'}}
    if not sub.has_used_trial:
        subscription_data.update(
            trial_period_days=7,
            trial_settings={'end_behavior': {'missing_payment_method': 'cancel'}},
        )
    base = settings.FRONTEND_URL.rstrip('/')
    remote = stripe.checkout.Session.create(
        customer=sub.stripe_customer_id,
        mode='subscription',
        payment_method_types=['card'],
        payment_method_collection='always',
        line_items=[{'price': settings.STRIPE_PRICE_ID, 'quantity': 1}],
        subscription_data=subscription_data,
        metadata={'user_id': str(user.pk), 'app_plan': 'premium'},
        client_reference_id=str(user.pk),
        success_url=f'{base}/subscription/success?session_id={{CHECKOUT_SESSION_ID}}',
        cancel_url=f'{base}/subscription',
        idempotency_key=f'premium-checkout-{attempt_id}',
    )
    session = as_dict(remote)
    sub.checkout_session_id = session['id']
    sub.save(update_fields=['checkout_session_id', 'updated_at'])
    return {'session': session}


def create_checkout(user):
    ensure_customer(user)
    # Commit attempt ID before Stripe creation so a timeout cannot cause a
    # brand-new idempotency key on immediate retry.
    result = prepare_checkout(user)
    if 'attempt_id' in result:
        result = create_prepared_checkout(user, result['attempt_id'])
    if result.get('conflict'):
        raise BillingError('You already have a subscription. Manage it instead.')
    session = result['session']
    return {'url': session['url'], 'session_id': session['id']}


def create_portal(user):
    sub = get_subscription(user)
    if not sub.stripe_customer_id:
        raise BillingError('No billing profile found.', 404)
    session = stripe.billing_portal.Session.create(
        customer=sub.stripe_customer_id,
        return_url=f"{settings.FRONTEND_URL.rstrip('/')}/subscription/manage",
    )
    return {'url': session.url}


@transaction.atomic
def change_cancellation(user, cancel):
    sub = sync_locked(locked_subscription(user))
    if not sub.stripe_subscription_id or sub.status in TERMINAL or sub.status == 'inactive':
        raise BillingError('No subscription is available to update.')
    if sub.status not in {'trialing', 'active', 'past_due', 'unpaid'}:
        raise BillingError('Manage this subscription in the billing portal.')
    changes = {'cancel_at_period_end': cancel}
    if not cancel and sub.cancel_at and not sub.cancel_at_period_end:
        changes = {'cancel_at': ''}
    if cancel and (sub.cancel_at_period_end or sub.cancel_at):
        return sub
    if not cancel and not (sub.cancel_at_period_end or sub.cancel_at):
        return sub
    remote = stripe.Subscription.modify(sub.stripe_subscription_id, **changes)
    return apply_remote(sub, as_dict(remote))


def token_digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def create_link(user, purpose):
    token = secrets.token_urlsafe(32)
    expires_at = timezone.now() + timedelta(minutes=5)
    SubscriptionLink.objects.create(
        user=user, purpose=purpose, token_hash=token_digest(token), expires_at=expires_at,
    )
    # Fragment stays out of HTTP request URLs and Referer headers. Next.js must
    # extract it client-side and POST it to exchange-token, then clear it.
    return {'url': f"{settings.FRONTEND_URL.rstrip('/')}/subscription#token={token}",
            'expires_at': expires_at, 'purpose': purpose}


@transaction.atomic
def consume_link(token):
    link = SubscriptionLink.objects.select_for_update().select_related('user').filter(
        token_hash=token_digest(token),
    ).first()
    now = timezone.now()
    if not link or link.used_at or link.expires_at <= now or not link.user.is_active:
        raise BillingError('This subscription link is invalid or expired.', 400)
    link.used_at = now
    link.save(update_fields=['used_at'])
    return link.user, link.purpose
