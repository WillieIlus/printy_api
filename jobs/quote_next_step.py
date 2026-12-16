"""One quote-level next-step projection, shaped like jobs.action_resolver.

Quote rows have no managed job yet, so they cannot use ``resolve_next_step``.
This module is the single authority for every quote shape (QuoteRequest,
Quote, ManagerCalculatorQuote and CalculatorDraft). It answers the same three
questions: who owns the next move, what is that move, and since when.

It is read-only and adds no endpoint, model or migration. The ticket projection
and QuoteCardView delegate here so one quote card can never carry two owners or
two different actions.
"""
from __future__ import annotations

from typing import Any

from django.utils import timezone

from jobs.action_resolver import _overdue_level

PAID_PAYMENT_STATUSES = ("confirmed", "release_ready", "payout_on_hold", "released")
TERMINAL_REQUEST_STATUSES = {"closed", "cancelled", "rejected", "expired"}
TERMINAL_RESPONSE_STATUSES = {"rejected", "declined", "expired"}
ACTIVE_SENT_STATUSES = {"sent", "modified", "revised"}
CALCULATOR_TERMINAL_STATUSES = {"paid", "expired", "superseded", "voided"}

_VIEWER_ALIASES = {
    "client": "buyer",
    "customer": "buyer",
    "partner": "manager",
    "broker": "manager",
    "production": "printer",
    "shop": "printer",
    "printshop": "printer",
    "super_admin": "admin",
    "superadmin": "admin",
    "staff": "admin",
}


def _normalize_viewer_role(viewer_role: str | None) -> str:
    role = str(viewer_role or "buyer").strip().lower()
    return _VIEWER_ALIASES.get(role, role or "buyer")


def _step(
    *,
    owner_role: str,
    viewer_role: str,
    key: str,
    label: str,
    target: str | None,
    due_at=None,
    waiting_since=None,
    now=None,
) -> dict[str, Any]:
    now = now or timezone.now()
    return {
        "owner_role": owner_role,
        "is_mine": bool(owner_role == viewer_role and owner_role != "none"),
        "next_action": {"key": key, "label": label, "target": target},
        "due_at": due_at,
        "waiting_since": waiting_since,
        "overdue_level": _overdue_level(due_at, now),
    }


def _prefetched(instance, relation: str) -> list[Any] | None:
    """Return prefetched rows without issuing a query, or None when absent."""
    cache = getattr(instance, "_prefetched_objects_cache", None)
    if isinstance(cache, dict) and relation in cache:
        return list(cache[relation])
    return None


def _quotes_for_request(quote_request) -> list[Any]:
    rows = _prefetched(quote_request, "quotes")
    if rows is not None:
        return rows
    try:
        return list(quote_request.quotes.all())
    except Exception:
        return []


def _managed_jobs_for_request(quote_request) -> list[Any]:
    rows = _prefetched(quote_request, "managed_jobs")
    if rows is not None:
        return rows
    try:
        return list(quote_request.managed_jobs.all())
    except Exception:
        return []


def _has_paid_job(quote_request) -> bool:
    if quote_request is None:
        return False
    for job in _managed_jobs_for_request(quote_request):
        if str(getattr(job, "payment_status", "") or "").lower() in PAID_PAYMENT_STATUSES:
            return True
    return False


def _quote_status(quote) -> str:
    raw = str(getattr(quote, "status", "") or "").lower()
    if str(getattr(quote, "client_quote_status", "") or "").lower() == "superseded":
        return "expired"
    if raw != "accepted" and bool(getattr(quote, "is_expired", False)):
        return "expired"
    return raw


def _latest_quote_for_request(quote_request):
    """Newest non-pending offer, preferring an accepted one.

    Acceptance rejects sibling offers; preferring the accepted row keeps a
    paid-awaiting request on ``pay_quote`` even if a rejected sibling has a
    later creation timestamp.
    """
    if quote_request is None:
        return None, ""
    candidates = [
        quote
        for quote in _quotes_for_request(quote_request)
        if str(getattr(quote, "status", "") or "").lower() != "pending"
    ]
    if not candidates:
        return None, ""
    non_superseded = [
        quote
        for quote in candidates
        if str(getattr(quote, "client_quote_status", "") or "").lower() != "superseded"
    ]
    pool = non_superseded or candidates
    accepted = [quote for quote in pool if _quote_status(quote) == "accepted"]
    sort_key = lambda q: (getattr(q, "created_at", None), getattr(q, "id", 0) or 0)
    latest = max(accepted or pool, key=sort_key)
    return latest, _quote_status(latest)


