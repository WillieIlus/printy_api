"""The Redis task worker: runs queued background work instead of cron.

Examples (run under systemd/supervisor next to gunicorn):

    python manage.py run_task_worker            # loop forever
    python manage.py run_task_worker --once     # drain what is queued, exit
    python manage.py run_task_worker --schedule # loop + recurring sweeps

With ``--schedule`` the worker itself enqueues the sweeps that used to be
cron lines — payout pass every 10 minutes, overdue flags hourly, email
outbox drain every 2 minutes — as ordinary delayed/immediate tasks, so
there is one moving part to supervise. The old management commands keep
working as a fallback; both paths are lock-guarded where money moves.
"""

from __future__ import annotations

import time

from django.core.management.base import BaseCommand

from realtime import queue

# (task name, payload, interval seconds) for --schedule mode.
SCHEDULE = (
    ("payout_sweep", {}, 10 * 60),
    ("overdue_sweep", {}, 60 * 60),
    ("process_email_outbox", {}, 2 * 60),
)


class Command(BaseCommand):
    help = "Run the Redis task queue worker (realtime/handlers.py tasks)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Drain queued tasks and exit.")
        parser.add_argument(
            "--schedule",
            action="store_true",
            help="Also enqueue the recurring sweeps (payouts, overdue, email outbox).",
        )

    def handle(self, *args, **options):
        queue._ensure_handlers()
        if options.get("once"):
            ran = queue.process_available()
            self.stdout.write(self.style.SUCCESS(f"Processed {ran} task(s)."))
            return

        schedule = options.get("schedule")
        next_due: dict[str, float] = {}
        self.stdout.write(self.style.SUCCESS("Task worker running. Ctrl-C to stop."))
        try:
            while True:
                now = time.monotonic()
                if schedule:
                    for name, payload, interval in SCHEDULE:
                        if now >= next_due.get(name, 0.0):
                            queue.enqueue(name, dict(payload))
                            next_due[name] = now + interval
                queue.process_one(block_timeout=5)
        except KeyboardInterrupt:
            self.stdout.write("Task worker stopped.")
