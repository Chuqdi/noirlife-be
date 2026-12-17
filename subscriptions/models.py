
from django.conf import settings
from django.db import models
from django.utils import timezone


class Subscription(models.Model):
    class Status(models.TextChoices):
        INACTIVE = 'inactive', 'Inactive'
        TRIALING = 'trialing', 'Trialing'
        ACTIVE = 'active', 'Active'
        PAST_DUE = 'past_due', 'Past due'
        CANCELED = 'canceled', 'Canceled'
        UNPAID = 'unpaid', 'Unpaid'
        INCOMPLETE = 'incomplete', 'Incomplete'
        INCOMPLETE_EXPIRED = 'incomplete_expired', 'Incomplete expired'
        PAUSED = 'paused', 'Paused'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='subscription',
    )
    stripe_customer_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    stripe_subscription_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.INACTIVE)
    trial_start = models.DateTimeField(null=True, blank=True)
    trial_end = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end = models.BooleanField(default=False)
    cancel_at = models.DateTimeField(null=True, blank=True)
    has_used_trial = models.BooleanField(default=False)
    checkout_session_id = models.CharField(max_length=255, null=True, blank=True)
    checkout_attempt_id = models.UUIDField(null=True, blank=True, editable=False)
    checkout_attempt_started_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def has_access(self):
        now = timezone.now()
        if self.cancel_at and self.cancel_at <= now:
            return False
        if self.status == self.Status.TRIALING:
            return bool(self.trial_end and self.trial_end > now)
        if self.status == self.Status.ACTIVE:
            return bool(self.current_period_end and self.current_period_end > now)
        return False

    def __str__(self):
        return f'{self.user_id} - {self.status}'


class SubscriptionLink(models.Model):
    class Purpose(models.TextChoices):
        CHECKOUT = 'checkout', 'Checkout'
        PORTAL = 'portal', 'Billing portal'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    token_hash = models.CharField(max_length=64, unique=True)
    purpose = models.CharField(max_length=12, choices=Purpose.choices)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class StripeWebhookEvent(models.Model):
    event_id = models.CharField(max_length=255, primary_key=True)
    event_type = models.CharField(max_length=100)
    processed_at = models.DateTimeField(auto_now_add=True)
