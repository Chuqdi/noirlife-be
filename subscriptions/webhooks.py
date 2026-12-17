import logging

import stripe
from django.conf import settings
from django.db import transaction
from rest_framework import status
from rest_framework.permissions import AllowAny

from utils.response_generator import ResponseGenerator

from .models import StripeWebhookEvent, Subscription
from .services import as_dict, stripe_id, sync_locked
from .views import SubscriptionAPIView

logger = logging.getLogger(__name__)

EVENTS = {
    'checkout.session.completed',
    'customer.subscription.created',
    'customer.subscription.updated',
    'customer.subscription.deleted',
    'customer.subscription.paused',
    'customer.subscription.resumed',
    'customer.subscription.trial_will_end',
    'invoice.paid',
    'invoice.payment_failed',
    'invoice.payment_action_required',
}


@transaction.atomic
def process_event(event):
    if event['type'] not in EVENTS:
        return 'ignored'
    # This record rolls back if reconciliation fails, so Stripe can retry.
    _, created = StripeWebhookEvent.objects.get_or_create(
        event_id=event['id'], defaults={'event_type': event['type']},
    )
    if not created:
        return 'duplicate'

    obj = event['data']['object']
    customer_id = stripe_id(obj.get('customer'))
    if not customer_id:
        return 'ignored'
    sub = Subscription.objects.select_for_update().filter(stripe_customer_id=customer_id).first()
    if not sub:
        # Other Stripe products/customers may share the webhook endpoint.
        return 'ignored'

    # Fetch current subscription state under the same row lock used by API calls.
    # An older Stripe event cannot directly overwrite the current status.
    sync_locked(sub)
    return 'processed'


class StripeWebhookView(SubscriptionAPIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        signature = request.headers.get('Stripe-Signature')
        if not signature:
            return ResponseGenerator.response(None, 'Missing Stripe signature.', status.HTTP_400_BAD_REQUEST)
        try:
            event = stripe.Webhook.construct_event(
                payload=request.body, sig_header=signature,
                secret=settings.STRIPE_WEBHOOK_SECRET,
            )
        except (ValueError, stripe.SignatureVerificationError):
            return ResponseGenerator.response(None, 'Invalid Stripe webhook.', status.HTTP_400_BAD_REQUEST)

        try:
            result = process_event(as_dict(event))
        except Exception:
            # No false acknowledgement. Stripe should retry failed processing.
            logger.exception('Unable to process Stripe webhook')
            return ResponseGenerator.response(None, 'Webhook processing failed.', status.HTTP_500_INTERNAL_SERVER_ERROR)
        return ResponseGenerator.response({'result': result}, 'Webhook received.', status.HTTP_200_OK)
