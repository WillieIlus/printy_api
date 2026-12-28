"""Manager response deadline + trial metrics for quote requests.

The buyer must always know who has their request and what happens next.
That needs a real, enforced deadline — not a decorative timer:

* when a real (non-system) manager is assigned at intake, the request gets
  ``expected_manager_response_by`` = now + the configured response window
  (``MANAGER_RESPONSE_WINDOW_MINUTES``, the same rule the job-stage manager
  assignments already use);
* when nobody is assigned yet (matching queue / Printy fallback) the field
  stays NULL — no promise is shown to the buyer;
* ``flag_overdue_quote_requests`` alerts admins once per request when the
  deadline passes unanswered, and stamps the snapshot so it never repeats;
* the trial-metrics helper records time-to-first-response, acceptance and
  unmatched volumes from the timestamps that already exist.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median

from django.utils import timezone

from accounts.services.manager_identity import public_manager_name
from accounts.services.system_accounts import is_system_account
from quotes.choices import QuoteOfferStatus, QuoteStatus

# States where the manager still owes the buyer a first price.
OPEN_RESPONSE_STATUSES = {QuoteStatus.SUBMITTED, QuoteStatus.VIEWED}
TERMINAL_STATUSES = {
    QuoteStatus.REJECTED,
    QuoteStatus.CLOSED,
    QuoteStatus.CANCELLED,
    QuoteStatus.EXPIRED,
    QuoteStatus.ACCEPTED,
}

OVERDUE_SNAPSHOT_KEY = "admin_alerted_overdue_at"


def manager_response_deadline(*, now: datetime | None = None) -> datetime:
    from jobs.manager_response_stats import response_window_minutes

    return (now or timezone.now()) + timedelta(minutes=response_window_minutes())


def expected_response_by_for_manager(manager, *, now: datetime | None = None) -> datetime | None:
    """Deadline to stamp at assignment: real managers only, never for the
    Printy fallback queue (no human has promised a reply yet)."""
    if manager is None or is_system_account(manager):
        return None
    return manager_response_deadline(now=now)


def has_manager_responded(quote_request) -> bool:
    return quote_request.quotes.exclude(status=QuoteOfferStatus.PENDING).exists()


def manager_declined(quote_request) -> bool:
    snapshot = quote_request.request_snapshot if isinstance(quote_request.request_snapshot, dict) else {}
    return bool(snapshot.get("manager_declined"))


def awaiting_manager_match(quote_request, *, manager=None) -> bool:
    """No real manager has the request yet (matching queue / Printy fallback).

    ``manager`` lets serializers pass their effective manager (assigned or
    created-by) so the flag always agrees with the name shown to the buyer.
    """
    if quote_request.status in TERMINAL_STATUSES or has_manager_responded(quote_request):
        return False
    if manager_declined(quote_request):
        return False
    if manager is None:
        manager = getattr(quote_request, "assigned_manager", None)
    return manager is None or is_system_account(manager)


def manager_response_overdue(quote_request, *, now: datetime | None = None) -> bool:
    expected = getattr(quote_request, "expected_manager_response_by", None)
    if expected is None or quote_request.status not in OPEN_RESPONSE_STATUSES:
        return False
    if has_manager_responded(quote_request) or manager_declined(quote_request):
        return False
    return expected <= (now or timezone.now())


def flag_overdue_quote_requests(*, now: datetime | None = None) -> int:
    """Alert admins (once each) about requests whose manager missed the
    response window. Returns how many requests were flagged."""
    from accounts.models import User
    from notifications.models import Notification
    from notifications.services import notify
    from quotes.models import QuoteRequest

    now = now or timezone.now()
    admins = list(
        User.objects.filter(is_superuser=True, is_active=True).order_by("id")
    )
    if not admins:
        return 0

    candidates = (
        QuoteRequest.objects.filter(
            status__in=OPEN_RESPONSE_STATUSES,
            expected_manager_response_by__isnull=False,
            expected_manager_response_by__lte=now,
            assigned_manager__isnull=False,
            assigned_manager__profile__is_system_account=False,
        )
        .select_related("assigned_manager")
        .prefetch_related("quotes")
        .order_by("expected_manager_response_by", "id")
    )
    flagged = 0
    for quote_request in candidates:
        if not manager_response_overdue(quote_request, now=now):
            continue
        snapshot = dict(quote_request.request_snapshot or {})
        if snapshot.get(OVERDUE_SNAPSHOT_KEY):
            continue
        manager = quote_request.assigned_manager
        manager_name = public_manager_name(manager, fallback="Print Manager")
        message = (
            f"Quote request {quote_request.request_reference or quote_request.id} is overdue: "
            f"{manager_name} has not responded within the response window."
        )
        for admin in admins:
            notify(
                admin,
                Notification.QUOTE_REQUEST_OVERDUE,
                message,
                object_type="quote_request",
                object_id=quote_request.id,
                template_key="admin_quote_request_overdue",
                idempotency_key=f"admin-quote-request-overdue:{quote_request.id}",
            )
        snapshot[OVERDUE_SNAPSHOT_KEY] = now.isoformat()
        quote_request.request_snapshot = snapshot
        quote_request.save(update_fields=["request_snapshot", "updated_at"])
        flagged += 1
    return flagged


def _first_response_at(quote_request) -> datetime | None:
    times = [
        quote.sent_at or quote.created_at
        for quote in quote_request.quotes.exclude(status=QuoteOfferStatus.PENDING)
    ]
    return min(times) if times else None


def manager_trial_metrics(*, now: datetime | None = None, since: datetime | None = None) -> dict:
    """Per-manager response record for the manager trial.

    Acceptance rate = responded / (responded + declined): of the requests a
    manager reached a decision on, how many they priced. Raw counts are
    included so any other definition can be derived from the same payload.
    """
    from accounts.models import User, UserProfile
    from jobs.manager_response_stats import response_window_minutes
    from quotes.models import QuoteRequest

    now = now or timezone.now()
    requests_qs = QuoteRequest.objects.select_related("assigned_manager").prefetch_related("quotes")
    if since is not None:
        requests_qs = requests_qs.filter(created_at__gte=since)
    all_requests = list(requests_qs)

    manager_ids = set(
        UserProfile.objects.filter(
            manager_verified=True,
            broker_profile_active=True,
            is_system_account=False,
            user__role__in=[User.Role.BROKER, User.Role.PARTNER],
        ).values_list("user_id", flat=True)
    )
    manager_ids.update(
        qr.assigned_manager_id for qr in all_requests if qr.assigned_manager_id
    )
    managers = {
        user.pk: user
        for user in User.objects.filter(pk__in=manager_ids, is_active=True, profile__is_system_account=False)
    }

    rows = []
    for manager_id in sorted(managers):
        mine = [qr for qr in all_requests if qr.assigned_manager_id == manager_id]
        response_seconds = []
        responded = declined = overdue = pending = 0
        for qr in mine:
            first = _first_response_at(qr)
            if first is not None:
                responded += 1
                response_seconds.append(max(0, int((first - qr.created_at).total_seconds())))
            elif manager_declined(qr):
                declined += 1
            elif manager_response_overdue(qr, now=now):
                overdue += 1
            elif qr.status in OPEN_RESPONSE_STATUSES:
                pending += 1
        decided = responded + declined
        med = median(response_seconds) if response_seconds else None
        if isinstance(med, float) and med.is_integer():
            med = int(med)
        manager = managers[manager_id]
        rows.append(
            {
                "manager_id": manager_id,
                "manager_name": public_manager_name(manager, fallback="Print Manager"),
                "assigned_requests": len(mine),
                "responded_requests": responded,
                "declined_requests": declined,
                "overdue_unanswered": overdue,
                "pending_in_window": pending,
                "acceptance_rate": round(responded / decided, 4) if decided else None,
                "median_first_response_seconds": med,
            }
        )

    return {
        "response_window_minutes": response_window_minutes(),
        "managers": rows,
        "totals": {
            "requests": len(all_requests),
            "unmatched_open": sum(1 for qr in all_requests if awaiting_manager_match(qr)),
            "never_assigned_open": sum(
                1
                for qr in all_requests
                if qr.assigned_manager_id is None and qr.status in OPEN_RESPONSE_STATUSES
            ),
            "overdue_open": sum(1 for qr in all_requests if manager_response_overdue(qr, now=now)),
            "responded": sum(row["responded_requests"] for row in rows),
            "declined": sum(row["declined_requests"] for row in rows),
        },
    }
