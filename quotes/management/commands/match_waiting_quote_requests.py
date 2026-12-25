"""Retry quote requests held by the Printy fallback account.

A buyer request that finds no real manager is kept on the Printy house account
and marked ``needs_manager_match`` in its assignment snapshot. This command
re-runs the same manager picker on a schedule (default every 30 minutes) and
moves the request to a real manager as soon as one is available.

Run it from cron or the systemd timer ``printy-match-managers.timer``:

    python manage.py match_waiting_quote_requests

Use ``--dry-run`` to only report, and ``--limit`` to cap one run.
"""

from __future__ import annotations

from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.services.manager_recommendation import auto_assign_manager
from accounts.services.system_accounts import (
    ensure_printy_manager_user,
    get_printy_manager_user,
)
from notifications.models import Notification
from notifications.services import notify_quote_event
from quotes.choices import QuoteStatus
from quotes.manager_alerts import notify_manager_of_assignment
from quotes.models import QuoteRequest


TERMINAL_STATUSES = {
    QuoteStatus.CLOSED,
    QuoteStatus.CANCELLED,
    QuoteStatus.REJECTED,
    QuoteStatus.EXPIRED,
}


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _product_type_from_snapshot(snapshot: dict) -> str:
    root = _as_dict(snapshot)
    nested = _as_dict(root.get("request_snapshot"))
    calculator = _as_dict(root.get("calculator_inputs"))
    details = _as_dict(root.get("request_details"))
    return str(
        nested.get("product_type")
        or root.get("product_type")
        or calculator.get("product_type")
        or details.get("product_type")
        or ""
    ).strip().lower()


