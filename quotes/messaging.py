from decimal import Decimal, InvalidOperation
import logging
import threading

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from accounts.services.client_visibility import (
    client_user_for_quote_request,
    first_name_from_text,
    manager_can_see_client_identity,
)
from api.visibility import CLIENT_ACTOR, SHOP_ACTOR, project_client_identity, project_identity
from quotes.models import EmailOutbox, QuoteRequestMessage

logger = logging.getLogger(__name__)


def _safe_email_error(exc: Exception) -> str:
    message = str(exc).strip()
    return (message or "Email delivery failed.")[:255]


def _frontend_base_url() -> str:
    return getattr(settings, "FRONTEND_URL", "").rstrip("/")


def _default_action_url(*, quote_request, quote=None, recipient_role: str) -> str:
    # Frontend dashboard routes live under /app/* (single-page dashboards), so
    # deep links resolve to the role dashboard rather than a legacy /dashboard/* URL.
    if recipient_role == QuoteRequestMessage.RecipientRole.SHOP_OWNER:
        return "/app/printer"
    return "/app/buyer?tab=quote"


def _absolute_url(path: str) -> str:
    if not path:
        return _frontend_base_url()
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return f"{_frontend_base_url()}{path}"


def _client_label_for_recipient(*, quote_request, recipient_role: str = "", recipient=None) -> str:
    """LAW 37-41 + law 31 label for email subjects/greetings.

    The client themselves keep their full name; printers get a generic
    label; managers get first name only until escrow/origin. Printy sends
    these emails itself (law 40) - the label never carries contact details.
    """
    if recipient_role == QuoteRequestMessage.RecipientRole.CLIENT:
        return quote_request.customer_name or getattr(getattr(quote_request, "created_by", None), "email", "") or "client"
    if recipient_role in {
        QuoteRequestMessage.RecipientRole.SHOP_OWNER,
        QuoteRequestMessage.RecipientRole.PRINTER,
    }:
        return "client"
    manager = recipient or getattr(quote_request, "assigned_manager", None) or getattr(quote_request, "created_by_manager", None)
    if manager_can_see_client_identity(
        manager,
        client_user=client_user_for_quote_request(quote_request),
        quote_request=quote_request,
    ):
        return quote_request.customer_name or "client"
    return first_name_from_text(quote_request.customer_name, fallback="client")


def _default_subject(*, quote_request, message_type: str, recipient_role: str = "", recipient=None) -> str:
    raw_shop_name = getattr(getattr(quote_request, "shop", None), "name", "") or "Shop"

    # Project shop name if recipient is client
    is_client_recipient = recipient_role == QuoteRequestMessage.RecipientRole.CLIENT
    actor = CLIENT_ACTOR if is_client_recipient else "ops" # Ops or Shop see raw name
    shop_name = project_identity(raw_shop_name, actor=actor)

    client_name = _client_label_for_recipient(
        quote_request=quote_request, recipient_role=recipient_role, recipient=recipient
    )
    if message_type == QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED:
        return f"New quote request from {client_name}"
    if message_type == QuoteRequestMessage.MessageType.QUOTE_RESPONSE_SENT:
        return f"{shop_name} sent you a quote"
    if message_type == QuoteRequestMessage.MessageType.QUOTE_QUESTION:
        return f"Question about request #{quote_request.id}"
    if message_type == QuoteRequestMessage.MessageType.QUOTE_ACCEPTED:
        return f"Quote accepted by {client_name}"
    if message_type == QuoteRequestMessage.MessageType.QUOTE_REJECTED:
        return f"{shop_name} declined this quote request"
    if message_type == QuoteRequestMessage.MessageType.EMAIL_DELIVERY_FAILED:
        return "Email delivery failed"
    return f"Printy update for request #{quote_request.id}"


def _first_item(quote_request):
    return quote_request.items.select_related("product", "paper").prefetch_related("finishings__finishing_rate").order_by("id").first()


def _job_type(quote_request):
    item = _first_item(quote_request)
    if not item:
        return "Print job"
    if item.product_id:
        return item.product.name
    return item.title or "Custom print job"


