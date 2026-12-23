import hashlib
import hmac
import json
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.test import TransactionTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .consent import record_consent, is_opted_in
from .models import WhatsAppDeliveryEvent, WhatsAppMessage
from .services import ConsentRequired, send_whatsapp_notification, send_safety_alert

PHONE = "+12025550123"
SENDER = "12345"
ACCOUNT = "67890"


def signed(body):
    return "sha256=" + hmac.new(
        settings.WHATSAPP_APP_SECRET.encode(), body, hashlib.sha256
    ).hexdigest()


def event_payload(*, statuses=None, messages=None, sender=SENDER, account=ACCOUNT):
    return {"object": "whatsapp_business_account", "entry": [
        {"id": account, "changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": sender},
            "statuses": statuses or [],
            "messages": messages or [],
        }}]}
    ]}


class WebhookTests(TestCase):
    def setUp(self):
        self.url = reverse("whatsapp_notifications:webhook")

    def post_event(self, payload):
        raw = json.dumps(payload).encode()
        return self.client.post(
            self.url, data=raw, content_type="application/json",
            HTTP_X_HUB_SIGNATURE_256=signed(raw),
        )

    def test_challenge_is_plain_text(self):
        response = self.client.get(self.url, {
            "hub.mode": "subscribe", "hub.verify_token": settings.WHATSAPP_VERIFY_TOKEN,
            "hub.challenge": "123456",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"123456")
        self.assertTrue(response["Content-Type"].startswith("text/plain"))

    def test_wrong_token_rejected(self):
        response = self.client.get(self.url, {
            "hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1",
        })
        self.assertEqual(response.status_code, 403)

    @override_settings(WHATSAPP_VERIFY_TOKEN="")
    def test_empty_token_rejected(self):
        self.assertEqual(self.client.get(self.url, {
            "hub.mode": "subscribe", "hub.challenge": "1",
        }).status_code, 403)

    def test_missing_or_bad_signature(self):
        raw = json.dumps(event_payload()).encode()
        for header in ({}, {"HTTP_X_HUB_SIGNATURE_256": "sha256=bad"}):
            self.assertEqual(self.client.post(self.url, data=raw, content_type="application/json", **header).status_code, 403)
        self.assertFalse(WhatsAppDeliveryEvent.objects.exists())

    @override_settings(WHATSAPP_APP_SECRET="")
    def test_empty_secret_rejected(self):
        self.assertEqual(self.client.post(self.url, data=b"{}", content_type="application/json",
                                          HTTP_X_HUB_SIGNATURE_256=signed(b"{}")).status_code, 403)

    def test_signed_invalid_json(self):
        raw = b"not json"
        self.assertEqual(self.client.post(self.url, data=raw, content_type="application/json",
                                          HTTP_X_HUB_SIGNATURE_256=signed(raw)).status_code, 400)

    def test_dedup_and_out_of_order_status(self):
        read = {"id": "wamid.1", "timestamp": "1700000003", "status": "read"}
        sent = {"id": "wamid.1", "timestamp": "1700000001", "status": "sent"}
        delivered = {"id": "wamid.1", "timestamp": "1700000002", "status": "delivered"}
        for event in (read, delivered, sent, read):
            self.assertEqual(self.post_event(event_payload(statuses=[event])).status_code, 200)
        self.assertEqual(WhatsAppDeliveryEvent.objects.count(), 3)
        # Events already recorded before send API response gets persisted.
        record = WhatsAppMessage.objects.create(
            event_key="example", phone_number=PHONE, template_name="hello_world", language="en_US",
            sender_id=SENDER, provider_id="wamid.1", submission_status="accepted",
        )
        self.assertEqual(record.delivery_status, "read")

    def test_failed_event(self):
        record = WhatsAppMessage.objects.create(
            event_key="failed", phone_number=PHONE, template_name="hello_world",
            language="en_US", sender_id=SENDER, provider_id="wamid.fail", submission_status="accepted",
        )
        self.assertEqual(self.post_event(event_payload(statuses=[{
            "id": "wamid.fail", "timestamp": "1700000000", "status": "failed",
            "errors": [{"code": 131026, "message": "not stored"}],
        }])).status_code, 200)
        self.assertEqual(record.delivery_status, "failed")
        self.assertEqual(WhatsAppDeliveryEvent.objects.get().error_codes, ["131026"])

    def test_wrong_account_or_sender_ignored(self):
        status = {"id": "wamid.xx", "timestamp": "1700000000", "status": "sent"}
        for kwargs in ({"account": "999"}, {"sender": "999"}):
            self.assertEqual(self.post_event(event_payload(statuses=[status], **kwargs)).status_code, 200)
        self.assertFalse(WhatsAppDeliveryEvent.objects.exists())

    def test_stop_revokes_consent(self):
        record_consent(PHONE, opted_in=True, source="test evidence")
        message = {"from": PHONE.lstrip("+"), "id": "wamid.stop", "type": "text",
                   "timestamp": str(int(timezone.now().timestamp())), "text": {"body": "STOP"}}
        for _ in range(2):
            self.assertEqual(self.post_event(event_payload(messages=[message])).status_code, 200)
        self.assertFalse(is_opted_in(PHONE))

    def test_old_stop_does_not_override_new_consent(self):
        record_consent(PHONE, opted_in=True, source="new consent evidence")
        message = {"from": PHONE.lstrip("+"), "type": "text",
                   "timestamp": "1600000000", "text": {"body": "STOP"}}
        self.assertEqual(self.post_event(event_payload(messages=[message])).status_code, 200)
        self.assertTrue(is_opted_in(PHONE))


class SenderTests(TransactionTestCase):
    def setUp(self):
        record_consent(PHONE, opted_in=True, source="test evidence")

    @patch("whatsapp_notifications.services.requests.post")
    def test_missing_consent_blocks_network(self, post):
        record_consent(PHONE, opted_in=False, source="revoked")
        with self.assertRaises(ConsentRequired):
            send_whatsapp_notification(PHONE, event_key="no-consent")
        post.assert_not_called()

    @patch("whatsapp_notifications.services.requests.post")
    def test_acceptance_not_delivery_duplicate_suppression(self, post):
        post.return_value = Mock(status_code=200)
        post.return_value.json.return_value = {"messages": [{"id": "wamid.2"}]}
        first = send_whatsapp_notification(PHONE, event_key="test")
        second = send_whatsapp_notification(PHONE, event_key="test")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.delivery_status, "accepted")
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["to"], PHONE.lstrip("+"))

    @patch("whatsapp_notifications.services.requests.post")
    def test_dynamic_safety_template(self, post):
        post.return_value = Mock(status_code=200)
        post.return_value.json.return_value = {"messages": [{"id": "wamid.3"}]}
        send_safety_alert(phone_number=PHONE, event_key="safety1",
                          contact_name="Sample Contact", user_name="Sample User",
                          user_phone_number="+12025550124")
        template = post.call_args.kwargs["json"]["template"]
        self.assertEqual(template["name"], "noirl_safety_alert")
        self.assertEqual([p["text"] for p in template["components"][0]["parameters"]],
                         ["Sample Contact", "Sample User", "+12025550124"])

    @patch("whatsapp_notifications.services.requests.post", side_effect=requests.Timeout)
    def test_timeout_is_uncertain_no_auto_retry(self, post):
        first = send_whatsapp_notification(PHONE, event_key="timeout")
        second = send_whatsapp_notification(PHONE, event_key="timeout")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.submission_status, "unknown")
        post.assert_called_once()

    @patch("whatsapp_notifications.services.requests.post")
    def test_api_rejection(self, post):
        post.return_value = Mock(status_code=400)
        post.return_value.json.return_value = {"error": {"code": 132001}}
        record = send_whatsapp_notification(PHONE, event_key="reject")
        self.assertEqual(record.submission_status, "rejected")
        self.assertEqual(record.error_code, "132001")

    @patch("whatsapp_notifications.services.requests.post")
    def test_server_failure_uncertain(self, post):
        post.return_value = Mock(status_code=503)
        post.return_value.json.return_value = {"error": {}}
        self.assertEqual(send_whatsapp_notification(PHONE, event_key="server").submission_status, "unknown")

    @patch("whatsapp_notifications.services.requests.post")
    def test_conflicting_event_key_rejected(self, post):
        post.return_value = Mock(status_code=200)
        post.return_value.json.return_value = {"messages": [{"id": "wamid.conflict"}]}
        send_whatsapp_notification(PHONE, event_key="key")
        with self.assertRaises(ValueError):
            send_whatsapp_notification(PHONE, event_key="key", template_name="another_template")
        post.assert_called_once()
