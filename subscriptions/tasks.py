"""Optional Celery integration. Use this OR cron, not both."""

from celery import shared_task

from .notifications import run_subscription_notifications


@shared_task(name='subscriptions.process_subscription_notifications')
def process_subscription_notifications():
    return run_subscription_notifications()
