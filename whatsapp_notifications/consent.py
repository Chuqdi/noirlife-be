from datetime import datetime, timezone as utc_timezone

import phonenumbers
from django.db import transaction
from django.utils import timezone

from .models import WhatsAppConsent


def normalize_phone(phone_number: str) -> str:
    """Require an international number, e.g. +234 ... or +44 ... ."""
    try:
        number = phonenumbers.parse(str(phone_number).strip(), None)
    except phonenumbers.NumberParseException as exc:
        raise ValueError("Use an international phone number with country code.") from exc
    if not phonenumbers.is_valid_number(number):
        raise ValueError("Invalid international phone number.")
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def record_consent(phone_number: str, *, opted_in: bool, source: str):
    """Call only after verifying consent/revocation from the actual contact."""
    phone = normalize_phone(phone_number)
    source = source.strip()
    if not source or len(source) > 255:
        raise ValueError("Provide a consent evidence reference (1–255 characters).")
    consent, _ = WhatsAppConsent.objects.update_or_create(
        phone_number=phone,
        defaults={"opted_in": opted_in, "source": source, "changed_at": timezone.now()},
    )
    return consent


def is_opted_in(phone_number: str) -> bool:
    return WhatsAppConsent.objects.filter(
        phone_number=normalize_phone(phone_number), opted_in=True
    ).exists()


def record_inbound_stop(phone_number: str, provider_timestamp: int):
    """Idempotent, time-aware opt-out. Incoming phone numbers omit +."""
    phone = normalize_phone("+" + str(phone_number).lstrip("+"))
    when = datetime.fromtimestamp(provider_timestamp, tz=utc_timezone.utc)
    with transaction.atomic():
        item, _ = WhatsAppConsent.objects.select_for_update().get_or_create(
            phone_number=phone,
            defaults={"opted_in": False, "source": "WhatsApp STOP", "changed_at": when},
        )
        if when >= item.changed_at.replace(microsecond=0):
            item.opted_in = False
            item.source = "WhatsApp STOP"
            item.changed_at = when
            item.save(update_fields=["opted_in", "source", "changed_at"])