def _size_text(quote_request):
    item = _first_item(quote_request)
    if not item:
        return "To be confirmed"
    if item.chosen_width_mm and item.chosen_height_mm:
        return f"{item.chosen_width_mm} × {item.chosen_height_mm} mm"
    return item.spec_text or "To be confirmed"


def _quantity_text(quote_request):
    item = _first_item(quote_request)
    if not item or not item.quantity:
        return "To be confirmed"
    return str(item.quantity)


def _paper_text(quote_request):
    item = _first_item(quote_request)
    if not item or not item.paper_id:
        return "To be confirmed"
    paper = item.paper
    return f"{paper.sheet_size} {paper.gsm}gsm {paper.get_paper_type_display()}"


def _finishing_text(quote_request):
    item = _first_item(quote_request)
    if not item:
        return "None listed"
    names = [fin.finishing_rate.name for fin in item.finishings.select_related("finishing_rate").all() if fin.finishing_rate_id]
    return ", ".join(names) if names else "None listed"


def _artwork_text(quote_request):
    if quote_request.attachments.exists():
        return "Artwork attached"
    item = _first_item(quote_request)
    if item and item.attachments.exists():
        return "Artwork available"
    return "No artwork attached"


def _normalize_decimal(value):
    if value in (None, "", []):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _format_money(value, currency="KES"):
    amount = _normalize_decimal(value)
    if amount is None:
        return "To be confirmed"
    return f"{currency} {amount:,.2f}"


def _quote_price_text(quote):
    snapshot = quote.response_snapshot or {}
    if quote.total is not None:
        return _format_money(quote.total, getattr(quote.shop, "currency", "KES") or "KES")
    price_min = snapshot.get("price_min")
    price_max = snapshot.get("price_max")
    if price_min is not None or price_max is not None:
        if price_min is not None and price_max is not None and str(price_min) != str(price_max):
            currency = getattr(quote.shop, "currency", "KES") or "KES"
            return f"{_format_money(price_min, currency)} - {_format_money(price_max, currency)}"
    return "To be confirmed"


def _list_text(value):
    if not value:
        return "None listed"
    if isinstance(value, str):
        return value
    return ", ".join(str(entry) for entry in value if entry)


def _public_manager_name(manager):
    from accounts.services.manager_identity import public_manager_name

    return public_manager_name(manager, fallback="your Printy manager")


