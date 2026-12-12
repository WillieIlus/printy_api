"""One quote-level next-step projection, shaped like jobs.action_resolver.

Quote rows have no managed job yet, so they cannot use ``resolve_next_step``.
This module answers the same three questions for a quote request or a manager
calculator quote: who owns the next move, what is that move, and since when.
It is read-only and adds no endpoint, model or migration.
"""
from __future__ import annotations

from typing import Any

from django.utils import timezone

from jobs.action_resolver import _overdue_level

PAID_PAYMENT_STATUSES = ("confirmed", "release_ready", "payout_on_hold", "released")
TERMINAL_REQUEST_STATUSES = {"closed", "cancelled", "rejected", "expired"}
TERMINAL_RESPONSE_STATUSES = {"rejected", "declined", "expired"}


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


def _request_step(quote_request, *, viewer_role: str, now=None) -> dict[str, Any]:
    from quotes.choices import QuoteOfferStatus

    now = now or timezone.now()
    request_status = str(getattr(quote_request, "status", "") or "").lower()
    latest = (
        quote_request.quotes.exclude(status=QuoteOfferStatus.PENDING)
        .order_by("-created_at", "-id")
        .first()
    )
    latest_status = str(getattr(latest, "status", "") or "").lower()

    if request_status in TERMINAL_REQUEST_STATUSES or latest_status in TERMINAL_RESPONSE_STATUSES:
        return _step(
            owner_role="none",
            viewer_role=viewer_role,
            key="none",
            label="No action needed",
            target=None,
            due_at=getattr(latest, "expires_at", None),
            now=now,
        )

    if latest is None:
        manager_target = f"/app/manager/quotes/{quote_request.id}"
        return _step(
            owner_role="manager",
            viewer_role=viewer_role,
            key="prepare_quote",
            label="Prepare and send the quote",
            target=manager_target if viewer_role == "manager" else None,
            waiting_since=getattr(quote_request, "created_at", None)
            or getattr(quote_request, "updated_at", None),
            now=now,
        )

    due_at = getattr(latest, "expires_at", None)
    buyer_target = f"/app/buyer/orders/{quote_request.id}?type=request"

    if latest_status == QuoteOfferStatus.ACCEPTED:
        paid = quote_request.managed_jobs.filter(
            payment_status__in=PAID_PAYMENT_STATUSES
        ).exists()
        if paid:
            return _step(
                owner_role="none",
                viewer_role=viewer_role,
                key="none",
                label="No action needed",
                target=None,
                due_at=due_at,
                now=now,
            )
        return _step(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="pay_quote",
            label="Pay to start" if viewer_role == "buyer" else "Waiting on payment",
            target=buyer_target if viewer_role == "buyer" else None,
            due_at=due_at,
            waiting_since=getattr(latest, "accepted_at", None)
            or getattr(latest, "sent_at", None)
            or getattr(latest, "updated_at", None),
            now=now,
        )

    if latest_status in {
        QuoteOfferStatus.SENT,
        QuoteOfferStatus.MODIFIED,
        QuoteOfferStatus.REVISED,
    }:
        return _step(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            label="Review the quote" if viewer_role == "buyer" else "Waiting on the client",
            target=buyer_target if viewer_role == "buyer" else None,
            due_at=due_at,
            waiting_since=getattr(latest, "sent_at", None)
            or getattr(latest, "created_at", None),
            now=now,
        )

    return _step(
        owner_role="none",
        viewer_role=viewer_role,
        key="none",
        label="No action needed",
        target=None,
        due_at=due_at,
        now=now,
    )


def _calculator_step(calculator_quote, *, viewer_role: str, now=None) -> dict[str, Any]:
    now = now or timezone.now()
    status = str(getattr(calculator_quote, "status", "") or "").lower()
    due_at = getattr(calculator_quote, "expires_at", None)

    if status in {"paid", "expired", "superseded"}:
        return _step(
            owner_role="none",
            viewer_role=viewer_role,
            key="none",
            label="No action needed",
            target=None,
            due_at=due_at,
            now=now,
        )
    if status == "draft":
        return _step(
            owner_role="manager",
            viewer_role=viewer_role,
            key="send_quote",
            label="Send the quote",
            target="/app/manager#manager-calculator" if viewer_role == "manager" else None,
            waiting_since=getattr(calculator_quote, "created_at", None)
            or getattr(calculator_quote, "updated_at", None),
            now=now,
        )
    if status in {"sent", "viewed"}:
        return _step(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="review_quote",
            label="Review the quote" if viewer_role == "buyer" else "Waiting on the client",
            target=None,
            due_at=due_at,
            waiting_since=getattr(calculator_quote, "sent_at", None)
            or getattr(calculator_quote, "created_at", None),
            now=now,
        )
    if status == "accepted":
        return _step(
            owner_role="buyer",
            viewer_role=viewer_role,
            key="pay_quote",
            label="Pay to start" if viewer_role == "buyer" else "Waiting on payment",
            target=None,
            due_at=due_at,
            waiting_since=getattr(calculator_quote, "accepted_at", None)
            or getattr(calculator_quote, "sent_at", None)
            or getattr(calculator_quote, "updated_at", None),
            now=now,
        )
    return _step(
        owner_role="none",
        viewer_role=viewer_role,
        key="none",
        label="No action needed",
        target=None,
        due_at=due_at,
        now=now,
    )


def resolve_quote_next_step(
    *,
    quote_request=None,
    calculator_quote=None,
    viewer_role: str = "buyer",
    now=None,
) -> dict[str, Any]:
    """Return the one owner + next action for a quote row."""
    if calculator_quote is not None:
        return _calculator_step(calculator_quote, viewer_role=viewer_role, now=now)
    if quote_request is None:
        raise ValueError("A quote request or calculator quote is required.")
    return _request_step(quote_request, viewer_role=viewer_role, now=now)
