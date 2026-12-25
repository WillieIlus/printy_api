from django.core.management.base import BaseCommand
from django.utils import timezone

from quotes.manager_response import flag_overdue_quote_requests


class Command(BaseCommand):
    help = (
        "Alert admins about quote requests whose assigned manager missed the "
        "response window without responding. Safe to run repeatedly: each "
        "request alerts once."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count only; do not notify or stamp.")

    def handle(self, *args, **options):
        if options["dry_run"]:
            from quotes.manager_response import manager_response_overdue
            from quotes.models import QuoteRequest

            now = timezone.now()
            pending = QuoteRequest.objects.filter(
                expected_manager_response_by__isnull=False,
                expected_manager_response_by__lte=now,
            )
            count = sum(1 for qr in pending if manager_response_overdue(qr, now=now))
            self.stdout.write(self.style.SUCCESS(f"Would flag overdue quote requests: {count}."))
            return
        count = flag_overdue_quote_requests()
        self.stdout.write(self.style.SUCCESS(f"Flagged overdue quote requests: {count}."))
