from rest_framework import serializers

from .models import SubscriptionLink


class CreateSubscriptionLinkSerializer(serializers.Serializer):
    purpose = serializers.ChoiceField(
        choices=SubscriptionLink.Purpose.choices,
        default=SubscriptionLink.Purpose.CHECKOUT,
    )


class ExchangeSubscriptionTokenSerializer(serializers.Serializer):
    token = serializers.CharField(min_length=43, max_length=43, trim_whitespace=False)

    email = serializers.EmailField(required=False, max_length=254)
