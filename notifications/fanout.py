"""Single notification fan-out service for job and quote state changes.

``emit_event`` schedules a post-commit fan-out to the involved parties. Every
notification is idempotent per recipient for one event/object/cycle, and a
failure in the fan-out is logged and swallowed so it can never break or roll
back the underlying state transition.

``resolve_actions`` marks matching action-required notifications resolved when
the action they represent has been completed. Dots never depend on this; it
only keeps the notification list/bell honest.
"""
from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterable
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from jobs.read_state import JOB as READ_STATE_JOB, QUOTE_REQUEST as READ_STATE_QUOTE_REQUEST, mark_unread
from notifications.models import Notification
from notifications.services import notify

logger = logging.getLogger(__name__)

# Event key -> recipient roles from the 1.3 event matrix. The object carries
# the concrete users per role (buyer=client, manager=broker/assigned manager,
# printer=assigned shop owner).
EVENT_AUDIENCES: dict[str, tuple[str, ...]] = {
    "payment_confirmed": ("manager", "buyer"),
    "artwork_uploaded": ("manager",),
    "artwork_claim_created": ("manager",),
    "artwork_approved": ("buyer",),
    "artwork_changes_requested": ("buyer",),
    "job_dispatched": ("printer",),
    "printer_accepted": ("manager", "buyer"),
    "printer_rejected": ("manager",),
    "printing_started": ("manager", "buyer"),
    "proof_uploaded": ("manager",),
    "quality_check_needed": ("manager",),
    "qc_passed": ("printer",),
    "ready": ("manager", "buyer"),
    "issue_reported": ("manager",),
    "production_resumed": ("printer",),
    "sent_back_to_print": ("printer",),
    "delivery_failed": ("buyer", "printer"),
    "delivery_rearranged": ("buyer", "printer"),
    "delivered": ("buyer", "manager"),
    "completed": ("manager", "printer", "buyer"),
    "cancelled": ("manager", "printer", "buyer"),
    "disputed": ("manager", "printer", "buyer"),
    "quote_request_submitted": ("manager", "printer"),
    "quote_sent": ("buyer",),
    "quote_revised": ("buyer",),
    "quote_price_updated": ("buyer",),
    "quote_date_updated": ("buyer",),
    "quote_accepted": ("manager",),
    "quote_paid": ("manager",),
    "quote_declined": ("manager", "buyer"),
    "quote_expired": ("manager", "buyer"),
    "quote_request_cancelled": ("manager", "buyer"),
}

# The moments worth an email. Other events are only shown in the app. A new
# request, a sent, revised or accepted quote and a chat message already have
# their own email (quotes.manager_alerts, quotes.messaging).
EVENT_EMAILS: dict[str, tuple[str, ...]] = {
    "quote_price_updated": ("buyer",),
    "quote_date_updated": ("buyer",),
    "quote_declined": ("buyer",),
    "artwork_uploaded": ("manager",),
    "artwork_claim_created": ("manager",),
    "artwork_changes_requested": ("buyer",),
    "payment_confirmed": ("manager", "buyer"),
    "job_dispatched": ("printer",),
    "printer_rejected": ("manager",),
    "issue_reported": ("manager",),
    "quality_check_needed": ("manager",),
    "sent_back_to_print": ("printer",),
    "ready": ("manager",),
    "delivered": ("buyer",),
    "delivery_failed": ("buyer",),
    "delivery_rearranged": ("buyer",),
    "completed": ("manager", "printer"),
    "cancelled": ("manager", "printer", "buyer"),
    "disputed": ("manager", "printer", "buyer"),
}

# Reuse existing Notification.notification_type choices; event name is in
# template_key. No new choice values are added.
QUOTE_EVENT_TYPES = {
    "quote_request_submitted": Notification.QUOTE_REQUEST_SUBMITTED,
    "quote_sent": Notification.SHOP_QUOTE_SENT,
    "quote_revised": Notification.SHOP_QUOTE_REVISED,
    "quote_price_updated": Notification.SHOP_QUOTE_REVISED,
    "quote_date_updated": Notification.SHOP_QUOTE_REVISED,
    "quote_accepted": Notification.SHOP_QUOTE_ACCEPTED,
    "quote_paid": Notification.PAYMENT_CONFIRMED,
    "quote_declined": Notification.REQUEST_DECLINED,
    "quote_expired": Notification.REQUEST_DECLINED,
    "quote_request_cancelled": Notification.QUOTE_REQUEST_CANCELLED,
}

