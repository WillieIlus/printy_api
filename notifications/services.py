"""Structured notification creation for quote marketplace events.

``notify`` writes a structured record (``template_key`` + ``params`` + priority)
rather than a pre-rendered sentence. Text is rendered per role/language at read
time (see ``notifications.rendering``), and state-transition events are deduped
on ``(event_type, entity_id, recipient)`` so the same transition cannot fan out
duplicate notifications.
"""
from __future__ import annotations

import logging
import threading
from functools import partial

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction

from .models import Notification

logger = logging.getLogger(__name__)

# Events that represent a one-time state transition and should be deduped on
# (event_type, entity, recipient). Conversation-style events are excluded so a
# shop can ask several questions on the same request.
NON_DEDUPED_TYPES = {
    Notification.SHOP_QUESTION_ASKED,
    Notification.BUYER_CLARIFICATION_SENT,
    Notification.JOB_STATUS_UPDATED,
    Notification.QUOTE_SPEED_CHANGED,
}

ACTION_REQUIRED_TYPES = {
    Notification.QUOTE_REQUEST_SUBMITTED,
    Notification.SHOP_QUOTE_SENT,
    Notification.SHOP_QUOTE_REVISED,
    Notification.SHOP_QUESTION_ASKED,
    Notification.BUYER_CLARIFICATION_SENT,
    Notification.SHOP_QUOTE_ACCEPTED,
    Notification.ARTWORK_REQUIRED,
    Notification.JOB_READY_TO_START,
}


def resolve_priority(notification_type, priority=None):
    if priority:
        return priority
    if notification_type in ACTION_REQUIRED_TYPES:
        return Notification.PRIORITY_ACTION_REQUIRED
    return Notification.PRIORITY_INFORMATIONAL


def build_idempotency_key(*, template_key, object_type, object_id, recipient_id):
    if object_id is None:
        return ""
    return f"{template_key}:{object_type}:{object_id}:{recipient_id}"


def notify(
    recipient,
    notification_type,
    message="",
    object_type="",
    object_id=None,
    actor=None,
    template_key=None,
    params=None,
    priority=None,
    idempotency_key=None,
    dedupe=True,
    send_email_notification=False,
    email_subject="",
    email_message="",
    role=None,
    managed_job=None,
    quote_request=None,
    action_key="",
    resolved_at=None,
):
    """Create (or return) an in-app notification.

    Args:
        recipient: User to notify.
        notification_type: One of Notification.TYPE_CHOICES.
        message: Legacy fallback body; rendered only when no template applies.
        object_type: e.g. "quote_request", "quote", "managed_job".
        object_id: PK of the referenced entity.
        actor: User who triggered the event (optional).
        template_key: Rendering key; defaults to ``notification_type``.
        params: Structured values interpolated at read time.
        priority: ``action_required`` | ``informational`` (defaults by type).
        idempotency_key: Explicit dedupe key; auto-derived when omitted.
        dedupe: Set False for events that legitimately repeat.
    """
    template_key = template_key or notification_type
    priority = resolve_priority(notification_type, priority)

    key = idempotency_key
    if key is None and dedupe and notification_type not in NON_DEDUPED_TYPES:
        key = build_idempotency_key(
            template_key=template_key,
            object_type=object_type or "",
            object_id=object_id,
            recipient_id=getattr(recipient, "id", None),
        )

    defaults = {
        "notification_type": notification_type,
        "actor": actor,
        "message": message or "",
        "object_type": object_type or "",
        "object_id": object_id,
        "template_key": template_key,
        "params": params or {},
        "priority": priority,
        "role": role,
        "managed_job": managed_job,
        "quote_request": quote_request,
        "action_key": action_key or "",
        "resolved_at": resolved_at,
    }

    if key:
        notification, created = Notification.objects.get_or_create(
            user=recipient,
            idempotency_key=key,
            defaults=defaults,
        )
    else:
        notification = Notification.objects.create(
            user=recipient,
            idempotency_key="",
            **defaults,
        )
        created = True

    notification._created = created
    if created:
        # Per-user unread state: a fresh notification about a job/quote makes
        # that item NEW for this recipient until they open it. Chat messages
        # keep their own per-conversation unread and never bump the card.
        # Deduped redeliveries (created=False above) never re-bump.
        if object_type in ("managed_job", "quote_request") and notification_type != Notification.JOB_MESSAGE_RECEIVED:
            try:
                from jobs.read_state import JOB as _READ_JOB
                from jobs.read_state import QUOTE_REQUEST as _READ_QUOTE
                from jobs.read_state import mark_unread as _rs_mark_unread

                _rs_mark_unread(
                    viewer=recipient,
                    item_type=_READ_JOB if object_type == "managed_job" else _READ_QUOTE,
                    item_id=object_id,
                )
            except Exception:  # noqa: BLE001 - read-state must never break notify()
                logger.warning(
                    "Read-state bump failed type=%s object=%s#%s",
                    notification_type,
                    object_type,
                    object_id,
                    exc_info=True,
                )
        # Realtime: push the new notification to the recipient's open tabs
        # (SSE stream) after commit, so a rolled-back change never announces
        # itself. Fire-and-forget; the poll endpoint remains the fallback.
        from realtime import events as realtime_events

        transaction.on_commit(
            lambda: realtime_events.publish(
                getattr(recipient, "pk", None),
                "notification",
                {
                    "notification_id": notification.pk,
                    "notification_type": notification_type,
                    "object_type": object_type or "",
                    "object_id": object_id,
                },
            ),
            robust=True,
        )
    if created and send_email_notification and getattr(recipient, "email", ""):
        # Audit #8: notify() is called from inside @transaction.atomic
        # services (e.g. payments.services.mark_payment_paid). Sending SMTP
        # there held row locks for the length of an SMTP round trip and
        # emailed people about changes that could still roll back. The email
        # now goes out after the transaction commits (immediately when there
        # is no transaction), and a failure never breaks the caller.
        send_mail_after_commit(
            subject=email_subject or "Printy update",
            message=email_message or message or "",
            recipient_list=[recipient.email],
        )
    return notification


