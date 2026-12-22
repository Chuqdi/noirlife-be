from django.core.management.base import BaseCommand

from subscriptions.notifications import run_subscription_notifications


class Command(BaseCommand):
    help = 'Queue subscription reminders, send pending Expo pushes, and check receipts.'

    def handle(self, *args, **options):
        counters = run_subscription_notifications()
        self.stdout.write(self.style.SUCCESS(
            'Subscription notifications: ' + ', '.join(f'{k}={v}' for k, v in counters.items())
        ))