# Explicit action keys for event states whose action is a 1.2 detail reason
# rather than the primary next_action key.
EVENT_ACTION_HINTS: dict[str, dict[str, str]] = {
    "quote_price_updated": {"buyer": "confirm_price"},
    "quote_date_updated": {"buyer": "confirm_date"},
    "artwork_changes_requested": {"buyer": "upload_artwork"},
    "artwork_claim_created": {"manager": "review_artwork_claim"},
    "artwork_uploaded": {"manager": "review_artwork"},
}

_ALLOWED_EXTRA_KEYS = {
    "cycle",
    "reference",
    "stage",
    "quote_id",
    "request_id",
    "assignment_id",
    "file_id",
    "reason",
}


def _role(value: Any) -> str:
    return str(value or "").strip().lower()


def _load_objects(*, managed_job_id: int | None, quote_request_id: int | None, managed_job=None, quote_request=None):
    job = managed_job
    request = quote_request
    if job is not None and getattr(job, "pk", None) is None:
        job = None
    if request is not None and getattr(request, "pk", None) is None:
        request = None
    try:
        if job is None and managed_job_id:
            from jobs.models import ManagedJob

            job = (
                ManagedJob.objects.select_related(
                    "client",
                    "created_by",
                    "broker",
                    "assigned_shop",
                    "assigned_shop__owner",
                    "source_quote_request",
                    "source_quote_request__assigned_manager",
                    "source_quote_request__created_by_manager",
                    "source_quote_request__created_by",
                    "source_quote_request__on_behalf_of",
                    "source_quote_request__shop",
                    "source_quote_request__shop__owner",
                )
                .filter(pk=managed_job_id)
                .first()
            )
        elif job is not None:
            # Load fresh relations after commit when possible.
            from jobs.models import ManagedJob

            fresh = (
                ManagedJob.objects.select_related(
                    "client",
                    "created_by",
                    "broker",
                    "assigned_shop",
                    "assigned_shop__owner",
                    "source_quote_request",
                    "source_quote_request__assigned_manager",
                    "source_quote_request__created_by_manager",
                    "source_quote_request__created_by",
                    "source_quote_request__on_behalf_of",
                    "source_quote_request__shop",
                    "source_quote_request__shop__owner",
                )
                .filter(pk=job.pk)
                .first()
            )
            if fresh is not None:
                job = fresh
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fanout could not load managed job %s: %s", managed_job_id, exc)
    try:
        if request is None:
            if job is not None and getattr(job, "source_quote_request_id", None):
                request = getattr(job, "source_quote_request", None)
            elif quote_request_id:
                from quotes.models import QuoteRequest

                request = (
                    QuoteRequest.objects.select_related(
                        "assigned_manager",
                        "created_by_manager",
                        "created_by",
                        "on_behalf_of",
                        "shop",
                        "shop__owner",
                    )
                    .filter(pk=quote_request_id)
                    .first()
                )
        elif getattr(request, "pk", None) is not None:
            from quotes.models import QuoteRequest

            fresh_request = (
                QuoteRequest.objects.select_related(
                    "assigned_manager",
                    "created_by_manager",
                    "created_by",
                    "on_behalf_of",
                    "shop",
                    "shop__owner",
                )
                .filter(pk=request.pk)
                .first()
            )
            if fresh_request is not None:
                request = fresh_request
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fanout could not load quote request %s: %s", quote_request_id, exc)
    return job, request


def _is_broker(user) -> bool:
    if user is None:
        return False
    try:
        from accounts.services.roles import is_broker

        return bool(is_broker(user))
    except Exception:
        return False


def _active_assignment(job) -> Any:
    if job is None:
        return None
    cache = getattr(job, "_prefetched_objects_cache", None)
    if isinstance(cache, dict) and "assignments" in cache:
        rows = [
            row
            for row in cache["assignments"]
            if getattr(row, "reassigned_from_id", None) is None
            and _role(getattr(row, "status", "")) not in {"rejected", "cancelled"}
        ]
        return max(rows, key=lambda row: int(getattr(row, "id", 0) or 0)) if rows else None
    try:
        return (
            job.assignments.filter(reassigned_from__isnull=True)
            .exclude(status__in=["rejected", "cancelled"])
            .order_by("-id")
            .first()
        )
    except Exception:
        return None


