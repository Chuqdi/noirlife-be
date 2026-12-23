import logging
import re

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from .consent import is_opted_in, normalize_phone
from .models import WhatsAppMessage

logger = logging.getLogger(__name__)


class ConsentRequired(ValueError):
    pass


def graph_endpoint(object_id: str, edge: str) -> str:
    version = getattr(settings, "WHATSAPP_API_VERSION", "")
    if not re.fullmatch(r"v\d+\.\d+", version or ""):
        raise ImproperlyConfigured("Set WHATSAPP_API_VERSION (e.g. v27.0).")
    if not re.fullmatch(r"\d{1,64}", str(object_id or "")):
        raise ImproperlyConfigured("Missing or invalid WhatsApp object ID.")
    if edge not in {"messages", "subscribed_apps"}:
        raise ValueError("Unsupported Graph API edge.")
    return f"https://graph.facebook.com/{version}/{object_id}/{edge}"


def auth_headers():
    token = getattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
    if not token:
        raise ImproperlyConfigured("Set WHATSAPP_ACCESS_TOKEN.")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _error_code(response):
    try:
        error = response.json().get("error", {})
        return str(error.get("code", response.status_code))[:50]
    except (ValueError, AttributeError, TypeError):
        return str(response.status_code)


def send_whatsapp_notification(
    phone_number: str,
    *,
    event_key: str,
    template_name: str = "hello_world",
    parameters: list[str] | None = None,
    language: str = "en_US",
) -> WhatsAppMessage:
    """
    Send an approved positional-parameter template. Call from trusted backend
    code/worker, outside atomic blocks. Recipient consent is mandatory.

    Returns a persistent submission record, not a delivery guarantee. An
    uncertain submission is NOT retried automatically: Meta may have accepted
    it before a network failure. Reuse event_key to suppress duplicate sends.
    """
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("Send after the business transaction commits (e.g. from a worker).")
    recipient = normalize_phone(phone_number)
    if not event_key or len(event_key) > 180:
        raise ValueError("Provide an event_key of 1–180 characters.")
    if not re.fullmatch(r"[a-z0-9_]{1,128}", template_name):
        raise ValueError("Invalid template name.")
    if not re.fullmatch(r"[A-Za-z_]{2,20}", language):
        raise ValueError("Invalid language code.")
    if parameters is not None and (
        not isinstance(parameters, (list, tuple))
        or any(not isinstance(p, str) or not p.strip() for p in parameters)
    ):
        raise ValueError("Template parameters must be non-empty strings.")
    sender_id = str(getattr(settings, "WHATSAPP_PHONE_NUMBER_ID", ""))
    url = graph_endpoint(sender_id, "messages")
    headers = auth_headers()

    if not is_opted_in(recipient):
        raise ConsentRequired("Recipient has not opted in to Noirl WhatsApp alerts.")

    record, created = WhatsAppMessage.objects.get_or_create(
        event_key=event_key,
        defaults={
            "phone_number": recipient,
            "template_name": template_name,
            "language": language,
            "sender_id": sender_id,
        },
    )
    if not created:
        if (record.phone_number, record.template_name, record.language, record.sender_id) != (
            recipient, template_name, language, sender_id
        ):
            raise ValueError("event_key is already used by a different send.")
        return record

    template = {"name": template_name, "language": {"code": language}}
    if parameters:
        template["components"] = [{
            "type": "body",
            "parameters": [{"type": "text", "text": value} for value in parameters],
        }]
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient.lstrip("+"),
        "type": "template",
        "template": template,
    }
    try:
        response = requests.post(
            url, headers=headers, json=payload, timeout=(5, 15), allow_redirects=False
        )
    except requests.RequestException:
        # Requests can fail after Meta receives the message.
        record.submission_status = WhatsAppMessage.Submission.UNKNOWN
        record.error_code = "network_error"
        record.save(update_fields=["submission_status", "error_code", "updated_at"])
        logger.warning("WhatsApp submission uncertain; record=%s", record.pk)
        return record

    if 200 <= response.status_code < 300:
        try:
            provider_id = response.json()["messages"][0]["id"]
            if not isinstance(provider_id, str) or not provider_id or len(provider_id) > 255:
                raise ValueError("Invalid provider message ID.")
        except (ValueError, KeyError, TypeError, IndexError):
            record.submission_status = WhatsAppMessage.Submission.UNKNOWN
            record.error_code = "missing_message_id"
        else:
            record.provider_id = provider_id
            record.submission_status = WhatsAppMessage.Submission.ACCEPTED
    else:
        record.error_code = _error_code(response)
        # Server errors, redirect responses and request timeouts are ambiguous.
        record.submission_status = (
            WhatsAppMessage.Submission.REJECTED
            if 400 <= response.status_code < 500 and response.status_code != 408
            else WhatsAppMessage.Submission.UNKNOWN
        )
        logger.warning("WhatsApp submission %s; record=%s code=%s",
                       record.submission_status, record.pk, record.error_code)

    record.save(update_fields=["provider_id", "submission_status", "error_code", "updated_at"])
    return record


def send_safety_alert(
    *,
    phone_number: str,
    event_key: str,
    contact_name: str,
    user_name: str,
    user_phone_number: str,
):
    """Caller must also ensure user agrees to share their name and phone."""
    return send_whatsapp_notification(
        phone_number,
        event_key=event_key,
        template_name=getattr(settings, "WHATSAPP_SAFETY_TEMPLATE", "noirl_safety_alert"),
        language=getattr(settings, "WHATSAPP_TEMPLATE_LANGUAGE", "en_US"),
        parameters=[contact_name, user_name, normalize_phone(user_phone_number)],
    )


def subscribe_business_account():
    return requests.post(
        graph_endpoint(getattr(settings, "WHATSAPP_BUSINESS_ACCOUNT_ID", ""), "subscribed_apps"),
        headers=auth_headers(),
        timeout=(5, 15),
        allow_redirects=False,
    )
