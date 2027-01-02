"""Read-only Job Ticket endpoint: ``GET /api/tickets/<JT-or-QR-reference>/``.

One ticket (the ``QuoteRequest`` root, customer-facing "Job Ticket")
connects the whole journey through existing FKs: the canonical
``ManagedJob`` (if any), the single ``QuoteRequestMessage`` thread (the same
conversation before and after payment), order events, files and payments are
federated read-only — viewing never creates, copies or moves records.

Role-projected. The public JT/QR reference is an identifier, not a
credential: possession of it grants nothing by itself, and the payload never
exposes delivery secrets (handover PIN/OTP), buyer contacts to non-buyers,
shop identity/pricing to buyers, or manager margin. Admin serializers are
never reused here; every section is built by the existing role-aware
projections.

Signed-in parties use their account (buyer/manager/printer/admin). A
non-signed-in guest who created the ticket without an account
(``POST /api/quote-requests/guest-by-phone/`` — the phone was already
OTP-verified at submission) views it with the buyer projection by passing
``?phone=<number on the ticket>`` (or ``?email=``), mirroring the Law 7.7 /
Law 11 signed-out track lookup. Guest access is limited to guest-created
tickets (``created_by`` is null); account holders must sign in. Unknown
references, missing/wrong contacts and non-guest tickets for signed-out
callers all return the same generic 404 so the endpoint cannot be used to
probe which references exist, and lookups are throttled per IP and per
reference.
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api.throttling import TicketLookupIPThrottle, TicketLookupReferenceThrottle

from accounts.services.client_visibility import (
    client_user_for_quote_request,
    manager_can_see_client_identity,
)
from accounts.services.roles import (
    ActiveRoleNotHeld,
    get_request_active_role_raw,
    validate_active_role,
)
from jobs.canonical_job import (
    canonical_managed_job_for_request,
    duplicate_managed_job_count,
)
from quotes.models import QuoteRequestMessage
from quotes.ticket_references import (
    public_reference_for_request,
    resolve_job_ticket_request,
    ticket_aliases_for_request,
)

THREAD_LIMIT = 500
TIMELINE_LIMIT = 200

_MESSAGE_ROLE_BY_VIEWER = {
    "buyer": "client",
    "manager": "manager",
    "printer": "printer",
    "admin": "manager",
}


ACTIVE_ROLE_TO_TICKET_VIEWER = {
    "client": "buyer",
    "partner": "manager",
    "production": "printer",
    "super_admin": "admin",
}
_TICKET_VIEWER_PRECEDENCE = ("admin", "manager", "buyer", "printer")


def ticket_viewer_roles(*, user, quote_request, job) -> set[str]:
    """Return every ticket projection this user legitimately holds."""
    roles: set[str] = set()
    if not getattr(user, "is_authenticated", False):
        return roles
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        roles.add("admin")
    if (
        quote_request.assigned_manager_id == user.id
        or quote_request.created_by_manager_id == user.id
        or (job is not None and job.broker_id == user.id)
    ):
        roles.add("manager")
    try:
        calculator_quote = quote_request.manager_calculator_quote
    except ObjectDoesNotExist:
        calculator_quote = None
    if calculator_quote is not None and calculator_quote.manager_id == user.id:
        roles.add("manager")
    if (
        quote_request.created_by_id == user.id
        or quote_request.on_behalf_of_id == user.id
        or (job is not None and job.client_id == user.id)
    ):
        roles.add("buyer")
    if quote_request.shop_id and quote_request.shop.owner_id == user.id:
        roles.add("printer")
    if quote_request.quotes.filter(shop__owner=user).exists():
        roles.add("printer")
    if job is not None and job.assigned_shop_id and job.assigned_shop.owner_id == user.id:
        roles.add("printer")
    return roles


def ticket_viewer_role(
    *, user, quote_request, job, requested_role: str | None = None
) -> str | None:
    """Select the active projection, or the established precedence."""
    roles = ticket_viewer_roles(user=user, quote_request=quote_request, job=job)
    if not roles:
        return None
    wanted = ACTIVE_ROLE_TO_TICKET_VIEWER.get(requested_role or "")
    if wanted in roles:
        return wanted
    return next(role for role in _TICKET_VIEWER_PRECEDENCE if role in roles)


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, dt_timezone.utc)
        return value.astimezone(dt_timezone.utc).isoformat()
    return str(value)


def _parse_iso(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed.astimezone(dt_timezone.utc)


def _request_message_items(*, quote_request, viewer_role: str, user):
    """Pre-job conversation rows (managed_job null) from the one message store.

    Mirrors ``jobs.messaging.visible_messages`` audience rules so federation
    never widens visibility: buyers see client/manager-audience rows, printers
    see manager/printer-audience rows, manager/admin see the whole thread.
    """
    from jobs.card_projection import _project_actor_role, _thread_item
    from jobs.messaging import sender_label

    message_role = _MESSAGE_ROLE_BY_VIEWER[viewer_role]
    queryset = (
        QuoteRequestMessage.objects.filter(
            quote_request=quote_request, managed_job__isnull=True
        )
        .select_related("sender", "recipient", "quote")
        .order_by("created_at", "id")
    )
    if viewer_role == "buyer":
        queryset = queryset.filter(
            sender_role__in=[
                QuoteRequestMessage.SenderRole.CLIENT,
                QuoteRequestMessage.SenderRole.MANAGER,
            ]
        ).filter(
            Q(visibility="")
            | Q(visibility=QuoteRequestMessage.JobVisibility.CLIENT_MANAGER)
        )
    elif viewer_role == "printer":
        queryset = queryset.filter(
            sender_role__in=[
                QuoteRequestMessage.SenderRole.MANAGER,
                QuoteRequestMessage.SenderRole.PRINTER,
                QuoteRequestMessage.SenderRole.SYSTEM,
            ]
        ).filter(
            Q(visibility="")
            | Q(visibility=QuoteRequestMessage.JobVisibility.MANAGER_PRINTER)
        )

    role_map = {
        "client": "buyer",
        "manager": "manager",
        "printer": "printer",
        "system": "system",
    }
    items = []
    for message in queryset:
        sender_role = _project_actor_role(
            role_map.get(str(message.sender_role or ""), "system"), viewer_role
        )
        item = _thread_item(
            item_id=f"message-{message.id}",
            item_type="message",
            at=message.created_at,
            viewer_role=viewer_role,
            actor_role=sender_role,
            actor_name=sender_label(message, message_role, user),
            title="Message",
            body=message.body,
            stage=message.stage or None,
            metadata={},
        )
        # Expose the projected role for clients which consume message rows
        # directly; never expose a legacy raw SHOP value here.
        item["sender_role"] = sender_role
        items.append(item)
    return items


def _request_attachment_items(*, quote_request, job, viewer_role: str, user):
    """Request-level uploads (artwork attached before a job existed)."""
    from jobs.card_projection import _thread_item

    client_user = (getattr(job, "client", None) if job is not None else None) or (
        client_user_for_quote_request(quote_request)
    )
    manager_pre_escrow = viewer_role == "manager" and not manager_can_see_client_identity(
        user, client_user=client_user, job=job, quote_request=quote_request
    )
    items = []
    attachments = quote_request.attachments.all().order_by("created_at", "id")
    for attachment in attachments:
        raw_name = (attachment.name or "").strip() or str(
            getattr(attachment.file, "name", "") or ""
        ).rsplit("/", 1)[-1]
        if viewer_role == "printer" or manager_pre_escrow:
            filename = "Artwork file"
        else:
            filename = raw_name or "Artwork file"
        items.append(
            _thread_item(
                item_id=f"attachment-{attachment.id}",
                item_type="artwork",
                at=attachment.created_at,
                viewer_role=viewer_role,
                actor_role="buyer",
                actor_name="You" if viewer_role == "buyer" else "Buyer",
                title="Artwork file shared",
                body=filename,
                metadata={},
            )
        )
    return items


def _federated_thread(*, quote_request, job, viewer_role: str, user):
    """One chronological thread: request conversation + job card thread + uploads."""
    from jobs.card_projection import build_thread

    raw_items = _request_message_items(
        quote_request=quote_request, viewer_role=viewer_role, user=user
    )
    raw_items.extend(
        _request_attachment_items(
            quote_request=quote_request, job=job, viewer_role=viewer_role, user=user
        )
    )
    sortable: list[tuple[datetime, str, dict]] = []
    for item in raw_items:
        sortable.append(
            (
                _parse_iso(item.pop("_sort_at", None)) or _parse_iso(item.get("at")),
                str(item.pop("_sort_id", item.get("id", ""))),
                item,
            )
        )
    if job is not None:
        for item in build_thread(job, viewer_role=viewer_role, user=user):
            sortable.append(
                (_parse_iso(item.get("at")), str(item.get("id", "")), item)
            )
    sortable.sort(key=lambda row: (row[0] or datetime.min.replace(tzinfo=dt_timezone.utc), row[1]))
    for _, _, item in sortable:
        if isinstance(item.get("at"), datetime):
            item["at"] = _iso(item["at"])
    truncated = len(sortable) > THREAD_LIMIT
    items = [item for _, _, item in sortable]
    if truncated:
        items = items[-THREAD_LIMIT:]
    return items, truncated


def _project_order_event(payload: dict, viewer_role: str) -> dict:
    """Role-mask actor identity on timeline events (never widen visibility)."""
    if viewer_role not in {"buyer", "printer"}:
        return payload
    actor_role = str(payload.get("actor_role") or "").lower()
    if payload.get("is_sender"):
        payload["actor_name"] = "You"
    elif viewer_role == "buyer":
        if any(token in actor_role for token in ("manager", "partner", "broker", "ops")):
            payload["actor_name"] = "Your Printy manager"
        elif any(token in actor_role for token in ("printer", "shop", "production")):
            payload["actor_name"] = "Printer"
        else:
            payload["actor_name"] = "Printy"
    else:  # printer viewer
        if any(token in actor_role for token in ("client", "buyer", "customer")):
            payload["actor_name"] = "Client"
        elif any(token in actor_role for token in ("manager", "partner", "broker", "ops")):
            payload["actor_name"] = "Manager"
        else:
            payload["actor_name"] = "Printy"
    payload.pop("actor_user_id", None)
    return payload


def _timeline_items(*, quote_request, job, viewer_role: str, user):
    from jobs.order_events import (
        order_events_for_job,
        order_events_for_quote_request,
        serialize_order_event,
    )

    events = order_events_for_job(job) if job is not None else (
        order_events_for_quote_request(quote_request)
    )
    fetched = list(events.order_by("-created_at", "-id")[: TIMELINE_LIMIT + 1])
    truncated = len(fetched) > TIMELINE_LIMIT
    fetched = fetched[:TIMELINE_LIMIT]
    fetched.reverse()
    items = [
        _project_order_event(serialize_order_event(event, user), viewer_role)
        for event in fetched
    ]
    return items, truncated


def build_job_ticket_payload(*, quote_request, job, viewer_role: str, user) -> dict:
    """Assemble the role-projected ticket payload. Read-only; creates nothing."""
    from jobs.card_projection import build_job_card
    from jobs.ticket_projection import build_ticket
    from quotes.quote_projection import build_quote_card

    ticket_reference = public_reference_for_request(quote_request)
    ticket_subject = job if job is not None else quote_request
    ticket = build_ticket(ticket_subject, viewer_role=viewer_role, viewer_user=user)

    quote_item = build_quote_card(
        quote_request, viewer_role=viewer_role, user=user
    )["quotes"][0]

    card_item = None
    if job is not None:
        card_envelope = build_job_card(job, viewer_role=viewer_role, user=user)
        jobs_list = card_envelope.get("jobs") or []
        card_item = jobs_list[0] if jobs_list else None
        if card_item is not None:
            # The handover code is a private buyer receipt credential: the
            # ticket payload (parcel-safe identifier resolution) never
            # exposes it, even though the legacy card projection does for
            # delivered jobs. Buyer receipt uses the tracked-jobs payload.
            card_item.pop("handover_code", None)
            delivery_block = card_item.get("delivery")
            if isinstance(delivery_block, dict):
                delivery_block.pop("handover_code", None)

    thread_items, thread_truncated = _federated_thread(
        quote_request=quote_request, job=job, viewer_role=viewer_role, user=user
    )
    timeline_items, timeline_truncated = _timeline_items(
        quote_request=quote_request, job=job, viewer_role=viewer_role, user=user
    )

    duplicate_count = duplicate_managed_job_count(quote_request)
    anomalies = (
        {"duplicate_managed_jobs": duplicate_count} if duplicate_count > 1 else {}
    )

    return {
        "ticket": ticket,
        "reference": ticket_reference,
        "ticket_reference": ticket_reference,
        "ticket_id": ticket_reference,
        "legacy_references": ticket_aliases_for_request(quote_request),
        "quote_request_id": quote_request.pk,
        "job_id": job.pk if job is not None else None,
        "managed_reference": job.managed_reference if job is not None else None,
        "viewer_role": viewer_role,
        "quote": quote_item,
        "card": card_item,
        "thread": thread_items,
        "thread_truncated": thread_truncated,
        "timeline": timeline_items,
        "timeline_truncated": timeline_truncated,
        "anomalies": anomalies,
    }


def _significant_phone(value) -> str:
    """Return the comparable digits for local/international Kenyan numbers."""
    digits = "".join(character for character in str(value or "") if character.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


def _guest_contact_matches(*, request, quote_request) -> bool:
    """Check the contact stored on a genuinely guest-created ticket.

    Account-linked requests never use this fallback, even when the caller
    knows their contact details. Phone comparison accepts the local and
    international forms used by the existing signed-out tracking endpoints.
    """
    if any(
        getattr(quote_request, field, None) is not None
        for field in ("created_by_id", "on_behalf_of_id", "created_by_manager_id")
    ):
        return False

    provided_email = str(request.query_params.get("email") or "").strip().lower()
    stored_email = str(quote_request.customer_email or "").strip().lower()
    if provided_email and stored_email and provided_email == stored_email:
        return True

    provided_phone = str(request.query_params.get("phone") or "").strip()
    significant = _significant_phone(provided_phone)
    if not significant:
        return False
    stored_phone = _significant_phone(quote_request.customer_phone)
    return bool(stored_phone and significant == stored_phone)


class JobTicketView(APIView):
    """GET /api/tickets/<reference>/ — JT, legacy QR, or a job reference.

    Authenticated parties keep their existing role-based access. Anonymous
    callers can read only a guest-created ticket after supplying its stored
    phone or email; every anonymous failure is the same generic 404.
    """

    permission_classes = [AllowAny]
    throttle_classes = [TicketLookupIPThrottle, TicketLookupReferenceThrottle]

    @staticmethod
    def _not_found():
        return Response(
            {"detail": "Job ticket not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    def get(self, request, reference):
        quote_request = resolve_job_ticket_request(reference)
        if quote_request is None:
            return self._not_found()
        job = canonical_managed_job_for_request(quote_request)
        user = getattr(request, "user", None)
        authenticated = bool(user is not None and getattr(user, "is_authenticated", False))

        if authenticated:
            raw_role = get_request_active_role_raw(request)
            try:
                validated_role = validate_active_role(user, raw_role)
            except ActiveRoleNotHeld as exc:
                return Response(
                    {"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN
                )
            requested_role = validated_role if raw_role not in (None, "") else None
            viewer_role = ticket_viewer_role(
                user=user,
                quote_request=quote_request,
                job=job,
                requested_role=requested_role,
            )
            if viewer_role is None:
                return Response(
                    {"detail": "Not authorized."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            if not _guest_contact_matches(request=request, quote_request=quote_request):
                return self._not_found()
            viewer_role = "buyer"
            # Projections accept a nullable viewer. Do not pass AnonymousUser
            # through account-only code paths for a contact-verified guest.
            user = None

        return Response(
            build_job_ticket_payload(
                quote_request=quote_request,
                job=job,
                viewer_role=viewer_role,
                user=user,
            )
        )