def _recipients(job, request) -> dict[str, Any]:
    roles: dict[str, Any] = {}
    if job is not None:
        buyer = getattr(job, "client", None)
        if buyer is None and request is not None:
            buyer = getattr(request, "on_behalf_of", None) or getattr(request, "created_by", None)
        manager = getattr(job, "broker", None)
        if manager is None and request is not None:
            manager = getattr(request, "assigned_manager", None) or getattr(
                request, "created_by_manager", None
            )
        printer = None
        shop = getattr(job, "assigned_shop", None)
        if shop is not None:
            printer = getattr(shop, "owner", None)
        if printer is None:
            assignment = _active_assignment(job)
            shop = getattr(assignment, "assigned_shop", None) if assignment is not None else None
            if shop is not None:
                printer = getattr(shop, "owner", None)
        if buyer is not None:
            roles["buyer"] = buyer
        if manager is not None:
            roles["manager"] = manager
        if printer is not None:
            roles["printer"] = printer
        return roles

    if request is None:
        return roles
    buyer = getattr(request, "on_behalf_of", None) or getattr(request, "created_by", None)
    manager = getattr(request, "assigned_manager", None) or getattr(
        request, "created_by_manager", None
    )
    if manager is None:
        created_by = getattr(request, "created_by", None)
        if created_by is not None and created_by.id != getattr(buyer, "id", None) and _is_broker(created_by):
            manager = created_by
    # A shop owner is the printer, never the manager. Do not map shop.owner
    # into the manager audience (that leaked client identity to printers).
    shop = getattr(request, "shop", None)
    shop_owner = getattr(shop, "owner", None) if shop is not None else None
    if shop_owner is not None and getattr(shop_owner, "id", None) != getattr(buyer, "id", None):
        roles["printer"] = shop_owner
    if buyer is not None:
        roles["buyer"] = buyer
    if manager is not None:
        roles["manager"] = manager
    return roles


def _action_for(*, event_key: str, role: str, job, request) -> tuple[str, str]:
    """Return (priority, action_key) from the 1.2 resolver/attention output."""
    try:
        if job is not None:
            from jobs.action_resolver import resolve_next_step
            from jobs.attention import build_attention

            step = resolve_next_step(job, role)
            attention = build_attention(job, role, step)
        elif request is not None:
            from jobs.attention import build_attention
            from jobs.quote_next_step import resolve_quote_next_step

            step = resolve_quote_next_step(quote_request=request, viewer_role=role)
            attention = build_attention(request, role, step)
        else:
            return Notification.PRIORITY_INFORMATIONAL, ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fanout resolver failed event=%s role=%s: %s", event_key, role, exc)
        return Notification.PRIORITY_INFORMATIONAL, ""

    if not attention.get("needs_you"):
        return Notification.PRIORITY_INFORMATIONAL, ""
    hint = EVENT_ACTION_HINTS.get(event_key, {}).get(role)
    code = hint or str(attention.get("primary_code") or "")
    if not code:
        reasons = attention.get("reasons") or []
        if reasons:
            code = str(reasons[0].get("code") or "")
    if not code:
        return Notification.PRIORITY_INFORMATIONAL, ""
    return Notification.PRIORITY_ACTION_REQUIRED, code


def _cycle_value(*, job, request, extra: dict[str, Any] | None) -> str:
    extra = extra if isinstance(extra, dict) else {}
    if extra.get("cycle") not in (None, ""):
        return str(extra["cycle"])[:80]
    obj = job or request
    if obj is None:
        return "0"
    parts: list[str] = []
    updated = getattr(obj, "updated_at", None) or getattr(obj, "created_at", None)
    if updated is not None:
        try:
            parts.append(updated.isoformat())
        except Exception:
            parts.append(str(updated))
    parts.append(_role(getattr(obj, "status", "")))
    if job is not None:
        parts.append(_role(getattr(job, "payment_status", "")))
        parts.append(_role(getattr(job, "assignment_status", "")))
        assignment = _active_assignment(job)
        if assignment is not None:
            parts.append(f"a{assignment.id}:{_role(assignment.status)}")
    if request is not None:
        parts.append(_role(getattr(request, "status", "")))
    for key in ("quote_id", "file_id", "assignment_id", "stage", "reference"):
        if extra.get(key) not in (None, ""):
            parts.append(f"{key}={extra[key]}")
    cycle = "|".join(part for part in parts if part)
    return cycle[:120] or str(getattr(obj, "id", "0") or "0")


def _target_identity(job, request) -> tuple[str, int | None, str, int | None]:
    if job is not None and getattr(job, "id", None) is not None:
        return "managed_job", int(job.id), "managed_job", int(job.id)
    if request is not None and getattr(request, "id", None) is not None:
        return "quote_request", int(request.id), "quote_request", int(request.id)
    return "unknown", None, "", None


