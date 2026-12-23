from django.contrib import admin
from .models import WhatsAppConsent, WhatsAppDeliveryEvent, WhatsAppMessage


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WhatsAppConsent)
class ConsentAdmin(ReadOnlyAdmin):
    list_display = ("id", "phone_number", "opted_in", "changed_at")
    list_filter = ("opted_in",)
    search_fields = ("phone_number",)


@admin.register(WhatsAppMessage)
class MessageAdmin(ReadOnlyAdmin):
    list_display = ("id", "event_key", "template_name", "submission_status",
                    "delivery_status", "created_at")
    list_filter = ("submission_status", "created_at")
    search_fields = ("event_key", "provider_id", "phone_number")
    readonly_fields = ("delivery_status",)


@admin.register(WhatsAppDeliveryEvent)
class DeliveryEventAdmin(ReadOnlyAdmin):
    list_display = ("id", "status", "provider_id", "received_at")
    list_filter = ("status", "received_at")
    search_fields = ("provider_id",)
