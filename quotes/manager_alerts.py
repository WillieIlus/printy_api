"""Manager assignment alerts: email (via EmailOutbox) + SMS (law 42-44).

Printy sends both itself. The messages carry only the job summary, the
client first name at most (law 37), and a link to the quote in the
manager's desk - never the client's phone, email or full name. Every
attempt is written to ManagerAssignmentDelivery and is idempotent per
quote request + manager + channel, so re-running an assignment (match
retry, double submit) never double-sends. A failed alert never raises
into the assignment that triggered it.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.services.client_visibility import client_first_name
from accounts.services.roles import CANONICAL_PARTNER_ROLE, resolve_user_roles
from accounts.services.system_accounts import is_system_account
from quotes.models import EmailOutbox, ManagerAssignmentDelivery

logger = logging.getLogger(__name__)


def _alertable_manager(quote_request, actor=None):
    """The manager to alert, or None when this assignment sends nothing."""
    manager = getattr(quote_request, "assigned_manager", None)
    if manager is None or not getattr(manager, "pk", None):
        return None
    if not getattr(manager, "is_active", True):
        return None
    if actor is not None and getattr(actor, "pk", None) == manager.pk:
        return None
    # Self-assignment: the creator is the assignee (e.g. a manager created
    # the request for their own client) - they already know.
    if getattr(quote_request, "created_by_id", None) == manager.pk:
        return None
    # The Printy house/fallback account is a queue, not a person to ping.
    if is_system_account(manager):
        return None
    if CANONICAL_PARTNER_ROLE not in set(resolve_user_roles(manager)):
        return None
    return manager


def _job_summary(quote_request) -> str:
    """Spec-only one-liner (product, quantity, size, paper). No notes."""
    try:
        item = quote_request.items.order_by("id").first()
    except Exception:  # pragma: no cover - unsaved/mock requests
        item = None
    if item is None:
        return "Print job"
    product = ""
    product_obj = getattr(item, "product", None)
    if product_obj is not None:
        product = str(getattr(product_obj, "name", "") or "").strip()
    product = product or str(getattr(item, "title", "") or "").strip() or "Print job"
    parts = []
    quantity = getattr(item, "quantity", None)
    if quantity:
        parts.append(f"{quantity} x {product}")
    else:
        parts.append(product)
    width = getattr(item, "chosen_width_mm", None)
    height = getattr(item, "chosen_height_mm", None)
    if width and height:
        parts.append(f"{width}x{height}mm")
    paper = getattr(item, "paper", None)
    if paper is not None and getattr(paper, "gsm", None):
        parts.append(f"{paper.gsm}gsm")
    return " ".join(parts)


def _request_reference(quote_request) -> str:
    return getattr(quote_request, "ticket_reference", "") or getattr(quote_request, "request_reference", "") or f"JT-{quote_request.pk}"


def manager_desk_link(quote_request) -> str:
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    path = f"/app/manager?quote_request={quote_request.pk}"
    return f"{base}{path}" if base else path


def build_assignment_alert_messages(quote_request):
    """(subject, email_body, sms_body) - no client contact details."""
    reference = _request_reference(quote_request)
    summary = _job_summary(quote_request)
    first_name = client_first_name(
        getattr(quote_request, "customer_name", ""),
        getattr(quote_request, "created_by", None),
        getattr(quote_request, "on_behalf_of", None),
    )
    link = manager_desk_link(quote_request)
    subject = f"New quote request assigned to you: {reference}"
    email_body = (
        "Printy has assigned a new quote request to you.\n\n"
        f"Request: {reference}\n"
        f"Job: {summary}\n"
        f"Client: {first_name}\n\n"
        f"Open the quote in your desk: {link}\n"
    )
    prefix = f"Printy: new quote request {reference} assigned to you. "
    suffix = f". Open your desk: {link}"
    budget = max(0, 160 - len(prefix) - len(suffix))
    sms_summary = summary if len(summary) <= budget else summary[:budget].rstrip()
    sms_body = f"{prefix}{sms_summary}{suffix}"
    return subject, email_body, sms_body


def _manager_phone(manager) -> str:
    # Fetch the profile fresh: a cached relation on the passed-in user
    # instance may predate the phone being set on it.
    from accounts.models import UserProfile

    profile = UserProfile.objects.filter(user_id=manager.pk).first()
    candidates = []
    if profile is not None:
        candidates.append(getattr(profile, "phone_normalized", ""))
        candidates.append(getattr(profile, "manager_whatsapp", ""))
        candidates.append(getattr(profile, "phone", ""))
    from accounts.services.phone import normalize_phone

    for candidate in candidates:
        candidate = str(candidate or "").strip()
        if not candidate:
            continue
        try:
            normalized = normalize_phone(candidate)
        except Exception:
            normalized = candidate.lstrip("+")
        if normalized:
            return normalized
    return ""


def _delivery_row(quote_request, manager, channel):
    key = f"manager-assignment:{quote_request.pk}:{manager.pk}:{channel}"
    row = ManagerAssignmentDelivery.objects.filter(idempotency_key=key).first()
    if row is None:
        row = ManagerAssignmentDelivery.objects.create(
            quote_request=quote_request,
            manager=manager,
            channel=channel,
            status=ManagerAssignmentDelivery.Status.QUEUED,
            idempotency_key=key,
            attempted_at=timezone.now(),
        )
    return row


def _attempt_sms(delivery_id, *, phone, sms_body):
    from clients.services.messaging import get_provider

    row = ManagerAssignmentDelivery.objects.filter(pk=delivery_id).first()
    if row is None:
        return
    row.recipient = phone
    row.attempted_at = timezone.now()
    try:
        provider = get_provider()
        row.provider = provider.name
        result = provider.send(
            recipient=phone,
            body=sms_body,
            channel=ManagerAssignmentDelivery.Channel.SMS,
        )
    except Exception as exc:  # recorded, never raised into the assignment
        row.status = ManagerAssignmentDelivery.Status.FAILED
        row.error = str(exc)[:255]
        row.save(update_fields=["recipient", "attempted_at", "provider", "status", "error", "updated_at"])
        logger.warning("manager assignment SMS failed delivery=%s: %s", delivery_id, exc)
        return
    if result.ok and getattr(result, "queued", False):
        row.status = ManagerAssignmentDelivery.Status.QUEUED
        row.provider_message_id = result.message_id or ""
    elif result.ok:
        row.status = ManagerAssignmentDelivery.Status.SENT
        row.provider_message_id = result.message_id or ""
        row.sent_at = timezone.now()
    else:
        row.status = ManagerAssignmentDelivery.Status.FAILED
        row.error = (result.error or "provider rejected the SMS")[:255]
    row.save(
        update_fields=[
            "recipient",
            "attempted_at",
            "provider",
            "status",
            "provider_message_id",
            "error",
            "sent_at",
            "updated_at",
        ]
    )


def notify_manager_of_assignment(quote_request, *, actor=None):
    """Email + SMS the assigned manager. Returns delivery log rows created/touched.

    Never raises: alert failures are logged on the delivery row and in the
    application log, while the assignment itself stands (law 44).
    """
    manager = _alertable_manager(quote_request, actor=actor)
    if manager is None or quote_request.pk is None:
        return []
    deliveries: list[ManagerAssignmentDelivery] = []
    subject, email_body, sms_body = build_assignment_alert_messages(quote_request)

    # --- email via EmailOutbox (sent after the assignment tx commits) ---
    try:
        email_row = _delivery_row(
            quote_request, manager, ManagerAssignmentDelivery.Channel.EMAIL
        )
        deliveries.append(email_row)
        if email_row.status not in (
            ManagerAssignmentDelivery.Status.QUEUED,
            ManagerAssignmentDelivery.Status.SENT,
        ) or email_row.email_outbox_id is None:
            if manager.email:
                outbox = EmailOutbox.objects.create(
                    recipient=manager,
                    recipient_email=manager.email,
                    subject=subject,
                    body=email_body,
                    status=EmailOutbox.Status.PENDING,
                    quote_request=quote_request,
                    context={
                        "idempotency_key": email_row.idempotency_key,
                        "kind": "manager_assignment_alert",
                    },
                )
                email_row.email_outbox = outbox
                email_row.provider = "email_outbox"
                email_row.recipient = manager.email
                email_row.status = ManagerAssignmentDelivery.Status.QUEUED
                email_row.error = ""
                email_row.attempted_at = timezone.now()
                email_row.save(
                    update_fields=[
                        "email_outbox",
                        "provider",
                        "recipient",
                        "status",
                        "error",
                        "attempted_at",
                        "updated_at",
                    ]
                )
                # Without this the email stays in the outbox until someone runs
                # process_email_outbox, and the manager never hears of the request.
                from quotes.messaging import _auto_send_email_outbox_entry

                transaction.on_commit(lambda: _auto_send_email_outbox_entry(outbox), robust=True)
            else:
                email_row.status = ManagerAssignmentDelivery.Status.SKIPPED
                email_row.error = "Manager has no email address."
                email_row.save(update_fields=["status", "error", "updated_at"])
    except Exception:  # pragma: no cover - alert must never break assignment
        logger.exception(
            "manager assignment email alert failed quote_request=%s manager=%s",
            quote_request.pk,
            manager.pk,
        )

    # --- SMS via the configured provider (law 43) ---
    try:
        sms_row = _delivery_row(
            quote_request, manager, ManagerAssignmentDelivery.Channel.SMS
        )
        deliveries.append(sms_row)
        if sms_row.status in (
            ManagerAssignmentDelivery.Status.QUEUED,
            ManagerAssignmentDelivery.Status.SENT,
        ) and sms_row.recipient:
            # Already attempted/queued for this assignment - idempotent skip.
            # (QUEUED with no recipient is a fresh row awaiting its attempt.)
            if sms_row.status == ManagerAssignmentDelivery.Status.SENT or sms_row.provider:
                return deliveries
        phone = _manager_phone(manager)
        if not phone:
            sms_row.status = ManagerAssignmentDelivery.Status.SKIPPED
            sms_row.error = "Manager has no phone number on file."
            sms_row.save(update_fields=["status", "error", "updated_at"])
            return deliveries
        if transaction.get_connection().in_atomic_block:
            # Never hold assignment locks over an HTTP call: send after commit.
            transaction.on_commit(lambda: _attempt_sms(sms_row.id, phone=phone, sms_body=sms_body))
        else:
            _attempt_sms(sms_row.id, phone=phone, sms_body=sms_body)
    except Exception:  # pragma: no cover - alert must never break assignment
        logger.exception(
            "manager assignment SMS alert failed quote_request=%s manager=%s",
            quote_request.pk,
            manager.pk,
        )
    return deliveries


__all__ = [
    "build_assignment_alert_messages",
    "manager_desk_link",
    "notify_manager_of_assignment",
]