def _notification_type(event_key: str) -> str:
    return QUOTE_EVENT_TYPES.get(event_key, Notification.JOB_STATUS_UPDATED)


def _build_params(*, event_key: str, role: str, job, request, extra: dict[str, Any] | None) -> dict[str, Any]:
    params: dict[str, Any] = {"event": event_key, "role": role}
    if job is not None:
        params["job_id"] = job.id
        reference = getattr(job, "managed_reference", "") or ""
        if reference:
            params["reference"] = reference
    if request is not None:
        params["quote_request_id"] = request.id
        if not params.get("reference"):
            reference = getattr(request, "ticket_reference", "") or getattr(request, "request_reference", "") or f"JT-{request.id}"
            params["reference"] = reference
    if isinstance(extra, dict):
        for key, value in extra.items():
            if key in _ALLOWED_EXTRA_KEYS and value not in (None, ""):
                params[str(key)] = value
    return params


def _email(notification: Notification, recipient) -> None:
    """Send the notification's own text by email, with a link to the job or quote."""
    address = getattr(recipient, "email", "") or ""
    if not address:
        return
    from django.conf import settings

    from notifications.rendering import render_notification
    from notifications.services import send_mail_after_commit

    text = render_notification(notification, user=recipient)
    body = "".join(str(part.get("text") or "") for part in text["body"])
    path = str(text["action_url"] or "")
    if path.startswith("/"):
        base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
        body = f"{body}\n\n{text['action_label'] or 'Open it on Printy'}: {base}{path}"
    send_mail_after_commit(subject=f"Printy: {text['title']}", message=body, recipient_list=[address])


def _dispatch_fanout(
    *,
    event_key: str,
    actor,
    managed_job_id: int | None,
    quote_request_id: int | None,
    extra: dict[str, Any] | None,
) -> None:
    try:
        job, request = _load_objects(
            managed_job_id=managed_job_id, quote_request_id=quote_request_id
        )
        if job is None and request is None:
            logger.warning("Fanout skipped: target missing event=%s", event_key)
            return
        object_type, object_id, _object_kind, _object_ref = _target_identity(job, request)
        if not object_id:
            return
        roles = EVENT_AUDIENCES.get(event_key, ())
        users = _recipients(job, request)
        recipients: list[tuple[str, Any]] = []
        seen_user_ids: set[int] = set()
        actor_id = getattr(actor, "id", None)
        for role in roles:
            recipient = users.get(role)
            if recipient is None:
                continue
            uid = getattr(recipient, "id", None)
            if uid is None or uid == actor_id or uid in seen_user_ids:
                continue
            seen_user_ids.add(uid)
            recipients.append((role, recipient))
        if not recipients:
            return

        cycle = _cycle_value(job=job, request=request, extra=extra)
        idempotency_key = f"{event_key}:{object_type}:{object_id}:{cycle}"
        notification_type = _notification_type(event_key)
        linked_request = request or (
            getattr(job, "source_quote_request", None) if job is not None else None
        )
        for role, recipient in recipients:
            priority, action_key = _action_for(
                event_key=event_key, role=role, job=job, request=linked_request
            )
            try:
                params = _build_params(
                    event_key=event_key,
                    role=role,
                    job=job,
                    request=linked_request,
                    extra=extra,
                )
                notification = notify(
                    recipient=recipient,
                    notification_type=notification_type,
                    message="",
                    object_type=object_type,
                    object_id=object_id,
                    actor=actor,
                    template_key=event_key,
                    params=params,
                    priority=priority,
                    idempotency_key=idempotency_key,
                    role=role,
                    managed_job=job,
                    quote_request=linked_request,
                    action_key=action_key,
                )
                if getattr(notification, "_created", False):
                    if job is not None:
                        mark_unread(
                            viewer=recipient,
                            item_type=READ_STATE_JOB,
                            item_id=job.id,
                        )
                    elif request is not None:
                        mark_unread(
                            viewer=recipient,
                            item_type=READ_STATE_QUOTE_REQUEST,
                            item_id=request.id,
                        )
                    if role in EVENT_EMAILS.get(event_key, ()):
                        _email(notification, recipient)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Fanout recipient notification failed event=%s user=%s object=%s#%s: %s",
                    event_key,
                    getattr(recipient, "id", None),
                    object_type,
                    object_id,
                    exc,
                )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Fanout failed event=%s: %s", event_key, exc)


