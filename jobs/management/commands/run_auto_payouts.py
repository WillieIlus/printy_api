"""Cron entry point for automatic payouts (Prompt 7 PART 2).

    python manage.py run_auto_payouts             # one pass
    python manage.py run_auto_payouts --dry-run   # report only, sends nothing
    python manage.py run_auto_payouts --limit 50  # at most 50 jobs prepared

Does nothing (and says so) unless AUTO_PAYOUTS_ENABLED is on and the B2C
configuration is complete. Safe to run concurrently: payouts are claimed under
row locks and moved to ``processing`` before any B2C request is sent.
"""

from django.core.management.base import BaseCommand

from jobs.auto_payouts import run_auto_payouts


class Command(BaseCommand):
    help = "Send due automatic payouts through Daraja B2C (disabled unless AUTO_PAYOUTS_ENABLED)."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=None, help="Maximum number of jobs to prepare this pass.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be sent; never builds or sends a B2C request.",
        )

    def handle(self, *args, **options):
        summary = run_auto_payouts(
            limit=options.get("limit"), dry_run=bool(options.get("dry_run"))
        )
        if not summary.get("enabled"):
            self.stdout.write("Automatic payouts are disabled (AUTO_PAYOUTS_ENABLED is off); nothing sent.")
            return
        if summary.get("config_errors"):
            self.stderr.write("Automatic payouts are misconfigured; nothing sent:")
            for error in summary["config_errors"]:
                self.stderr.write(f"  - {error}")
            return
        if summary.get("dry_run"):
            rows = summary.get("rows") or []
            self.stdout.write(
                f"DRY RUN: jobs_checked={summary.get('jobs_checked', 0)} "
                f"due={len(rows)} would_send={summary.get('would_send', 0)} (nothing sent)"
            )
            if not summary.get("enabled"):
                self.stdout.write(
                    "  note: AUTO_PAYOUTS_ENABLED is off, so a real run would send nothing yet."
                )
            for error in summary.get("config_errors") or []:
                self.stdout.write(f"  config: {error}")
            for row in rows:
                state = "WOULD SEND" if row["would_send"] else f"skip: {row['reason']}"
                self.stdout.write(
                    f"  payout={row['payout_id']} job={row['job_reference'] or row['job_id']} "
                    f"role={row['role']} amount={row['amount']} msisdn={row['msisdn'] or '-'} -> {state}"
                )
            return
        self.stdout.write(
            f"jobs_checked={summary.get('jobs_checked', 0)} sent={summary['sent']} "
            f"timeouts={summary.get('timeouts', 0)} cancelled={summary.get('cancelled', 0)} "
            f"outcomes={summary['outcomes']}"
        )
