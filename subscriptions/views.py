import logging
import math

import stripe
from django.db import transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

# Change this import to match the location in your own project.
from utils.ResponseGenerator import ResponseGenerator

from .models import Subscription, SubscriptionLink
from .serializers import CreateSubscriptionLinkSerializer, ExchangeSubscriptionTokenSerializer
from .services import (
    change_cancellation, consume_link, create_checkout, create_link,
    create_portal, get_subscription, refresh_subscription, list_payment_methods,
)

logger = logging.getLogger(__name__)


def subscription_data(sub):
    now = timezone.now()
    days = 0
    if sub.status == Subscription.Status.TRIALING and sub.trial_end:
        days = max(0, math.ceil((sub.trial_end - now).total_seconds() / 86400))

    scheduled = bool(sub.cancel_at_period_end or sub.cancel_at)
    next_billing_date = None
    if not scheduled:
        if sub.status == Subscription.Status.TRIALING:
            next_billing_date = sub.trial_end
        elif sub.status == Subscription.Status.ACTIVE:
            next_billing_date = sub.current_period_end
    if next_billing_date and next_billing_date <= now:
        next_billing_date = None

    return {
        'status': sub.status,
        'has_access': sub.has_access,
        'has_used_trial': sub.has_used_trial,
        'trial_eligible': not sub.has_used_trial,
        'plan': {'name': 'Premium', 'amount': '4.99', 'currency': 'USD',
                 'interval': 'month', 'trial_days': 7},
        'trial_start': sub.trial_start,
        'trial_end': sub.trial_end,
        'days_remaining': days,
        'current_period_end': sub.current_period_end,
        'cancel_at_period_end': sub.cancel_at_period_end,
        'cancel_at': sub.cancel_at,
        'cancellation_scheduled': scheduled,
        'next_billing_date': next_billing_date,
        'has_billing_profile': bool(sub.stripe_customer_id),
    }


# Keep explicit service transactions independent even if the project uses
# DATABASES['default']['ATOMIC_REQUESTS'] = True.
@method_decorator(transaction.non_atomic_requests, name='dispatch')
class SubscriptionAPIView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'subscription'

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response

    def handle_exception(self, exc):
        if isinstance(exc, stripe.StripeError):
            logger.exception('Stripe API request failed')
            return ResponseGenerator.response(
                data=None, message='Billing service is temporarily unavailable. Please try again.',
                status=status.HTTP_502_BAD_GATEWAY,
            )
        # Preserve DRF authentication, validation and throttling status/headers.
        original = super().handle_exception(exc)
        detail = original.data
        if isinstance(detail, dict) and 'detail' in detail:
            message = str(detail['detail'])
            data = None
        else:
            message = 'Invalid request.'
            data = detail
        wrapped = ResponseGenerator.response(data=data, message=message, status=original.status_code)
        for name, value in original.items():
            wrapped[name] = value
        wrapped.exception = original.exception
        return wrapped


class SubscriptionStatusView(SubscriptionAPIView):
    def get(self, request):
        if request.query_params.get('refresh') == '1':
            subscription = refresh_subscription(request.user)
        else:
            subscription = get_subscription(request.user)
        return ResponseGenerator.response(
            data=subscription_data(subscription), message='Subscription status retrieved successfully.',
            status=status.HTTP_200_OK,
        )


class CreateCheckoutSessionView(SubscriptionAPIView):
    throttle_scope = 'subscription_action'

    def post(self, request):
        data = create_checkout(request.user)
        return ResponseGenerator.response(
            data=data, message='Checkout session created successfully.', status=status.HTTP_200_OK,
        )


class CreateSubscriptionLinkView(SubscriptionAPIView):
    throttle_scope = 'subscription_action'

    def post(self, request):
        serializer = CreateSubscriptionLinkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = create_link(request.user, serializer.validated_data['purpose'])
        return ResponseGenerator.response(
            data=data, message='Subscription link created successfully.', status=status.HTTP_201_CREATED,
        )


class ExchangeSubscriptionTokenView(SubscriptionAPIView):
    # Only the single-use handoff token authorizes this specific action.
    # This endpoint does not issue an account-wide JWT or log the user in.
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'subscription_exchange'

    def post(self, request):
        serializer = ExchangeSubscriptionTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user, purpose = consume_link(
            serializer.validated_data['token'], serializer.validated_data.get('email'),
        )
        if purpose == SubscriptionLink.Purpose.PORTAL:
            data = create_portal(user)
        else:
            data = create_checkout(user)
        data['purpose'] = purpose
        data['account_email'] = user.email
        return ResponseGenerator.response(
            data=data, message='Subscription link exchanged successfully.', status=status.HTTP_200_OK,
        )


class CreateBillingPortalView(SubscriptionAPIView):
    throttle_scope = 'subscription_action'

    def post(self, request):
        return ResponseGenerator.response(
            data=create_portal(request.user), message='Billing portal created successfully.',
            status=status.HTTP_200_OK,
        )


class CancelSubscriptionView(SubscriptionAPIView):
    throttle_scope = 'subscription_action'

    def post(self, request):
        subscription = change_cancellation(request.user, cancel=True)
        return ResponseGenerator.response(
            data=subscription_data(subscription), message='Subscription cancellation scheduled.',
            status=status.HTTP_200_OK,
        )


class ResumeSubscriptionView(SubscriptionAPIView):
    throttle_scope = 'subscription_action'

    def post(self, request):
        subscription = change_cancellation(request.user, cancel=False)
        return ResponseGenerator.response(
            data=subscription_data(subscription), message='Subscription renewal enabled.',
            status=status.HTTP_200_OK,
        )



class PaymentMethodsView(SubscriptionAPIView):
    def get(self, request):
        return ResponseGenerator.response(
            data=list_payment_methods(request.user),
            message='Payment methods retrieved successfully.',
            status=status.HTTP_200_OK,
        )
