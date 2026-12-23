from django.core.management.base import BaseCommand, CommandError
import requests
from ...services import subscribe_business_account


class Command(BaseCommand):
    help = "Subscribe the app to the configured production WhatsApp Business Account."

    def handle(self, *args, **options):
        try:
            response = subscribe_business_account()
            result = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise CommandError("WhatsApp subscription request failed.") from exc
        if not response.ok or not isinstance(result, dict) or result.get("success") is not True:
            raise CommandError(f"Meta did not confirm subscription (HTTP {response.status_code}).")
        self.stdout.write(self.style.SUCCESS("WhatsApp account subscribed."))
