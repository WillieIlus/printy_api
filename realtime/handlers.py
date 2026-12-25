"""Task handlers for the Redis queue. Importing this module registers them.

Moved off cron/thread-per-request paths onto ``run_task_worker``:
notification emails, the quote email outbox, failed-SMS retries, payout
sweeps and overdue flags. Every handler is idempotent — the queue may run a
task twice (retry after a crash mid-handler), and the underlying services
already guard against double sends (outbox row states, payout-run locks,
STK in-flight checks).
"""

from __future__ import annotations

import logging

from realtime.queue import register

logger = logging.getLogger(__name__)


@register("send_notification_email")
def _send_notification_email(payload: dict) -> None:
    """One ad-hoc notification email (``notifications.services`` payload)."""
    from notifications.services import _send_notification_email

    _send_notification_email(**payload)


@register("process_email_outbox")
def _process_email_outbox(payload: dict) -> None:
    """Drain due quote-email outbox rows (or one row by ``outbox_id``)."""
    from django.db import connection, transaction

    from quotes.messaging import process_email_outbox_entry
    from quotes.models import EmailOutbox

    ready_statuses = [EmailOutbox.Status.PENDING, EmailOutbox.Status.FAILED]

    def ready():
        return EmailOutbox.objects.filter(
            status__in=ready_statuses,
            attempts_count__lt=EmailOutbox.MAX_ATTEMPTS,
        ).order_by("created_at", "id")

    single_id = payload.get("outbox_id")
    if single_id:
        ready_ids = [single_id]
    else:
        limit = max(1, int(payload.get("limit") or 100))
        ready_ids = list(ready().values_list("id", flat=True)[:limit])

    for outbox_id in ready_ids:
        with transaction.atomic():
            queryset = ready().filter(pk=outbox_id)
            if connection.features.has_select_for_update:
                queryset = queryset.select_for_update(
                    skip_locked=connection.features.has_select_for_update_skip_locked
                )
            entry = queryset.first()
            if entry is not None:
                process_email_outbox_entry(entry)


@register("retry_sms")
def _retry_sms(payload: dict) -> None:
    """Re-send one failed SMS delivery attempt through the provider.

    The stored body is what the customer would have received — except OTP
    deliveries, whose stored body has the code masked with ``*`` (see
    ``redact_text``). Masked bodies are never resent: a wrong code is worse
    than no code, and the customer can simply request a fresh one.
    """
    from django.utils import timezone

    from clients.models import MessageDelivery
    from clients.services.messaging import get_provider

    delivery = MessageDelivery.objects.filter(pk=payload.get("delivery_id")).first()
    if delivery is None or delivery.status != MessageDelivery.Status.FAILED:
        return
    if "***" in (delivery.body or ""):
        logger.warning(
            "Skipping SMS retry for redacted delivery %s (masked body)", delivery.pk
        )
        return

    provider = get_provider()
    delivery.provider = provider.name
    delivery.attempted_at = timezone.now()
    try:
        result = provider.send(
            recipient=delivery.recipient, body=delivery.body, channel=delivery.channel
        )
    except Exception as exc:
        delivery.status = MessageDelivery.Status.FAILED
        delivery.error = str(exc)[:255]
        delivery.save(
            update_fields=["provider", "attempted_at", "status", "error", "updated_at"]
        )
        raise  # the queue's backoff requeues with a delay
    if result.ok and result.queued:
        delivery.status = MessageDelivery.Status.QUEUED
        delivery.provider_message_id = result.message_id
    elif result.ok:
        delivery.status = MessageDelivery.Status.SENT
        delivery.provider_message_id = result.message_id
        delivery.sent_at = timezone.now()
    else:
        delivery.status = MessageDelivery.Status.FAILED
        delivery.error = str(result.error or "")[:255]
    delivery.save()


@register("payout_sweep")
def _payout_sweep(payload: dict) -> None:
    """One automatic-payout pass (the old cron ``run_auto_payouts``)."""
    from jobs.auto_payouts import run_auto_payouts

    run_auto_payouts()


@register("result_timeout_sweep")
def _result_timeout_sweep(payload: dict) -> None:
    """Release B2C results that never came back."""
    from jobs.auto_payouts import sweep_result_timeouts

    sweep_result_timeouts()


@register("overdue_sweep")
def _overdue_sweep(payload: dict) -> None:
    """Flag overdue quote requests and overdue manager assignments."""
    from jobs.manager_response_stats import refresh_overdue_assignments
    from quotes.manager_response import flag_overdue_quote_requests

    flag_overdue_quote_requests()
    refresh_overdue_assignments()