def _request_terminal_status(status: str) -> bool:
    return status in TERMINAL_REQUEST_STATUSES


def _buyer_target_for_request(quote_request) -> str | None:
    if quote_request is None:
        return None
    return f"/app/buyer/orders/{quote_request.id}?type=request"


def _manager_target_for_request(quote_request) -> str | None:
    if quote_request is None:
        return None
    return f"/app/manager/quotes/{quote_request.id}"


def _target_for_request(quote_request, owner_role: str, viewer_role: str) -> str | None:
    if owner_role != viewer_role or owner_role == "none":
        return None
    if viewer_role == "buyer":
        return _buyer_target_for_request(quote_request)
    if viewer_role == "manager":
        return _manager_target_for_request(quote_request)
    return None


def _step_for_owner(
    *,
    owner_role: str,
    viewer_role: str,
    key: str,
    owner_label: str,
    waiting_label: str,
    target: str | None,
    due_at=None,
    waiting_since=None,
    now=None,
) -> dict[str, Any]:
    label = owner_label if owner_role == viewer_role else waiting_label
    return _step(
        owner_role=owner_role,
        viewer_role=viewer_role,
        key=key,
        label=label,
        target=target if owner_role == viewer_role else None,
        due_at=due_at,
        waiting_since=waiting_since,
        now=now,
    )


def _none_step(*, viewer_role: str, due_at=None, now=None) -> dict[str, Any]:
    return _step(
        owner_role="none",
        viewer_role=viewer_role,
        key="none",
        label="No action needed",
        target=None,
        due_at=due_at,
        now=now,
    )


def _request_step(quote_request, *, viewer_role: str, now=None) -> dict[str, Any]:
    viewer_role = _normalize_viewer_role(viewer_role)
    now = now or timezone.now()
    request_status = str(getattr(quote_request, "status", "") or "").lower()
    latest, latest_status = _latest_quote_for_request(quote_request)
    latest_due = getattr(latest, "expires_at", None) if latest is not None else None
    request_target = _buyer_target_for_request(quote_request)

    # Terminal paid-with-a-job applies to every quote shape.
    if _has_paid_job(quote_request):
        return _none_step(viewer_role=viewer_role, due_at=latest_due or getattr(quote_request, "due_date", None), now=now)

    # An accepted offer awaiting payment owns the buyer, even though acceptance
    # closes the request row. Cancelled/rejected/expired stays terminal.
    if latest_status == "accepted" and request_status not in {"cancelled", "rejected", "expired"}:
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="pay_quote",
            owner_label="Pay to start",
            waiting_label="Waiting on payment",
            target=request_target,
            due_at=latest_due,
            waiting_since=(
                getattr(latest, "accepted_at", None)
                or getattr(latest, "sent_at", None)
                or getattr(latest, "updated_at", None)
            ),
            now=now,
        )

    # Terminal request or terminal latest offer: no owner and no dot.
    if _request_terminal_status(request_status) or latest_status in TERMINAL_RESPONSE_STATUSES:
        return _none_step(viewer_role=viewer_role, due_at=latest_due, now=now)

    if latest is None:
        # Accepted request without a stored offer (legacy/imported rows).
        if request_status == "accepted":
            return _step_for_owner(
                owner_role="buyer",
                viewer_role=viewer_role,
                key="pay_quote",
                owner_label="Pay to start",
                waiting_label="Waiting on payment",
                target=request_target,
                due_at=getattr(quote_request, "due_date", None),
                waiting_since=getattr(quote_request, "updated_at", None)
                or getattr(quote_request, "created_at", None),
                now=now,
            )
        if request_status == "draft":
            return _step_for_owner(
                owner_role="buyer",
                viewer_role=viewer_role,
                key="continue_quote",
                owner_label="Continue your quote",
                waiting_label="Waiting on the client",
                target=request_target,
                waiting_since=getattr(quote_request, "created_at", None),
                now=now,
            )
        # Submitted / viewed / awaiting shop action with no sent quote.
        return _step_for_owner(
            owner_role="manager",
            viewer_role=viewer_role,
            key="prepare_quote",
            owner_label="Prepare and send the quote",
            waiting_label="Waiting on your manager" if viewer_role == "buyer" else "Waiting on the manager",
            target=_manager_target_for_request(quote_request),
            waiting_since=(
                getattr(quote_request, "created_at", None)
                or getattr(quote_request, "updated_at", None)
            ),
            now=now,
        )

    if latest_status in ACTIVE_SENT_STATUSES:
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            owner_label="Review the quote",
            waiting_label="Waiting on the client",
            target=request_target,
            due_at=latest_due,
            waiting_since=(
                getattr(latest, "sent_at", None)
                or getattr(latest, "created_at", None)
            ),
            now=now,
        )

    return _none_step(viewer_role=viewer_role, due_at=latest_due, now=now)


