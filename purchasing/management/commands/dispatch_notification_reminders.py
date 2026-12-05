from django.core.management.base import BaseCommand

from purchasing.notification_events import dispatch_notification_reminders


class Command(BaseCommand):
    help = "Dispatch due staff notification reminders and scheduled announcements."

    def handle(self, *args, **options):
        result = dispatch_notification_reminders()
        self.stdout.write(
            self.style.SUCCESS(
                "Notification dispatch completed "
                f"({result['announcements_published']} announcements published)."
            )
        )
