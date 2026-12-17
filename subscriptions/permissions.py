from rest_framework.permissions import BasePermission
from .models import Subscription


class HasActiveSubscription(BasePermission):
    message = 'An active subscription or free trial is required.'

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        sub = Subscription.objects.filter(user=request.user).first()
        return bool(sub and sub.has_access)