def _build_email_payload(message):
    quote_request = message.quote_request
    quote = message.quote
    default_action_url = _absolute_url((message.metadata or {}).get("action_url", ""))
    
    raw_shop_name = getattr(getattr(quote_request, "shop", None), "name", "") or "Print shop"
    is_client_recipient = message.recipient_role == QuoteRequestMessage.RecipientRole.CLIENT
    actor = CLIENT_ACTOR if is_client_recipient else "ops"
    shop_name = project_identity(raw_shop_name, actor=actor)
    # Audit #3b: printers never see the client's identity, emails included.
    is_shop_recipient = message.recipient_role in (
        QuoteRequestMessage.RecipientRole.SHOP_OWNER,
        QuoteRequestMessage.RecipientRole.PRINTER,
    )
    # LAW 37-41 / law 31: printers never get client identity; managers get
    # first name only until escrow/origin; the client keeps their own name.
    client_name = (
        "Client"
        if is_shop_recipient
        else _client_label_for_recipient(
            quote_request=quote_request,
            recipient_role=message.recipient_role,
            recipient=getattr(message, "recipient", None),
        )
    )

    common = {
        "brand_name": "Printy",
        "preheader": message.subject,
        "subject": message.subject,
        "greeting_name": "there" if is_shop_recipient else client_name,
        "shop_name": shop_name,
        "client_name": client_name,
        # The buyer works with a named manager, not a faceless queue: emails
        # say who is handling their job (the intake response already does).
        "manager_name": _public_manager_name(getattr(quote_request, "assigned_manager", None)),
        "request_id": quote_request.id,
        "request_reference": quote_request.request_reference or f"QR-{quote_request.id}",
        "cta_url": default_action_url,
        "footer_note": "Generated by Printy",
    }
    if message.message_type == QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED and message.recipient_role == QuoteRequestMessage.RecipientRole.SHOP_OWNER:
        common["cta_url"] = f"{_frontend_base_url()}/app/printer"
        common.update(
            {
                "headline": message.subject,
                "greeting": f"Hello {common['shop_name']},",
                "intro": "A new buyer request is waiting in Printy.",
                "summary_rows": [
                    {"label": "Buyer", "value": common["client_name"]},
                    {"label": "Job type", "value": _job_type(quote_request)},
                    {"label": "Quantity", "value": _quantity_text(quote_request)},
                    {"label": "Size", "value": _size_text(quote_request)},
                    {"label": "Paper / grammage", "value": _paper_text(quote_request)},
                    {"label": "Finishing", "value": _finishing_text(quote_request)},
                    {"label": "Artwork", "value": _artwork_text(quote_request)},
                    {"label": "Notes", "value": quote_request.notes or "No extra notes"},
                ],
                "cta_label": "View request",
                "support_copy": "Respond inside Printy so the client can compare your quote clearly.",
            }
        )
        return {
            "subject": message.subject,
            "html_template": "emails/quotes/quote_request_created.html",
            "text_template": "emails/quotes/quote_request_created.txt",
            "context": common,
        }
    if message.message_type == QuoteRequestMessage.MessageType.QUOTE_RESPONSE_SENT and message.recipient_role == QuoteRequestMessage.RecipientRole.CLIENT and quote:
        snapshot = quote.response_snapshot or {}
        common["cta_url"] = f"{_frontend_base_url()}/app/buyer?tab=quote"
        common.update(
            {
                "headline": message.subject,
                "greeting": f"Hello {common['client_name']},",
                "intro": "A shop responded to your request in Printy.",
                "summary_rows": [
                    {"label": "Shop", "value": common["shop_name"]},
                    {"label": "Quoted amount", "value": _quote_price_text(quote)},
                    {"label": "Turnaround", "value": quote.turnaround_label or quote.human_ready_text or "To be confirmed"},
                    {"label": "Included specs", "value": _list_text(snapshot.get("confirmed_specs"))},
                    {"label": "Needs confirmation", "value": _list_text(snapshot.get("needs_confirmation"))},
                    {"label": "Shop note", "value": quote.note or "No extra note"},
                    {"label": "Your print manager", "value": common["manager_name"]},
                ],
                "cta_label": "View quote",
                "support_copy": "Nothing is final until you accept a quote.",
            }
        )
        return {
            "subject": message.subject,
            "html_template": "emails/quotes/quote_response_sent.html",
            "text_template": "emails/quotes/quote_response_sent.txt",
            "context": common,
        }
    if message.message_type == QuoteRequestMessage.MessageType.QUOTE_ACCEPTED and message.recipient_role == QuoteRequestMessage.RecipientRole.SHOP_OWNER and quote:
        common["cta_url"] = f"{_frontend_base_url()}/app/printer"
        common.update(
            {
                "headline": message.subject,
                "greeting": f"Hello {common['shop_name']},",
                "intro": "A client accepted your quote in Printy.",
                "summary_rows": [
                    {"label": "Client", "value": common["client_name"]},
                    {"label": "Job", "value": _job_type(quote_request)},
                    {"label": "Accepted quote", "value": _quote_price_text(quote)},
                    {"label": "Turnaround", "value": quote.turnaround_label or quote.human_ready_text or "To be confirmed"},
                    {"label": "Next step", "value": "Open the request in Printy and move the work into production."},
                ],
                "cta_label": "Open job",
                "support_copy": "The request is still tracked in Printy as the source of truth.",
            }
        )
        return {
            "subject": message.subject,
            "html_template": "emails/quotes/quote_accepted.html",
            "text_template": "emails/quotes/quote_accepted.txt",
            "context": common,
        }
    return None


