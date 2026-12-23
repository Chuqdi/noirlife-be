from django.core.management.base import BaseCommand, CommandError
from ...services import send_whatsapp_notification


class Command(BaseCommand):
    help = "Send the hello_world template to an opted-in Meta test recipient."

    def add_arguments(self, parser):
        parser.add_argument("phone_number")
        parser.add_argument("--event-key", required=True, help="A unique key for this logical test send")

    def handle(self, *args, **options):
        try:
            message = send_whatsapp_notification(
                options["phone_number"], event_key=options["event_key"],
                template_name="hello_world", language="en_US"
            )
        except (ValueError, RuntimeError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"Record {message.pk}: {message.delivery_status}")
        if message.submission_status in {"rejected", "unknown", "submitting"}:
            raise CommandError("Submission not confirmed; inspect the record. Do not blindly resend.")