def _quote_step(quote, *, viewer_role: str, now=None) -> dict[str, Any]:
    viewer_role = _normalize_viewer_role(viewer_role)
    now = now or timezone.now()
    quote_request = getattr(quote, "quote_request", None)
    status = _quote_status(quote)
    due_at = getattr(quote, "expires_at", None)
    request_target = _buyer_target_for_request(quote_request)
    manager_target = _manager_target_for_request(quote_request)

    if quote_request is not None and _has_paid_job(quote_request):
        return _none_step(viewer_role=viewer_role, due_at=due_at, now=now)

    request_status = str(getattr(quote_request, "status", "") or "").lower()
    hard_terminal_request = request_status in {"cancelled", "rejected", "expired"}
    accepted = (status == "accepted" and not hard_terminal_request) or (
        request_status == "accepted" and status not in TERMINAL_RESPONSE_STATUSES
    )
    if accepted:
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="pay_quote",
            owner_label="Pay to start",
            waiting_label="Waiting on payment",
            target=request_target,
            due_at=due_at or getattr(quote_request, "due_date", None),
            waiting_since=(
                getattr(quote, "accepted_at", None)
                or getattr(quote, "sent_at", None)
                or getattr(quote, "updated_at", None)
            ),
            now=now,
        )
    if status in TERMINAL_RESPONSE_STATUSES or (
        quote_request is not None and _request_terminal_status(request_status)
    ):
        return _none_step(viewer_role=viewer_role, due_at=due_at, now=now)
    if status == "pending":
        return _step_for_owner(
            owner_role="manager",
            viewer_role=viewer_role,
            key="prepare_quote",
            owner_label="Prepare and send the quote",
            waiting_label="Waiting on your manager" if viewer_role == "buyer" else "Waiting on the manager",
            target=manager_target,
            waiting_since=getattr(quote, "created_at", None) or getattr(quote, "updated_at", None),
            now=now,
        )
    if status in ACTIVE_SENT_STATUSES:
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            owner_label="Review the quote",
            waiting_label="Waiting on the client",
            target=request_target,
            due_at=due_at,
            waiting_since=getattr(quote, "sent_at", None) or getattr(quote, "created_at", None),
            now=now,
        )
    return _none_step(viewer_role=viewer_role, due_at=due_at, now=now)