def _prepared_email_payload_for_message(message):
    payload = _build_email_payload(message)
    if payload is None:
        return {
            "subject": message.subject or "Printy quote update",
            "body": message.body or message.subject or "Printy quote update",
            "html_body": "",
            "text_template": "",
            "html_template": "",
            "context": {},
        }

    return {
        "subject": payload["subject"],
        "body": render_to_string(payload["text_template"], payload["context"]),
        "html_body": render_to_string(payload["html_template"], payload["context"]),
        "text_template": payload["text_template"],
        "html_template": payload["html_template"],
        "context": payload["context"],
    }


def _send_prepared_email(*, recipient_email: str, subject: str, body: str, html_body: str = ""):
    email = EmailMultiAlternatives(
        subject=subject or "Printy quote update",
        body=body or subject or "Printy quote update",
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
        to=[recipient_email],
    )
    if html_body:
        email.attach_alternative(html_body, "text/html")
    email.send(fail_silently=False)


def _create_email_outbox_entry(message_id: int):
    message = QuoteRequestMessage.objects.select_related("recipient", "quote_request", "quote").get(pk=message_id)
    if not message.recipient_email:
        return None
    prepared = _prepared_email_payload_for_message(message)
    outbox_entry = EmailOutbox.objects.create(
        recipient=message.recipient,
        recipient_email=message.recipient_email,
        subject=prepared["subject"],
        body=prepared["body"],
        html_body=prepared["html_body"],
        text_template=prepared["text_template"],
        html_template=prepared["html_template"],
        context=prepared["context"],
        quote_request=message.quote_request,
        quote=message.quote,
        message=message,
    )
    _auto_send_email_outbox_entry(outbox_entry)
    return outbox_entry


def _create_email_outbox_entry_safely(message_id: int):
    """on_commit callback: create and (auto-)send the outbox row.

    It runs after the surrounding transaction commits - or immediately in
    autocommit mode - so it must not raise into the caller's commit. Failures
    are logged and recorded on the message.
    """
    try:
        return _create_email_outbox_entry(message_id)
    except Exception as exc:
        error_text = _safe_email_error(exc)
        logger.warning("Quote message email outbox creation failed message=%s: %s", message_id, error_text)
        QuoteRequestMessage.objects.filter(pk=message_id).update(
            email_sent=False,
            email_status=QuoteRequestMessage.EmailStatus.FAILED,
            email_error=error_text,
            updated_at=timezone.now(),
        )
        return None


def _send_email_for_message(message):
    transaction.on_commit(lambda: _create_email_outbox_entry_safely(message.pk))


def send_email_outbox_entry(outbox_entry: EmailOutbox):
    _send_prepared_email(
        recipient_email=outbox_entry.recipient_email,
        subject=outbox_entry.subject,
        body=outbox_entry.body,
        html_body=outbox_entry.html_body,
    )


def _mark_email_outbox_sent(outbox_entry: EmailOutbox):
    now = timezone.now()
    outbox_entry.status = EmailOutbox.Status.SENT
    outbox_entry.sent_at = now
    outbox_entry.last_error = ""
    outbox_entry.attempts_count += 1
    outbox_entry.save(update_fields=["status", "sent_at", "last_error", "attempts_count", "updated_at"])
    if outbox_entry.message_id:
        QuoteRequestMessage.objects.filter(pk=outbox_entry.message_id).update(
            email_sent=True,
            email_status=QuoteRequestMessage.EmailStatus.SENT,
            email_error="",
            updated_at=now,
        )


def _mark_email_outbox_failed(outbox_entry: EmailOutbox, exc: Exception):
    now = timezone.now()
    error_text = _safe_email_error(exc)
    next_attempts = outbox_entry.attempts_count + 1
    failed_permanently = next_attempts >= EmailOutbox.MAX_ATTEMPTS
    outbox_entry.attempts_count = next_attempts
    outbox_entry.status = (
        EmailOutbox.Status.PERMANENTLY_FAILED
        if failed_permanently
        else EmailOutbox.Status.FAILED
    )
    outbox_entry.last_error = error_text
    outbox_entry.save(update_fields=["attempts_count", "status", "last_error", "updated_at"])
    if outbox_entry.message_id:
        QuoteRequestMessage.objects.filter(pk=outbox_entry.message_id).update(
            email_sent=False,
            email_status=QuoteRequestMessage.EmailStatus.FAILED,
            email_error=error_text,
            updated_at=now,
        )
    return failed_permanently


