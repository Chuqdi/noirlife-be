from django.db import models
from django.utils import timezone


class WhatsAppConsent(models.Model):
    # International E.164 number with a leading +.
    phone_number = models.CharField(max_length=16, unique=True)
    opted_in = models.BooleanField(default=False)
    # Keep a reference to evidence, not full consent forms or chat contents.
    source = models.CharField(max_length=255)
    changed_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"Consent #{self.pk}"


class WhatsAppMessage(models.Model):
    class Submission(models.TextChoices):
        SUBMITTING = "submitting", "Submitting"
        ACCEPTED = "accepted", "Accepted by API"
        REJECTED = "rejected", "Rejected by API"
        UNKNOWN = "unknown", "Submission uncertain"

    # One key per alert + recipient; reuse the key for the same logical send.
    event_key = models.CharField(max_length=180, unique=True)
    phone_number = models.CharField(max_length=16)
    template_name = models.CharField(max_length=128)
    language = models.CharField(max_length=20)
    sender_id = models.CharField(max_length=64)
    provider_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    submission_status = models.CharField(
        max_length=20, choices=Submission.choices, default=Submission.SUBMITTING
    )
    error_code = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def delivery_status(self):
        # Separate immutable events tolerate retries, reordered webhooks, and
        # events arriving before the API response is saved.
        if self.provider_id:
            statuses = set(
                WhatsAppDeliveryEvent.objects.filter(
                    sender_id=self.sender_id,
                    provider_id=self.provider_id,
                ).values_list("status", flat=True)
            )
            # Never downgrade evidence of successful delivery/read.
            for status in ("read", "delivered", "failed", "sent"):
                if status in statuses:
                    return status
        return self.submission_status

    def __str__(self):
        return f"WhatsApp message #{self.pk}"


class WhatsAppDeliveryEvent(models.Model):
    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        DELIVERED = "delivered", "Delivered"
        READ = "read", "Read"
        FAILED = "failed", "Failed"

    sender_id = models.CharField(max_length=64)
    provider_id = models.CharField(max_length=255)
    status = models.CharField(max_length=20, choices=Status.choices)
    provider_timestamp = models.PositiveBigIntegerField()
    error_codes = models.JSONField(default=list, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["sender_id", "provider_id", "status", "provider_timestamp"],
                name="unique_wa_delivery_event",
            )
        ]
        indexes = [models.Index(fields=["sender_id", "provider_id"], name="wa_delivery_lookup")]
