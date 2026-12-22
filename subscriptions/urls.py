from django.urls import path

from .views import (
    SubscriptionStatusView, CreateCheckoutSessionView, CreateSubscriptionLinkView,
    ExchangeSubscriptionTokenView, CreateBillingPortalView, CancelSubscriptionView,
    ResumeSubscriptionView, PaymentMethodsView,
)
from .webhooks import StripeWebhookView

app_name = 'subscriptions'

urlpatterns = [
    path('status/', SubscriptionStatusView.as_view(), name='status'),
    path('create-checkout/', CreateCheckoutSessionView.as_view(), name='create-checkout'),
    path('create-link/', CreateSubscriptionLinkView.as_view(), name='create-link'),
    path('exchange-token/', ExchangeSubscriptionTokenView.as_view(), name='exchange-token'),
    path('portal/', CreateBillingPortalView.as_view(), name='portal'),
    path('cancel/', CancelSubscriptionView.as_view(), name='cancel'),
    path('resume/', ResumeSubscriptionView.as_view(), name='resume'),
    path('payment-methods/', PaymentMethodsView.as_view(), name='payment-methods'),
    path('webhook/', StripeWebhookView.as_view(), name='webhook'),
]