def process_email_outbox_entry(outbox_entry: EmailOutbox):
    try:
        send_email_outbox_entry(outbox_entry)
    except Exception as exc:
        return "permanently_failed" if _mark_email_outbox_failed(outbox_entry, exc) else "failed"
    _mark_email_outbox_sent(outbox_entry)
    return "sent"


def _auto_send_email_outbox_entry(outbox_entry: EmailOutbox):
    if not getattr(settings, "EMAIL_OUTBOX_AUTO_SEND", True):
        return
    if getattr(settings, "EMAIL_OUTBOX_SEND_ASYNC", False):
        # Prefer the Redis task worker (retries with backoff, survives a
        # restart); fall back to the thread when the queue is off/down.
        from realtime import queue as task_queue

        if task_queue.enabled() and task_queue.enqueue(
            "process_email_outbox", {"outbox_id": outbox_entry.pk}
        ) is not None:
            return
        threading.Thread(
            target=_send_email_outbox_entry_in_thread,
            args=(outbox_entry.pk,),
            daemon=True,
            name="printy-email-outbox",
        ).start()
        return
    result = process_email_outbox_entry(outbox_entry)
    if result != "sent":
        logger.warning(
            "Quote message email immediate send failed outbox=%s status=%s error=%s",
            outbox_entry.id,
            result,
            outbox_entry.last_error,
        )


def _send_email_outbox_entry_in_thread(outbox_entry_id: int):
    from django.db import connection

    try:
        outbox_entry = EmailOutbox.objects.get(pk=outbox_entry_id)
        result = process_email_outbox_entry(outbox_entry)
        if result != "sent":
            logger.warning(
                "Quote message email async send failed outbox=%s status=%s error=%s",
                outbox_entry.id,
                result,
                outbox_entry.last_error,
            )
    except Exception as exc:
        logger.warning("Quote message email async send failed outbox=%s error=%s", outbox_entry_id, _safe_email_error(exc))
    finally:
        connection.close()