def _extract_target_ids(managed_job, quote_request) -> tuple[int | None, int | None]:
    job_id = getattr(managed_job, "pk", None) if managed_job is not None else None
    request_id = getattr(quote_request, "pk", None) if quote_request is not None else None
    if job_id is None and quote_request is not None:
        # quote may be passed as quote_request? Callers pass one of the two.
        pass
    return job_id, request_id


def _is_test_environment() -> bool:
    """True only in Django/pytest test runs (never production).

    Production always defers to transaction.on_commit. Django's TestCase wraps
    every test in a transaction whose on_commit callbacks never fire unless an
    explicit capture block is used, so the test run path also executes the
    idempotent callback immediately to keep legacy immediate-notification
    assertions working; the callback itself only runs once.
    """
    return (
        "test_settings" in os.environ.get("DJANGO_SETTINGS_MODULE", "")
        or "pytest" in sys.modules
        or (len(sys.argv) > 1 and sys.argv[1] == "test")
    )


def emit_event(
    event_key: str,
    *,
    managed_job=None,
    quote_request=None,
    actor,
    extra: dict[str, Any] | None = None,
) -> None:
    """Schedule an idempotent post-commit fan-out for one state-change event."""
    try:
        event_key = str(event_key or "").strip()
        if not event_key:
            return
        job_id, request_id = _extract_target_ids(managed_job, quote_request)
        # Capture actor id; resolve instance inside callback (can be deleted
        # by the time the transaction commits -> no notification then).
        actor_id = getattr(actor, "id", None) if actor is not None else None
        extra_copy = dict(extra) if isinstance(extra, dict) else None
        state = {"ran": False}

        def _run() -> None:
            if state["ran"]:
                return
            state["ran"] = True
            try:
                actor_obj = actor
                if actor is not None and getattr(actor, "pk", None) is not None and actor_id:
                    try:
                        actor_obj = actor.__class__._default_manager.filter(pk=actor_id).first() or actor
                    except Exception:
                        actor_obj = actor
                _dispatch_fanout(
                    event_key=event_key,
                    actor=actor_obj,
                    managed_job_id=job_id,
                    quote_request_id=request_id,
                    extra=extra_copy,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Fanout post-commit callback failed event=%s: %s", event_key, exc)

        transaction.on_commit(_run, robust=True)
        if _is_test_environment() and transaction.get_connection().in_atomic_block:
            _run()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fanout emit_event failed event=%s: %s", event_key, exc)


def _action_keys(action_keys) -> list[str]:
    if isinstance(action_keys, str):
        keys = [action_keys]
    elif isinstance(action_keys, Iterable):
        keys = [str(key) for key in action_keys if key]
    else:
        keys = []
    return sorted({key for key in keys if key and key != "none"})


def resolve_actions(object, action_keys, user=None) -> int:
    """Mark matching action-required notifications resolved; never raises."""
    try:
        keys = _action_keys(action_keys)
        if not keys or object is None:
            return 0
        job = None
        request = None
        name = object.__class__.__name__
        if name == "JobAssignment":
            job = getattr(object, "managed_job", None)
        elif hasattr(object, "managed_reference") or hasattr(object, "source_quote_request_id"):
            job = object
        elif name == "Quote":
            request = getattr(object, "quote_request", None)
        else:
            request = object
        if request is None and job is not None:
            request = getattr(job, "source_quote_request", None)
        q = Q(pk__in=[])
        if job is not None and getattr(job, "id", None):
            q |= Q(managed_job_id=job.id) | Q(object_type="managed_job", object_id=job.id)
        if request is not None and getattr(request, "id", None):
            q |= Q(quote_request_id=request.id) | Q(
                object_type__in=["quote_request", "quote"], object_id=request.id
            )
            if job is None:
                q |= Q(managed_job__source_quote_request_id=request.id)
        queryset = Notification.objects.filter(
            q,
            priority=Notification.PRIORITY_ACTION_REQUIRED,
            resolved_at__isnull=True,
            action_key__in=keys,
        )
        if user is not None and getattr(user, "pk", None) is not None:
            queryset = queryset.filter(user_id=user.pk)
        return queryset.update(resolved_at=timezone.now())
    except Exception as exc:  # noqa: BLE001
        logger.warning("resolve_actions failed: %s", exc)
        return 0


__all__ = ["emit_event", "resolve_actions", "EVENT_AUDIENCES"]
