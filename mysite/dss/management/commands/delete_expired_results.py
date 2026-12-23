from django.core.management.base import BaseCommand

from dss.models import Results


class Command(BaseCommand):
    help = f"Delete MCDA Results and their plots older than {Results.LIFETIME.days} days. Run daily, e.g. from cron."

    def handle(self, *args, **options):
        count = Results.delete_expired()
        self.stdout.write(f"Deleted {count} expired Results.")