def _parse_due(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = parse_datetime(str(value))
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


class Command(BaseCommand):
    help = (
        "Retry manager matching for quote requests held by the Printy fallback "
        "account. Requests with a real manager or an existing quote are left alone."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--grace-minutes",
            type=int,
            default=int(getattr(settings, "PRINTY_MANAGER_MATCH_RETRY_MINUTES", 30)),
            help="Only retry requests older than this many minutes (default: 30).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help="Maximum requests to inspect in this run (default: 100).",
        )
        parser.add_argument(
            "--max-attempts",
            type=int,
            default=int(getattr(settings, "PRINTY_MANAGER_MATCH_MAX_ATTEMPTS", 8)),
            help="After this many failed matches, leave the request with Printy (default: 8).",
        )
        parser.add_argument(
            "--max-per-manager",
            type=int,
            default=3,
            help="Maximum waiting requests assigned to one manager in a run (default: 3).",
        )
        parser.add_argument(
            "--include-unassigned",
            action="store_true",
            help=(
                "Also inspect legacy requests with no manager at all. Off by default: "
                "only requests explicitly marked needs_manager_match are retried."
            ),
        )
        parser.add_argument(
            "--request-id",
            type=int,
            default=None,
            help="Only inspect this quote request id (useful for support).",
        )
        parser.add_argument("--dry-run", action="store_true", help="Report changes without writing.")

    def handle(self, *args, **options):
        now = timezone.now()
        grace_minutes = max(1, int(options.get("grace_minutes") or 30))
        limit = max(1, int(options.get("limit") or 100))
        max_attempts = max(1, int(options.get("max_attempts") or 8))
        max_per_manager = max(1, int(options.get("max_per_manager") or 3))
        include_unassigned = bool(options.get("include_unassigned"))
        request_id = options.get("request_id")
        dry_run = bool(options.get("dry_run"))

        assignment_filter = Q(assigned_manager__profile__is_system_account=True)
        if include_unassigned:
            assignment_filter |= Q(assigned_manager__isnull=True)

        cutoff = now - timezone.timedelta(minutes=grace_minutes)
        queryset = (
            QuoteRequest.objects.filter(
                assignment_filter,
                quotes__isnull=True,
                status__in=[
                    QuoteStatus.SUBMITTED,
                    QuoteStatus.AWAITING_SHOP_ACTION,
                    QuoteStatus.QUOTED,
                ],
                created_at__lte=cutoff,
            )
            .exclude(status__in=TERMINAL_STATUSES)
            .select_related("assigned_manager")
            .distinct()
            .order_by("created_at", "id")
        )
        if request_id:
            queryset = queryset.filter(pk=int(request_id))
        candidates = list(queryset[:limit])

        matched = 0
        waiting = 0
        escalated = 0
        skipped = 0
        assigned_this_run: dict[int, int] = {}

        for candidate in candidates:
            snapshot = _as_dict(candidate.request_snapshot)
            assignment = _as_dict(snapshot.get("assignment"))
            if not include_unassigned and not assignment.get("needs_manager_match"):
                skipped += 1
                continue
            due = _parse_due(assignment.get("manager_match_due_at"))
            if due is not None and due > now:
                skipped += 1
                continue

            product_type = _product_type_from_snapshot(snapshot)
            manager = auto_assign_manager(product_type=product_type)
            if manager is not None and assigned_this_run.get(manager.id, 0) >= max_per_manager:
                skipped += 1
                continue

            if dry_run:
                if manager is not None:
                    matched += 1
                    assigned_this_run[manager.id] = assigned_this_run.get(manager.id, 0) + 1
                    self.stdout.write(
                        f"would match request {candidate.id} to manager {manager.id}"
                    )
                else:
                    waiting += 1
                    self.stdout.write(f"would keep request {candidate.id} waiting")
                continue

            with transaction.atomic():
                quote_request = (
                    QuoteRequest.objects.select_for_update(of=("self",))
                    .filter(
                        Q(assigned_manager__isnull=True)
                        | Q(assigned_manager__profile__is_system_account=True),
                        pk=candidate.pk,
                        quotes__isnull=True,
                    )
                    .first()
                )
                if quote_request is None:
                    skipped += 1
                    continue

                snapshot = _as_dict(quote_request.request_snapshot)
                assignment = _as_dict(snapshot.get("assignment"))
                attempts = int(assignment.get("manager_match_attempts") or 0) + 1
                old_manager_id = quote_request.assigned_manager_id

                if manager is not None:
                    quote_request.assigned_manager = manager
                    assignment.update(
                        {
                            "selected_manager_id": manager.id,
                            "needs_manager_match": False,
                            "match_status": "matched",
                            "matched_at": now.isoformat(),
                            "manager_match_attempts": attempts,
                            "manager_match_due_at": "",
                            "previous_manager_id": old_manager_id,
                            "escalation_status": "matched",
                        }
                    )
                    snapshot["assignment"] = assignment
                    snapshot["relationship_owner_type"] = "user"
                    snapshot["relationship_owner_user_id"] = manager.id
                    snapshot["assigned_manager"] = {
                        "id": manager.id,
                        "display_name": getattr(manager, "name", "")
                        or getattr(manager, "email", "")
                        or "Print Manager",
                        "short_title": "Print Manager",
                    }
                    request_details = _as_dict(snapshot.get("request_details"))
                    if request_details:
                        request_details["selected_manager_id"] = manager.id
                        snapshot["request_details"] = request_details
                    quote_request.request_snapshot = snapshot
                    # The wait is over: start the enforced response window now
                    # that a real manager actually has the request.
                    from quotes.manager_response import expected_response_by_for_manager

                    quote_request.expected_manager_response_by = expected_response_by_for_manager(manager, now=now)
                    quote_request.save(
                        update_fields=[
                            "assigned_manager",
                            "request_snapshot",
                            "expected_manager_response_by",
                            "updated_at",
                        ]
                    )
                    profile = getattr(manager, "profile", None)
                    if profile is not None:
                        profile.last_assigned_at = now
                        profile.save(update_fields=["last_assigned_at", "updated_at"])
                    notify_quote_event(
                        recipient=manager,
                        notification_type=Notification.QUOTE_REQUEST_SUBMITTED,
                        message=f"New client request #{quote_request.id} has been assigned to you.",
                        object_type="quote_request",
                        object_id=quote_request.id,
                    )
                    # LAW 42-44: email (EmailOutbox) + SMS to the new manager.
                    notify_manager_of_assignment(quote_request)
                    buyer = quote_request.on_behalf_of or quote_request.created_by
                    if buyer is not None:
                        notify_quote_event(
                            recipient=buyer,
                            notification_type=Notification.QUOTE_REQUEST_SENT,
                            message=(
                                f"Your quote request #{quote_request.id} now has a manager "
                                f"and is being priced."
                            ),
                            object_type="quote_request",
                            object_id=quote_request.id,
                            dedupe=False,
                        )
                    matched += 1
                    assigned_this_run[manager.id] = assigned_this_run.get(manager.id, 0) + 1
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"matched request {quote_request.id} to manager {manager.id}"
                        )
                    )
                    continue

                assignment.update(
                    {
                        "needs_manager_match": True,
                        "match_status": "waiting_for_manager",
                        "manager_match_attempts": attempts,
                        "last_manager_match_at": now.isoformat(),
                        "manager_match_due_at": (
                            now
                            + timezone.timedelta(
                                minutes=int(
                                    getattr(
                                        settings,
                                        "PRINTY_MANAGER_MATCH_RETRY_MINUTES",
                                        30,
                                    )
                                )
                            )
                        ).isoformat(),
                        "escalation_status": "waiting_for_manager",
                    }
                )
                if quote_request.assigned_manager_id is None:
                    fallback = get_printy_manager_user()
                    if fallback is None:
                        fallback, _profile, _created = ensure_printy_manager_user()
                    quote_request.assigned_manager = fallback
                    assignment.update(
                        {
                            "selected_manager_id": fallback.id,
                            "manager_selection_mode": "printy_auto",
                            "is_printy_fallback": True,
                        }
                    )
                    snapshot["relationship_owner_type"] = "user"
                    snapshot["relationship_owner_user_id"] = fallback.id
                    snapshot["assigned_manager"] = {
                        "id": fallback.id,
                        "display_name": "Printy",
                        "short_title": "Managed by Printy",
                    }
                    buyer = quote_request.on_behalf_of or quote_request.created_by
                    if buyer is not None:
                        notify_quote_event(
                            recipient=buyer,
                            notification_type=Notification.QUOTE_REQUEST_SENT,
                            message=(
                                f"Your quote request #{quote_request.id} was received. "
                                f"No manager is free right now; we will match one "
                                f"within about {int(getattr(settings, 'PRINTY_MANAGER_MATCH_RETRY_MINUTES', 30))} "
                                f"minutes and update you."
                            ),
                            object_type="quote_request",
                            object_id=quote_request.id,
                            dedupe=False,
                        )
                snapshot["assignment"] = assignment
                quote_request.request_snapshot = snapshot

                if attempts >= max_attempts:
                    assignment["needs_manager_match"] = False
                    assignment["match_status"] = "printy_handled"
                    assignment["escalation_status"] = "printy_handled"
                    snapshot["assignment"] = assignment
                    buyer = quote_request.on_behalf_of or quote_request.created_by
                    if buyer is not None:
                        notify_quote_event(
                            recipient=buyer,
                            notification_type=Notification.QUOTE_REQUEST_SENT,
                            message=(
                                f"We are still matching a manager for your quote request "
                                f"#{quote_request.id}. Printy support will follow up."
                            ),
                            object_type="quote_request",
                            object_id=quote_request.id,
                            dedupe=False,
                        )
                    escalated += 1
                else:
                    waiting += 1

                quote_request.request_snapshot = snapshot
                quote_request.save(
                    update_fields=["assigned_manager", "request_snapshot", "updated_at"]
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"match_waiting_quote_requests: matched={matched}, waiting={waiting}, "
                f"escalated={escalated}, skipped={skipped}."
            )
        )
