from django.core.management.base import BaseCommand, CommandError
from ...consent import record_consent


class Command(BaseCommand):
    help = "Record actual recipient consent or revocation. Do not infer consent."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["allow", "revoke"])
        parser.add_argument("phone_number")
        parser.add_argument("--source", required=True, help="Reference to verified consent or revocation evidence")

    def handle(self, *args, **options):
        try:
            record_consent(options["phone_number"], opted_in=options["action"] == "allow",
                           source=options["source"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS("WhatsApp consent record updated."))
