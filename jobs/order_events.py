"""Append-only order handoff event log.

Every buyer-visible handoff (quote sent, artwork uploaded/reviewed, payment
confirmed, production update, dispatch) is written here in the same transaction
as the action that caused it. Receipts are created once per intended recipient
and are only updated for delivery and seen timestamps, never deleted.
"""
from __future__ import annotations

from typing import Iterable

from django.db.models import Q
from django.utils import timezone

from jobs.models import ManagedJob, OrderEvent, OrderEventReceipt

VALID_EVENT_TYPES = {value for value, _label in OrderEvent.EVENT_CHOICES}


def _dedupe_users(users: Iterable) -> list:
    seen: set = set()
    result = []
    for user in users:
        pk = getattr(user, "pk", None)
        if not pk or pk in seen:
            continue
        seen.add(pk)
        result.append(user)
    return result


def _printer_for_job(managed_job: ManagedJob):
    if managed_job.assigned_shop_id:
        return getattr(managed_job.assigned_shop, "owner", None)
    assignment = (
        managed_job.assignments.filter(reassigned_from__isnull=True)
        .select_related("assigned_shop__owner")
        .order_by("-id")
        .first()
    )
    return getattr(getattr(assignment, "assigned_shop", None), "owner", None)


def resolve_recipients(
    *,
    managed_job: ManagedJob | None = None,
    quote_request=None,
    quote=None,
    roles: Iterable[str] = (),
) -> list:
    """Resolve the users who should receive a handoff.

    ``roles`` is a subset of ``buyer``, ``manager`` and ``printer``. The same
    user is only returned once, and the caller filters out the actor.
    """
    wanted = set(roles or ())
    users: list = []
    job = managed_job
    request = quote_request or getattr(job, "source_quote_request", None)
    offer = quote or getattr(job, "source_quote", None)
    if request is None and offer is not None:
        request = getattr(offer, "quote_request", None)

    if "buyer" in wanted:
        if job is not None:
            users.append(job.client or job.created_by)
        elif request is not None:
            users.append(request.on_behalf_of or request.created_by)

    if "manager" in wanted:
        if job is not None:
            users.append(job.broker)
        if request is not None:
            users.append(request.assigned_manager or request.created_by_manager)
            linked_job = request.managed_jobs.order_by("-id").first()
            if linked_job is not None:
                users.append(linked_job.broker)
        users.append(getattr(request, "created_by_manager", None))

    if "printer" in wanted:
        if offer is not None and getattr(offer, "shop", None) is not None:
            users.append(offer.shop.owner)
        elif request is not None:
            latest_quote = request.quotes.select_related("shop__owner").order_by("-created_at", "-id").first()
            if latest_quote is not None and latest_quote.shop_id:
                users.append(latest_quote.shop.owner)
        if job is not None:
            users.append(_printer_for_job(job))

    return _dedupe_users(users)


def record_order_event(
    *,
    event_type: str,
    actor=None,
    actor_role: str = "",
    managed_job: ManagedJob | None = None,
    quote_request=None,
    quote=None,
    recipient_roles: Iterable[str] = (),
    recipient_users: Iterable = (),
    payload: dict | None = None,
) -> OrderEvent:
    """Write one append-only event plus one receipt per intended recipient."""
    if event_type not in VALID_EVENT_TYPES:
        raise ValueError(f"Unknown order event type: {event_type}")
    if managed_job is not None:
        quote_request = quote_request or managed_job.source_quote_request
        quote = quote or managed_job.source_quote
    elif quote is not None:
        quote_request = quote_request or getattr(quote, "quote_request", None)
    if managed_job is None and quote_request is None and quote is None:
        raise ValueError("An order event needs a managed job, quote request or quote anchor.")

    recipients = _dedupe_users(
        [
            *resolve_recipients(
                managed_job=managed_job,
                quote_request=quote_request,
                quote=quote,
                roles=recipient_roles,
            ),
            *recipient_users,
        ]
    )
    actor_id = getattr(actor, "pk", None)
    recipients = [user for user in recipients if getattr(user, "pk", None) != actor_id]

    event = OrderEvent.objects.create(
        managed_job=managed_job,
        quote_request=quote_request,
        quote=quote,
        event_type=event_type,
        actor=actor if actor_id else None,
        actor_role=actor_role or ("system" if actor_id is None else ""),
        payload=payload or {},
    )
    OrderEventReceipt.objects.bulk_create(
        [OrderEventReceipt(event=event, recipient=user) for user in recipients],
        ignore_conflicts=True,
    )
    return event


def order_events_for_job(managed_job: ManagedJob):
    query = Q(managed_job=managed_job)
    if managed_job.source_quote_request_id:
        query |= Q(quote_request_id=managed_job.source_quote_request_id)
    return (
        OrderEvent.objects.filter(query)
        .select_related("actor")
        .prefetch_related("receipts__recipient")
        .order_by("created_at", "id")
    )


def order_events_for_quote_request(quote_request):
    return (
        OrderEvent.objects.filter(quote_request=quote_request)
        .select_related("actor")
        .prefetch_related("receipts__recipient")
        .order_by("created_at", "id")
    )


def _display_name(user) -> str:
    if user is None:
        return ""
    return getattr(user, "name", "") or getattr(user, "email", "") or ""


def serialize_order_event(event: OrderEvent, viewer) -> dict:
    is_sender = bool(event.actor_id and getattr(viewer, "id", None) == event.actor_id)
    payload = dict(event.payload or {})
    payload["actor_is_viewer"] = is_sender
    receipts = []
    if is_sender:
        receipts = [
            {
                "recipient_user_id": receipt.recipient_id,
                "recipient_name": _display_name(receipt.recipient),
                "delivered_at": receipt.delivered_at.isoformat() if receipt.delivered_at else None,
                "seen_at": receipt.seen_at.isoformat() if receipt.seen_at else None,
            }
            for receipt in event.receipts.all()
        ]
    return {
        "id": event.id,
        "event_type": event.event_type,
        "actor_user_id": event.actor_id,
        "actor_role": event.actor_role,
        "actor_name": _display_name(event.actor),
        "created_at": event.created_at.isoformat(),
        "payload": payload,
        "is_sender": is_sender,
        "receipts": receipts,
    }


def mark_delivered_for_viewer(event_ids, viewer) -> int:
    """Set delivered_at once for this viewer's receipts (never for senders)."""
    if not event_ids:
        return 0
    return (
        OrderEventReceipt.objects.filter(
            event_id__in=event_ids,
            recipient=viewer,
            delivered_at__isnull=True,
        )
        .exclude(event__actor_id=getattr(viewer, "id", None))
        .update(delivered_at=timezone.now())
    )


def mark_seen_for_viewer(event_ids, viewer) -> int:
    if not event_ids:
        return 0
    return OrderEventReceipt.objects.filter(
        event_id__in=event_ids,
        recipient=viewer,
        seen_at__isnull=True,
    ).update(seen_at=timezone.now())
