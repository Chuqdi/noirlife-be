from django.contrib import admin
from .models import Subscription


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ('user', 'status', 'trial_end', 'current_period_end', 'has_used_trial')
    list_filter = ('status', 'has_used_trial')
    search_fields = ('stripe_customer_id', 'stripe_subscription_id')
    readonly_fields = tuple(field.name for field in Subscription._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
