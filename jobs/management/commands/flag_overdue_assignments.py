from django.core.management.base import BaseCommand
from django.utils import timezone

from jobs.manager_response_stats import refresh_overdue_assignments


class Command(BaseCommand):
    help = "Mark pending manager assignments past their response deadline as no_response."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many assignments would be flagged without updating.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        if options.get("dry_run"):
            from jobs.models import JobManagerAssignment

            count = JobManagerAssignment.objects.filter(
                status=JobManagerAssignment.Status.PENDING,
                deadline_at__lte=now,
            ).count()
            self.stdout.write(self.style.SUCCESS(f"Would flag overdue assignments: {count}."))
            return
        count = refresh_overdue_assignments(now=now)
        self.stdout.write(self.style.SUCCESS(f"Flagged overdue assignments: {count}."))