def send_mail_after_commit(*, subject, message, recipient_list, from_email=None):
    """Send a plain email once the current transaction commits.

    The one path for ad-hoc emails outside the quote-message outbox (audit #8,
    extended to accounts.signals and quotes.services_workflow in #10b):

    * no SMTP call inside a transaction (no row locks held over SMTP);
    * nothing is sent when the transaction rolls back;
    * runs immediately when there is no transaction;
    * a send failure is logged at WARNING, never raised into the caller.
    """
    recipients = [address for address in (recipient_list or []) if address]
    if not recipients:
        return
    email_kwargs = {
        "subject": subject,
        "message": message,
        "from_email": from_email or getattr(settings, "DEFAULT_FROM_EMAIL", None),
        "recipient_list": recipients,
    }
    if getattr(settings, "EMAIL_OUTBOX_SEND_ASYNC", False):
        # Same rule as the EmailOutbox path: outside local/test a slow or
        # blocked SMTP host must not hold up the request that triggered the
        # email (e.g. a buyer sending a quote request without artwork).
        # With the realtime queue on, the Redis task worker sends it (with
        # retries) instead of a fire-and-forget thread that dies with the
        # process; without Redis the thread behaviour is unchanged.
        from realtime import queue as task_queue

        if task_queue.enabled():

            def _enqueue_email() -> None:
                if task_queue.enqueue("send_notification_email", dict(email_kwargs)) is None:
                    threading.Thread(
                        target=_send_notification_email,
                        kwargs=email_kwargs,
                        daemon=True,
                        name="printy-notification-email",
                    ).start()

            transaction.on_commit(_enqueue_email, robust=True)
            return
        transaction.on_commit(
            lambda: threading.Thread(
                target=_send_notification_email,
                kwargs=email_kwargs,
                daemon=True,
                name="printy-notification-email",
            ).start(),
            robust=True,
        )
        return
    transaction.on_commit(partial(_send_notification_email, **email_kwargs), robust=True)


def _send_notification_email(**email_kwargs):
    try:
        send_mail(fail_silently=False, **email_kwargs)
    except Exception as exc:
        logger.warning(
            "Notification email failed recipient=%s subject=%s: %s",
            ",".join(email_kwargs.get("recipient_list") or []),
            email_kwargs.get("subject", ""),
            exc,
        )


def notify_quote_event(
    *,
    recipient,
    notification_type,
    message,
    object_type,
    object_id,
    actor=None,
    template_key=None,
    params=None,
    priority=None,
    idempotency_key=None,
    dedupe=True,
):
    return notify(
        recipient=recipient,
        notification_type=notification_type,
        message=message,
        object_type=object_type,
        object_id=object_id,
        actor=actor,
        template_key=template_key,
        params=params,
        priority=priority,
        idempotency_key=idempotency_key,
        dedupe=dedupe,
        send_email_notification=False,
    )
