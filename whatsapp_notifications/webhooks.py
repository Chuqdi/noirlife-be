"""Public endpoints authenticated by Meta's challenge and signed POST payload."""
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .consent import record_inbound_stop
from .models import WhatsAppDeliveryEvent

logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 2 * 1024 * 1024
STOP_WORDS = {"stop", "unsubscribe", "opt out", "cancel alerts"}


def signature_valid(body, signature):
    secret = getattr(settings, "WHATSAPP_APP_SECRET", "")
    if not secret or not signature:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8"))


def _dicts(value):
    if isinstance(value, list):
        return (item for item in value if isinstance(item, dict))
    return ()


def _timestamp(value):
    try:
        timestamp = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # Reject malformed/out-of-range timestamps (datetime-safe).
    return timestamp if 0 < timestamp <= 253402300799 else None


def process_status(sender_id, status):
    provider_id = status.get("id")
    state = status.get("status")
    timestamp = _timestamp(status.get("timestamp"))
    if (
        not isinstance(provider_id, str) or not provider_id or len(provider_id) > 255
        or state not in WhatsAppDeliveryEvent.Status.values
        or timestamp is None
    ):
        logger.warning("Ignored invalid or unsupported WhatsApp status event.")
        return
    codes = [
        str(error.get("code"))[:50]
        for error in _dicts(status.get("errors"))
        if error.get("code") is not None
    ]
    _, created = WhatsAppDeliveryEvent.objects.get_or_create(
        sender_id=sender_id,
        provider_id=provider_id,
        status=state,
        provider_timestamp=timestamp,
        defaults={"error_codes": codes},
    )
    if created:
        logger.info("WhatsApp delivery event: %s", state)


def process_incoming(message):
    # No raw chat content, phone numbers or entire payloads in application logs.
    text = message.get("text")
    body = text.get("body") if isinstance(text, dict) else None
    if message.get("type") != "text" or not isinstance(body, str):
        return
    if body.strip().casefold() not in STOP_WORDS:
        logger.info("WhatsApp received a text reply (not persisted).")
        return
    sender = message.get("from")
    timestamp = _timestamp(message.get("timestamp"))
    if not isinstance(sender, str) or not sender or timestamp is None:
        logger.warning("Cannot process STOP without a phone number and timestamp; review opt-outs.")
        return
    try:
        record_inbound_stop(sender, timestamp)
    except (ValueError, OverflowError, OSError):
        logger.warning("Cannot resolve sender of WhatsApp STOP; review opt-outs.")


@csrf_exempt
@require_http_methods(["GET", "POST"])
def whatsapp_webhook(request):
    if request.method == "GET":
        expected = getattr(settings, "WHATSAPP_VERIFY_TOKEN", "")
        supplied = request.GET.get("hub.verify_token", "")
        challenge = request.GET.get("hub.challenge")
        if (
            expected and challenge is not None
            and request.GET.get("hub.mode") == "subscribe"
            and hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))
        ):
            return HttpResponse(challenge, content_type="text/plain", status=200)
        return HttpResponse("Verification failed", status=403)

    body = request.body
    if len(body) > MAX_BODY_BYTES:
        return HttpResponse("Payload too large", status=413)
    if not signature_valid(body, request.headers.get("X-Hub-Signature-256", "")):
        return HttpResponse("Invalid signature", status=403)
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return HttpResponse("Invalid JSON", status=400)
    if not isinstance(payload, dict):
        return HttpResponse("Invalid JSON object", status=400)
    if payload.get("object") != "whatsapp_business_account":
        return HttpResponse("EVENT_RECEIVED")

    account = str(getattr(settings, "WHATSAPP_BUSINESS_ACCOUNT_ID", "") or "")
    sender = str(getattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "") or "")
    if not account or not sender:
        logger.error("WhatsApp webhook account/sender IDs are not configured.")
        return HttpResponse("Not configured", status=503)

    # Acknowledge only after durable delivery-event writes commit. A database
    # failure returns 5xx so Meta can retry; repeated statuses are deduplicated.
    with transaction.atomic():
        for entry in _dicts(payload.get("entry")):
            if str(entry.get("id", "")) != account:
                logger.info("Ignored webhook for different account (may be a dashboard test).")
                continue
            for change in _dicts(entry.get("changes")):
                if change.get("field") != "messages":
                    continue
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                metadata = value.get("metadata")
                if not isinstance(metadata, dict) or str(metadata.get("phone_number_id", "")) != sender:
                    logger.info("Ignored webhook for different sender (may be a dashboard test).")
                    continue
                for status in _dicts(value.get("statuses")):
                    process_status(sender, status)
                for message in _dicts(value.get("messages")):
                    process_incoming(message)
    return HttpResponse("EVENT_RECEIVED", status=200)