def create_quote_message(
    *,
    quote_request,
    sender=None,
    recipient=None,
    sender_role=QuoteRequestMessage.SenderRole.SYSTEM,
    recipient_role=QuoteRequestMessage.RecipientRole.SYSTEM,
    message_kind=QuoteRequestMessage.MessageKind.NOTE,
    message_type=QuoteRequestMessage.MessageType.SYSTEM_NOTICE,
    direction=QuoteRequestMessage.Direction.INBOUND,
    subject="",
    body="",
    quote=None,
    recipient_email="",
    metadata=None,
    send_email_copy=False,
    create_failure_notice=False,
    managed_job=None,
    stage="",
    visibility="",
    shop=None,
):
    payload = dict(metadata or {})
    payload.setdefault(
        "action_url",
        _default_action_url(
            quote_request=quote_request,
            quote=quote,
            recipient_role=recipient_role,
        ),
    )
    message = QuoteRequestMessage.objects.create(
        quote_request=quote_request,
        quote=quote,
        managed_job=managed_job,
        stage=stage or "",
        visibility=visibility or "",
        sender=sender,
        recipient=recipient,
        shop=shop if shop is not None else getattr(quote_request, "shop", None),
        recipient_email=recipient_email or getattr(recipient, "email", "") or "",
        sender_role=sender_role,
        recipient_role=recipient_role,
        message_kind=message_kind,
        message_type=message_type,
        direction=direction,
        subject=subject or _default_subject(quote_request=quote_request, message_type=message_type, recipient_role=recipient_role, recipient=recipient),
        body=body or "",
        sent_at=timezone.now(),
        metadata=payload,
    )
    # Realtime: tell the other person's open tabs a chat message landed, so
    # the conversation updates instantly instead of at the next poll. Only
    # real chat messages (not system notices), only to the recipient, and
    # only after commit. Job messages carry their audience in metadata.
    if (
        message_type == QuoteRequestMessage.MessageType.QUOTE_CONVERSATION
        and recipient is not None
        and getattr(recipient, "pk", None) is not None
        and getattr(sender, "pk", None) != getattr(recipient, "pk", None)
    ):
        from realtime import events as realtime_events

        job_id = payload.get("managed_job_id")
        audience = payload.get("audience") or ""
        if job_id and audience:
            conversation = f"job:{job_id}:{audience}"
        elif quote_request is not None:
            conversation = f"quote:{quote_request.pk}"
        else:
            conversation = ""
        if conversation:
            publish_payload = {
                "conversation": conversation,
                "message_id": message.pk,
                "sender_id": getattr(sender, "pk", None),
            }
            transaction.on_commit(
                lambda: realtime_events.publish(recipient.pk, "message", publish_payload),
                robust=True,
            )
    if send_email_copy and message.recipient_email:
        # Audit #8: record "not sent yet" BEFORE scheduling the send. In
        # autocommit mode on_commit runs the send immediately, and this save
        # used to come afterwards and overwrite SENT/FAILED with NOT_SENT.
        message.email_status = QuoteRequestMessage.EmailStatus.NOT_SENT
        message.email_error = ""
        message.email_sent = False
        message.save(update_fields=["email_status", "email_error", "email_sent", "updated_at"])
        try:
            _send_email_for_message(message)
        except Exception as exc:
            error_text = _safe_email_error(exc)
            logger.warning(
                "Quote message email enqueue failed for quote_request=%s recipient=%s type=%s: %s",
                quote_request.id,
                message.recipient_email,
                message.message_type,
                error_text,
            )
            message.email_status = QuoteRequestMessage.EmailStatus.FAILED
            message.email_error = error_text
            message.email_sent = False
            message.save(update_fields=["email_status", "email_error", "email_sent", "updated_at"])
            if create_failure_notice and not QuoteRequestMessage.objects.filter(
                quote_request=quote_request,
                quote=quote,
                recipient=recipient,
                message_type=QuoteRequestMessage.MessageType.EMAIL_DELIVERY_FAILED,
            ).exists():
                QuoteRequestMessage.objects.create(
                    quote_request=quote_request,
                    quote=quote,
                    sender=None,
                    recipient=recipient,
                    shop=shop if shop is not None else getattr(quote_request, "shop", None),
                    sender_role=QuoteRequestMessage.SenderRole.SYSTEM,
                    recipient_role=recipient_role,
                    message_kind=QuoteRequestMessage.MessageKind.STATUS,
                    message_type=QuoteRequestMessage.MessageType.EMAIL_DELIVERY_FAILED,
                    direction=direction,
                    subject="Email delivery failed",
                    body="Email delivery failed, but the quote request is saved in Printy.",
                    sent_at=timezone.now(),
                    metadata={
                        "delivery_error": error_text,
                        "action_url": payload.get("action_url", ""),
                    },
                )
            return message
        # The send may already have run (autocommit); reflect its outcome.
        message.refresh_from_db(fields=["email_status", "email_error", "email_sent", "updated_at"])
    return message


def mark_message_read(message):
    if message.read_at is None:
        message.read_at = timezone.now()
        message.save(update_fields=["read_at", "updated_at"])
    return message


def mark_messages_read(queryset):
    unread_queryset = queryset.filter(read_at__isnull=True)
    timestamp = timezone.now()
    # Realtime: remember who wrote the messages being read so their open
    # tabs can flip the ticks to "read" instantly (no extra poll).
    targets = list(
        unread_queryset.values_list("sender_id", "quote_request_id", "managed_job_id").distinct()
    )
    updated = unread_queryset.update(read_at=timestamp, updated_at=timestamp)
    if updated and targets:
        from realtime import events as realtime_events

        def _publish_reads() -> None:
            for sender_id, quote_request_id, managed_job_id in targets:
                if not sender_id:
                    continue
                if managed_job_id:
                    continue  # job reads publish with their audience (jobs.messaging)
                if quote_request_id:
                    realtime_events.publish(
                        sender_id,
                        "read",
                        {
                            "conversation": f"quote:{quote_request_id}",
                            "read_at": timestamp.isoformat(),
                        },
                    )

        transaction.on_commit(_publish_reads, robust=True)
    return updated