def _calculator_step(calculator_quote, *, viewer_role: str, now=None) -> dict[str, Any]:
    viewer_role = _normalize_viewer_role(viewer_role)
    now = now or timezone.now()
    status = str(getattr(calculator_quote, "status", "") or "").lower()
    due_at = getattr(calculator_quote, "expires_at", None)
    quote_request = getattr(calculator_quote, "quote_request", None)
    if quote_request is None and getattr(calculator_quote, "quote_request_id", None):
        # Select_related normally loads it; tolerate an unloaded relation.
        try:
            quote_request = calculator_quote.quote_request
        except Exception:
            quote_request = None
    request_target = _buyer_target_for_request(quote_request)
    if str(status) in CALCULATOR_TERMINAL_STATUSES or status == "paid":
        return _none_step(viewer_role=viewer_role, due_at=due_at, now=now)
    if quote_request is not None and _has_paid_job(quote_request):
        return _none_step(viewer_role=viewer_role, due_at=due_at, now=now)
    if status == "draft":
        if viewer_role == "manager":
            target = (
                f"/app/manager/quotes/{quote_request.id}"
                if quote_request is not None
                else "/app/manager#manager-calculator"
            )
        else:
            target = None
        return _step_for_owner(
            owner_role="manager",
            viewer_role=viewer_role,
            key="send_quote",
            owner_label="Send the quote",
            waiting_label="Waiting on your manager" if viewer_role == "buyer" else "Waiting on the manager",
            target=target,
            waiting_since=(
                getattr(calculator_quote, "created_at", None)
                or getattr(calculator_quote, "updated_at", None)
            ),
            now=now,
        )
    if status in {"sent", "viewed"}:
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            owner_label="Review the quote",
            waiting_label="Waiting on the client",
            target=request_target,
            due_at=due_at,
            waiting_since=(
                getattr(calculator_quote, "sent_at", None)
                or getattr(calculator_quote, "created_at", None)
            ),
            now=now,
        )
    if status == "accepted":
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="pay_quote",
            owner_label="Pay to start",
            waiting_label="Waiting on payment",
            target=request_target,
            due_at=due_at,
            waiting_since=(
                getattr(calculator_quote, "accepted_at", None)
                or getattr(calculator_quote, "sent_at", None)
                or getattr(calculator_quote, "updated_at", None)
            ),
            now=now,
        )
    return _none_step(viewer_role=viewer_role, due_at=due_at, now=now)


def _draft_step(draft, *, viewer_role: str, now=None) -> dict[str, Any]:
    viewer_role = _normalize_viewer_role(viewer_role)
    now = now or timezone.now()
    status = str(getattr(draft, "status", "") or "").lower()
    if status == "archived":
        return _none_step(viewer_role=viewer_role, now=now)
    target = f"/app/buyer/orders/{draft.id}"
    if status == "sent":
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            owner_label="Review the quote",
            waiting_label="Waiting on the client",
            target=target,
            waiting_since=getattr(draft, "updated_at", None) or getattr(draft, "created_at", None),
            now=now,
        )
    return _step_for_owner(
        owner_role="buyer",
        viewer_role=viewer_role,
        key="continue_quote",
        owner_label="Continue your quote",
        waiting_label="Waiting on the client",
        target=target,
        waiting_since=getattr(draft, "created_at", None),
        now=now,
    )


def _status_step(canonical_status: str, *, viewer_role: str, now=None) -> dict[str, Any]:
    viewer_role = _normalize_viewer_role(viewer_role)
    now = now or timezone.now()
    status = str(canonical_status or "").strip().lower()
    # Kept for callers of the old status-only helper. The real projections
    # delegate with the actual subject so rows cannot disagree.
    if status == "draft":
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="continue_quote",
            owner_label="Continue your quote",
            waiting_label="Waiting on the client",
            target=None,
            now=now,
        )
    if status == "sent":
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            owner_label="Review the quote",
            waiting_label="Waiting on the client",
            target=None,
            now=now,
        )
    if status == "accepted":
        return _step_for_owner(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="pay_quote",
            owner_label="Pay to start",
            waiting_label="Waiting on payment",
            target=None,
            now=now,
        )
    return _none_step(viewer_role=viewer_role, now=now)


def resolve_quote_next_step(
    *,
    quote_request=None,
    calculator_quote=None,
    quote=None,
    calculator_draft=None,
    viewer_role: str = "buyer",
    now=None,
    status: str | None = None,
) -> dict[str, Any]:
    """Return the one owner + next action for any quote-shaped row."""
    viewer_role = _normalize_viewer_role(viewer_role)
    if calculator_quote is not None:
        return _calculator_step(calculator_quote, viewer_role=viewer_role, now=now)
    if quote_request is not None:
        return _request_step(quote_request, viewer_role=viewer_role, now=now)
    if quote is not None:
        return _quote_step(quote, viewer_role=viewer_role, now=now)
    if calculator_draft is not None:
        return _draft_step(calculator_draft, viewer_role=viewer_role, now=now)
    if status is not None:
        return _status_step(status, viewer_role=viewer_role, now=now)
    raise ValueError("A quote request, quote, calculator quote or draft is required.")
