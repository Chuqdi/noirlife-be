from django.urls import path
from .webhooks import whatsapp_webhook

app_name = "whatsapp_notifications"

urlpatterns = [
    path("webhook/", whatsapp_webhook, name="webhook"),
]
