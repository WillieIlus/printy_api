"""Manager calculator quotes: price, add client, send (law 45-48).

Flow: the manager prices a job (server-side matching over the calculator
spec, or an explicit shop/pricing snapshot from quote-prep), sets a markup
(percent or fixed), and sends it to a client identified by normalized
Kenyan phone and/or email. The printer price, markup, Printy fee and
client price are stored separately (on this record and on the underlying
QuoteFinancialSplit, via the existing partner-quote machinery). The
public token is unguessable (256-bit) and stored only as a SHA-256 hash;
public projections return manager display name, verified flag, spec,
final price, ready-by, status and expiry - never printer economics or
any contact details.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from accounts.models import User, UserProfile
from accounts.services.client_invites import create_client_invite, find_account_by_phone
from accounts.services.client_visibility import client_first_name
from accounts.services.phone import normalize_phone, set_origin_manager
from quotes.guardrails import validate_partner_markup_amount
from quotes.models import (
    EmailOutbox,
    ManagerCalculatorQuote,
    ManagerCalculatorQuoteAuditLog,
    Quote,
    QuoteRequest,
)
from quotes.partner_services import create_partner_quote
from shops.models import Shop


class DailySendLimitExceeded(Exception):
    """The manager has hit the configured daily send cap (law 48)."""


class SpeedPriceChanged(Exception):
    """The speed price the manager reviewed no longer matches the server's price."""


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _whole_kes(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _card_speed_total(spec: dict, speed_tier: str) -> Decimal:
    """The speed card's price for ``spec``: the same number the calculator shows."""
    from api.workflow_serializers import CalculatorConfigPreviewSerializer
    from services.pricing.calculator_preview import build_public_calculator_preview

    serializer = CalculatorConfigPreviewSerializer(data=dict(spec))
    if not serializer.is_valid():
        raise ValidationError("Check the job details in the calculator, then try again.")
    preview = build_public_calculator_preview(serializer.validated_data)
    for option in preview.get("speed_options") or []:
        if option.get("key") == speed_tier and option.get("total") not in (None, ""):
            return _whole_kes(option["total"])
    raise ValidationError("That speed is not available for this job.")


def resolve_speed_terms(*, spec: dict, speed_tier: str) -> dict:
    """Server-priced terms for one speed: card price, printer cost and ready-by.

    The client price starts from the speed card (what the manager picked), the
    printer's cost is the matched printer's price with the speed uplift (law 18),
    and the ready-by is the printer's own ready time for that speed (law 20).
    """
    from services.pricing.speed_tiers import build_speed_options, select_speed_option

    tier = str(speed_tier or "").strip().lower()
    base = _card_speed_total(spec, tier)
    shop, pricing_snapshot = _resolve_shop_and_pricing(
        shop=None, pricing_snapshot=None, spec_snapshot=spec
    )
    printer_price = _extract_printer_price(pricing_snapshot=pricing_snapshot, shop=shop)
    options = build_speed_options(
        shop=shop,
        product_category=str(spec.get("product_type") or "").strip().lower(),
        base_production_cost=printer_price,
    )
    option = select_speed_option(options=options, tier_key=tier)
    if option is None:
        raise ValidationError("This printer does not offer that speed for this job. Pick another speed.")
    return {
        "speed_tier": tier,
        "base": base,
        "shop": shop,
        "pricing_snapshot": pricing_snapshot,
        "printer_price": printer_price,
        "production": _money(option["production_total"]),
        "ready_by": datetime.fromisoformat(option["ready_by"]),
        "option": option,
    }


def _hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def _new_token() -> str:
    # 32 random bytes = 256 bits of entropy (law 47 requires at least 128).
    return secrets.token_urlsafe(32)


def _expiry_days() -> int:
    return int(getattr(settings, "QUOTE_SHARE_EXPIRY_DAYS", 7) or 7)


def _daily_limit() -> int:
    return int(getattr(settings, "MANAGER_QUOTE_DAILY_SEND_LIMIT", 50) or 0)


def _audit(record, event, *, actor=None, **metadata):
    return ManagerCalculatorQuoteAuditLog.objects.create(
        quote=record,
        event=event,
        actor=actor,
        metadata={k: str(v) for k, v in metadata.items()},
    )


def _check_daily_send_limit(manager):
    limit = _daily_limit()
    if limit <= 0:
        return
    today = timezone.localdate()
    sent_today = ManagerCalculatorQuoteAuditLog.objects.filter(
        quote__manager=manager,
        event__in=["sent", "resent"],
        created_at__date=today,
    ).count()
    if sent_today >= limit:
        raise DailySendLimitExceeded(
            f"You've reached today's sending limit ({limit} quotes). "
            "New quotes can be sent tomorrow."
        )


def _normalize_phone_input(raw) -> str:
    raw = str(raw or "").strip()
    if not raw:
        return ""
    try:
        return normalize_phone(raw)
    except Exception:
        raise ValidationError(
            "Enter a valid Kenyan phone number, for example 0712 345 678."
        )


def _normalize_email_input(raw) -> str:
    email = str(raw or "").strip().lower()
    if not email:
        return ""
    try:
        validate_email(email)
    except Exception:
        raise ValidationError("That email address doesn't look right — check for typos.")
    return email


def _validate_ready_by(ready_by):
    if ready_by is None:
        return None
    if timezone.is_naive(ready_by):
        ready_by = timezone.make_aware(ready_by, timezone.get_current_timezone())
    if ready_by <= timezone.now():
        raise ValidationError("Choose a ready-by date and time in the future.")
    return ready_by


def _resolve_client(*, manager, name, phone_normalized, email):
    """Find the client account for this contact, or start one (law 8-9).

    Returns (client_user, invite). A phone with no account creates a
    phone-first invite originated by this manager (origin stamps on
    claim); an email with no account stays pending until link-at-accept.
    """
    client_user = None
    if phone_normalized:
        found = find_account_by_phone(phone_normalized)
        if found is not None:
            if getattr(found, "role", "") != User.Role.CLIENT:
                raise ValidationError(
                    "That phone number belongs to an existing manager or printer account."
                )
            client_user = found
    if client_user is None and email:
        client_user = (
            User.objects.filter(email__iexact=email, role=User.Role.CLIENT).first()
        )
    invite = None
    if client_user is None and phone_normalized:
        try:
            invite, linked = create_client_invite(
                created_by=manager,
                name=name,
                phone=phone_normalized,
                email=email,
            )
        except ValueError as exc:
            raise ValidationError(str(exc))
        client_user = linked
    return client_user, invite


def _fee_decision(*, manager, client_user) -> bool:
    """Law 46: waived for this manager's own (origin) clients and for brand-new
    clients this manager is creating with this very send; charged otherwise."""
    if client_user is None:
        return True
    from pricing.services.fee_waiver import fee_waived_for_pair

    return fee_waived_for_pair(client=client_user, manager=manager)


def _extract_printer_price(*, pricing_snapshot, shop) -> Decimal:
    from quotes.partner_services import _as_dict, _extract_shop_preview, _money

    shop_entry = _extract_shop_preview(pricing_snapshot or {}, shop)
    preview = _as_dict(shop_entry.get("preview")) or shop_entry
    totals = _as_dict(preview.get("totals"))
    base = totals.get("shop_total") or totals.get("subtotal") or totals.get("grand_total")
    if base in (None, ""):
        # Production-match rows carry production_cost directly.
        base = shop_entry.get("production_cost") or preview.get("production_cost")
    if base in (None, ""):
        raise ValidationError("Production price is not available yet for the selected shop.")
    return _money(base)


def _resolve_shop_and_pricing(*, shop, pricing_snapshot, spec_snapshot):
    if shop is not None and pricing_snapshot:
        return shop, pricing_snapshot
    if spec_snapshot:
        from services.production_matching import build_partner_production_matches

        matches = build_partner_production_matches(dict(spec_snapshot))
        priced = [row for row in matches.get("results") or [] if row.get("price_available")]
        if not priced:
            raise ValidationError(
                matches.get("summary") or "No printer can price this job yet."
            )
        row = priced[0]
        matched_shop = Shop.objects.filter(pk=row.get("shop_id")).first()
        if matched_shop is None:
            raise ValidationError("No printer can price this job yet.")
        return matched_shop, matches.get("pricing_snapshot") or {}
    raise ValidationError("A priced printer option is required to create this quote.")


def _manager_public_name(manager) -> str:
    profile = UserProfile.objects.filter(user_id=manager.pk).first() if manager else None
    if profile is not None and str(profile.public_display_name or "").strip():
        return str(profile.public_display_name).strip()
    return str(getattr(manager, "name", "") or "").strip()


def share_link_for(record, plain_token: str) -> str:
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    path = f"/q/{plain_token}"
    return f"{base}{path}" if base else path


def build_share_message(record, plain_token: str) -> str:
    first_name = client_first_name(record.client_name)
    price = f"KES {record.client_price:,.0f}" if record.client_price else ""
    ready = ""
    if record.ready_by:
        ready = record.ready_by.strftime("ready by %a %d %b at %H:%M")
    bits = [f"Hi {first_name}, your print quote from {_manager_public_name(record.manager)}"]
    detail = " · ".join(part for part in [price, ready] if part)
    if detail:
        bits[0] = f"{bits[0]}: {detail}"
    return f"{bits[0]}. View and pay securely: {share_link_for(record, plain_token)}"


def _send_quote_email(record, *, idempotency_key: str):
    if not record.client_email:
        return None
    if (
        EmailOutbox.objects.filter(context__idempotency_key=idempotency_key).exists()
    ):
        return None
    plain = getattr(record, "_plain_token", "")
    link = share_link_for(record, plain) if plain else ""
    first_name = client_first_name(record.client_name)
    ready_line = (
        f"Ready by: {record.ready_by.strftime('%a %d %b %Y at %H:%M')}\n"
        if record.ready_by
        else ""
    )
    expiry_line = (
        f"This quote expires on {record.expires_at:%d %b %Y}.\n"
        if record.expires_at
        else ""
    )
    body = (
        f"Hi {first_name},\n\n"
        f"Your quote from {_manager_public_name(record.manager)} is ready.\n"
        f"Total: KES {record.client_price:,.0f}\n"
        f"{ready_line}"
        f"View your quote and pay securely: {link}\n"
        f"{expiry_line}\n"
        "Your payment is held by Printy until delivery.\n"
    )
    entry = EmailOutbox.objects.create(
        recipient=record.client_user,
        recipient_email=record.client_email,
        subject="Your print quote from Printy",
        body=body,
        status=EmailOutbox.Status.PENDING,
        quote_request=record.quote_request,
        quote=record.quote,
        context={
            "idempotency_key": idempotency_key,
            "kind": "manager_calculator_quote",
            "quote_id": record.id,
        },
    )
    # Printy sends this email itself. Defer to on_commit so the row exists in
    # the database when the (possibly threaded) sender reads it back.
    from quotes.messaging import _auto_send_email_outbox_entry

    transaction.on_commit(lambda: _auto_send_email_outbox_entry(entry))
    return entry


@transaction.atomic
def create_manager_calculator_quote(
    *,
    manager,
    client_name: str,
    client_phone: str = "",
    client_email: str = "",
    note: str = "",
    ready_by=None,
    spec_snapshot: dict | None = None,
    shop=None,
    pricing_snapshot: dict | None = None,
    markup_pct=None,
    markup_amount=None,
    send_now: bool = True,
    previous_version=None,
    speed_tier: str | None = None,
    expected_price=None,
):
    """Price + (optionally) send a manager calculator quote.

    Returns the record with ``_plain_token`` set (the one-time share token).
    Raises ValidationError for bad contact/ready-by/markup/pricing and
    DailySendLimitExceeded when today's send cap is reached.
    """
    name = str(client_name or "").strip()
    if not name:
        raise ValidationError("Enter the client's name.")
    phone_normalized = _normalize_phone_input(client_phone)
    email = _normalize_email_input(client_email)
    if not phone_normalized and not email:
        raise ValidationError("Enter the client's phone number or email address.")
    ready_by = _validate_ready_by(ready_by)
    if (markup_pct is None) == (markup_amount is None):
        raise ValidationError("Set a markup as a percentage or a fixed amount.")
    if send_now:
        _check_daily_send_limit(manager)

    speed = None
    split_override = None
    if speed_tier:
        # Speed-priced quote: the client pays the speed card price plus the
        # markup; the printer receives its speed-adjusted cost (law 18, 45).
        speed = resolve_speed_terms(spec=dict(spec_snapshot or {}), speed_tier=speed_tier)
        if expected_price is not None and _whole_kes(expected_price) != speed["base"]:
            raise SpeedPriceChanged(
                "The price for this speed has changed. Review the new price and send again."
            )
        shop = speed["shop"]
        pricing_snapshot = speed["pricing_snapshot"]
        printer_price = speed["production"]
        if markup_pct is not None:
            user_markup = _whole_kes(speed["base"] * _money(markup_pct) / Decimal("100"))
            markup_kind = ManagerCalculatorQuote.MarkupKind.PERCENT
            markup_value = _money(markup_pct)
        else:
            user_markup = _whole_kes(markup_amount)
            markup_kind = ManagerCalculatorQuote.MarkupKind.FIXED
            markup_value = user_markup
        client_total = speed["base"] + user_markup
        markup_amount_dec = client_total - printer_price
        try:
            validate_partner_markup_amount(base_price=printer_price, markup_amount=markup_amount_dec)
        except ValueError as exc:
            raise ValidationError(str(exc))
        split_override = {"production_cost": printer_price, "client_total": client_total}
        if ready_by is None:
            ready_by = speed["ready_by"]
    else:
        shop, pricing_snapshot = _resolve_shop_and_pricing(
            shop=shop, pricing_snapshot=pricing_snapshot, spec_snapshot=spec_snapshot
        )
        printer_price = _extract_printer_price(pricing_snapshot=pricing_snapshot, shop=shop)
        if markup_pct is not None:
            markup_amount_dec = (printer_price * _money(markup_pct) / Decimal("100")).quantize(
                Decimal("0.01")
            )
            markup_kind = ManagerCalculatorQuote.MarkupKind.PERCENT
            markup_value = _money(markup_pct)
        else:
            markup_amount_dec = _money(markup_amount)
            markup_kind = ManagerCalculatorQuote.MarkupKind.FIXED
            markup_value = markup_amount_dec
        try:
            validate_partner_markup_amount(base_price=printer_price, markup_amount=markup_amount_dec)
        except ValueError as exc:
            raise ValidationError(str(exc))

    client_user, _invite = _resolve_client(
        manager=manager, name=name, phone_normalized=phone_normalized, email=email
    )
    fee_waived = _fee_decision(manager=manager, client_user=client_user)

    calculator_inputs = dict(spec_snapshot or {})
    if speed is not None:
        calculator_inputs["speed_tier"] = speed["speed_tier"]
        calculator_inputs["price_basis"] = "speed_card"
    if ready_by is not None:
        calculator_inputs["ready_by"] = ready_by.isoformat()
        calculator_inputs["requested_deadline"] = ready_by.isoformat()

    payload = create_partner_quote(
        partner_user=manager,
        shop=shop,
        client_user=client_user,
        client_name=name,
        client_email=email,
        client_phone=phone_normalized,
        calculator_inputs_snapshot=calculator_inputs,
        pricing_snapshot=pricing_snapshot,
        partner_markup=markup_amount_dec,
        note=note or "Your print quote is ready.",
        save_as_draft=not send_now,
        fee_waived=fee_waived,
        speed_split=split_override,
    )
    preview = payload.get("preview") or {}
    quote_request = payload["quote_request"]
    if speed is not None:
        from services.pricing.speed_tiers import apply_speed_selection

        apply_speed_selection(quote_request=quote_request, option=speed["option"])
    quote = payload["quote"]
    now = timezone.now()
    expires_at = now + timedelta(days=_expiry_days()) if send_now else None
    if send_now:
        quote.expires_at = expires_at
        quote.save(update_fields=["expires_at", "updated_at"])
    if ready_by is not None and quote_request.due_date != ready_by:
        quote_request.due_date = ready_by
        quote_request.save(update_fields=["due_date", "updated_at"])

    plain_token = _new_token()
    record = ManagerCalculatorQuote.objects.create(
        manager=manager,
        shop=shop,
        quote_request=quote_request,
        quote=quote,
        client_user=client_user,
        client_name=name,
        client_phone_normalized=phone_normalized,
        client_email=email,
        note=note or "",
        ready_by=ready_by,
        spec_snapshot=calculator_inputs,
        pricing_snapshot=pricing_snapshot or {},
        printer_price=_money(preview.get("production_estimate") or printer_price),
        markup_kind=markup_kind,
        markup_value=markup_value,
        markup_amount=markup_amount_dec,
        printy_fee=(
            _money(quote.financial_split.printy_fee)
            if split_override is not None
            else _money(preview.get("printy_fee") or 0)
        ),
        client_price=_money(preview.get("client_price") or (printer_price + markup_amount_dec)),
        fee_waived=fee_waived,
        status=ManagerCalculatorQuote.Status.SENT if send_now else ManagerCalculatorQuote.Status.DRAFT,
        # Drafts get their token at send time (plaintext exists only then).
        token_hash=_hash_token(plain_token) if send_now else "",
        version=(previous_version.version + 1) if previous_version is not None else 1,
        previous_version=previous_version,
        expires_at=expires_at,
        sent_at=now if send_now else None,
    )
    record._plain_token = plain_token if send_now else ""
    _audit(record, "created", actor=manager, version=record.version)
    if send_now:
        _audit(record, "sent", actor=manager)
        from jobs.manager_assignments import mark_manager_responded_for_quote_request
        from jobs.models import JobManagerAssignment

        mark_manager_responded_for_quote_request(
            quote_request,
            manager,
            status=JobManagerAssignment.Status.QUOTED,
        )
        _send_quote_email(
            record, idempotency_key=f"mgr-calc-quote:{record.id}:email:v{record.version}"
        )
    return record


@transaction.atomic
def send_manager_calculator_quote(record, *, actor):
    """Draft -> sent transition (law 48)."""
    if record.status != ManagerCalculatorQuote.Status.DRAFT:
        raise ValidationError("Only a draft quote can be sent.")
    _check_daily_send_limit(record.manager)
    now = timezone.now()
    record.status = ManagerCalculatorQuote.Status.SENT
    record.sent_at = now
    record.expires_at = now + timedelta(days=_expiry_days())
    update_fields = ["status", "sent_at", "expires_at", "updated_at"]
    if not record.token_hash:
        plain_token = _new_token()
        record.token_hash = _hash_token(plain_token)
        record._plain_token = plain_token
        update_fields.append("token_hash")
    record.save(update_fields=update_fields)

    quote = record.quote
    if quote is not None:
        quote.status = Quote.SENT
        quote.sent_at = now
        quote.expires_at = record.expires_at
        quote.sent_to_client_at = now
        quote.sent_to_client_by = actor
        quote.client_quote_status = "sent"
        quote.save(
            update_fields=[
                "status",
                "sent_at",
                "expires_at",
                "sent_to_client_at",
                "sent_to_client_by",
                "client_quote_status",
                "updated_at",
            ]
        )
        from quotes.services_workflow import _ensure_share_link

        _ensure_share_link(quote, user=record.manager)
    if record.quote_request is not None:
        record.quote_request.status = QuoteRequest.QUOTED
        record.quote_request.save(update_fields=["status", "updated_at"])
    _audit(record, "sent", actor=actor)
    if record.quote_request_id:
        from jobs.manager_assignments import mark_manager_responded_for_quote_request
        from jobs.models import JobManagerAssignment

        mark_manager_responded_for_quote_request(
            record.quote_request,
            actor,
            status=JobManagerAssignment.Status.QUOTED,
        )
    if record.quote_request_id or record.quote_id:
        from jobs.order_events import record_order_event

        record_order_event(
            event_type="quote_sent",
            actor=actor,
            actor_role="manager",
            quote_request=record.quote_request,
            quote=record.quote,
            recipient_users=[record.client_user] if record.client_user_id else [],
            payload={
                "quote_id": record.id,
                "version": record.version,
                "total": str(record.client_price),
                "expires_at": record.expires_at.isoformat() if record.expires_at else None,
            },
        )
    if record.quote_request_id:
        from notifications.fanout import emit_event

        emit_event(
            "quote_sent",
            quote_request=record.quote_request,
            actor=actor,
            extra={"quote_id": record.quote_id, "cycle": f"mgr-calc-send:{record.id}:v{record.version}"},
        )
    _send_quote_email(
        record, idempotency_key=f"mgr-calc-quote:{record.id}:email:v{record.version}"
    )
    return record


def resend_manager_calculator_quote(record, *, actor):
    if record.status not in (
        ManagerCalculatorQuote.Status.SENT,
        ManagerCalculatorQuote.Status.VIEWED,
    ):
        raise ValidationError("Only a sent quote can be resent.")
    _check_daily_send_limit(record.manager)
    _audit(record, "resent", actor=actor)
    _send_quote_email(
        record,
        idempotency_key=f"mgr-calc-quote:{record.id}:email:resend:{record.updated_at.isoformat()}",
    )
    return record


@transaction.atomic
def revise_manager_calculator_quote(record, *, actor, **overrides):
    """Edit after sending = new version; the old link points at it (law 47)."""
    if record.status not in (
        ManagerCalculatorQuote.Status.SENT,
        ManagerCalculatorQuote.Status.VIEWED,
        ManagerCalculatorQuote.Status.EXPIRED,
    ):
        raise ValidationError("This quote version can no longer be edited.")
    speed_tier = None
    markup_pct = overrides.get("markup_pct")
    markup_amount = overrides.get("markup_amount", record.markup_amount)
    if (record.spec_snapshot or {}).get("price_basis") == "speed_card":
        speed_tier = (record.spec_snapshot or {}).get("speed_tier") or None
        if "markup_pct" not in overrides and "markup_amount" not in overrides:
            if record.markup_kind == ManagerCalculatorQuote.MarkupKind.PERCENT:
                markup_pct = record.markup_value
            else:
                markup_amount = record.markup_value
        if markup_pct is not None:
            markup_amount = None
    new_record = create_manager_calculator_quote(
        manager=record.manager,
        client_name=overrides.get("client_name", record.client_name),
        client_phone=overrides.get("client_phone", record.client_phone_normalized),
        client_email=overrides.get("client_email", record.client_email),
        note=overrides.get("note", record.note),
        ready_by=overrides.get("ready_by", record.ready_by),
        spec_snapshot=overrides.get("spec_snapshot", record.spec_snapshot),
        shop=overrides.get("shop", record.shop),
        pricing_snapshot=overrides.get("pricing_snapshot", record.pricing_snapshot),
        markup_pct=markup_pct,
        markup_amount=markup_amount,
        send_now=True,
        previous_version=record,
        speed_tier=speed_tier,
    )
    record.status = ManagerCalculatorQuote.Status.SUPERSEDED
    record.superseded_at = timezone.now()
    record.save(update_fields=["status", "superseded_at", "updated_at"])
    _audit(record, "superseded", actor=actor, new_quote_id=new_record.id)
    if record.quote is not None and getattr(record.quote, "client_quote_status", "") != "superseded":
        record.quote.client_quote_status = "superseded"
        record.quote.save(update_fields=["client_quote_status", "updated_at"])
    return new_record


def _latest_payment(record):
    if record.quote_id is None:
        return None
    from payments.models import Payment

    return Payment.objects.filter(quote=record.quote).order_by("-id").first()


def _tag_job_manager_sourced(record):
    job = None
    payment = _latest_payment(record)
    if payment is not None and payment.managed_job_id:
        job = payment.managed_job
    elif record.quote_request_id:
        job = record.quote_request.managed_jobs.order_by("-id").first()
    if job is None:
        return
    metadata = dict(job.workflow_metadata or {})
    if "manager_sourced" not in metadata:
        metadata["manager_sourced"] = {
            "quote_id": record.id,
            "manager_id": record.manager_id,
            "source": "manager_calculator_quote",
        }
        job.workflow_metadata = metadata
        job.save(update_fields=["workflow_metadata", "updated_at"])


def sync_manager_calculator_quote_status(record):
    """Lazy lifecycle transitions (expiry, paid) with audit rows once each."""
    now = timezone.now()
    if (
        record.status
        in (ManagerCalculatorQuote.Status.SENT, ManagerCalculatorQuote.Status.VIEWED)
        and record.expires_at is not None
        and record.expires_at <= now
    ):
        record.status = ManagerCalculatorQuote.Status.EXPIRED
        record.expired_at = now
        record.save(update_fields=["status", "expired_at", "updated_at"])
        _audit(record, "expired")
        return record
    if record.status == ManagerCalculatorQuote.Status.ACCEPTED:
        payment = _latest_payment(record)
        if payment is not None and payment.status == "paid":
            record.status = ManagerCalculatorQuote.Status.PAID
            record.paid_at = payment.confirmed_at or now
            record.save(update_fields=["status", "paid_at", "updated_at"])
            _audit(record, "paid")
            _tag_job_manager_sourced(record)
    return record


def resolve_public_token(token: str):
    record = ManagerCalculatorQuote.objects.filter(token_hash=_hash_token(token or "")).first()
    return record


def _public_spec_items(record) -> list[dict]:
    spec = record.spec_snapshot or {}
    product = str(spec.get("product_type") or spec.get("product_name") or "Print job")
    product = product.replace("_", " ").replace("-", " ").strip().title()
    size = spec.get("finished_size") or spec.get("size_label") or ""
    return [
        {
            "product_name": product,
            "title": product,
            "quantity": spec.get("quantity"),
            "size_label": size,
            "sides": spec.get("print_sides") or spec.get("sides") or "",
            "finishing_label": "",
            "line_total": None,
        }
    ]


def public_payload(record, *, viewer=None):
    """The contact-free public projection (law 47). Caller handles draft->404."""
    sync_manager_calculator_quote_status(record)
    manager = record.manager
    profile = UserProfile.objects.filter(user_id=manager.pk).first() if manager else None
    job = (
        record.quote_request.managed_jobs.order_by("-id").first()
        if record.quote_request_id
        else None
    )
    quote_request = record.quote_request if record.quote_request_id else None
    manager_assigned = bool(quote_request and quote_request.assigned_manager_id)
    job_code_value = ""
    if job is not None:
        from jobs.job_codes import job_code

        job_code_value = job_code(job)
    payment = _latest_payment(record)
    payment_outcome_value = None
    if payment is not None:
        from payments.outcomes import payment_outcome as _payment_outcome

        payment_outcome_value = _payment_outcome(payment)
    is_owner_viewer = bool(
        viewer is not None
        and getattr(viewer, "is_authenticated", False)
        and viewer.pk
        in {record.client_user_id, record.quote_request.created_by_id if record.quote_request else None}
    )
    artwork_block = ""
    if record.quote_request_id:
        try:
            from quotes.artwork_review import payment_block_reason

            artwork_block = payment_block_reason(record.quote_request) or ""
        except Exception:  # pragma: no cover
            artwork_block = ""
    state_map = {
        ManagerCalculatorQuote.Status.SENT: "ok",
        ManagerCalculatorQuote.Status.VIEWED: "ok",
        ManagerCalculatorQuote.Status.ACCEPTED: "accepted",
        ManagerCalculatorQuote.Status.PAID: "paid",
        ManagerCalculatorQuote.Status.EXPIRED: "expired",
        ManagerCalculatorQuote.Status.SUPERSEDED: "updated",
        ManagerCalculatorQuote.Status.VOIDED: "voided",
    }
    payload = {
        "state": state_map.get(record.status, "invalid"),
        "kind": "calculator",
        "quote_id": record.quote_id,
        "quote_request_id": record.quote_request_id,
        "reference": getattr(record.quote, "quote_reference", "") if record.quote else "",
        "manager_name": _manager_public_name(manager),
        # "Verified" is shown only when a manager is actually assigned to the
        # request (not inferred from creator links on unassigned rows).
        "manager_verified": bool(profile and profile.manager_verified and manager_assigned),
        "items": _public_spec_items(record),
        "price": {"amount": str(record.client_price), "currency": "KES"},
        "ready_at": record.ready_by.isoformat() if record.ready_by else None,
        "ready_label": "",
        "expires_at": record.expires_at.isoformat() if record.expires_at else None,
        "job_code": job_code_value,
        "payment_id": payment.id if (is_owner_viewer and payment is not None) else None,
        "payment_status": payment.status if (is_owner_viewer and payment is not None) else "",
        # Owner-only buyer outcome, same gating as payment_id above.
        "payment_outcome": payment_outcome_value if is_owner_viewer else None,
        "artwork_block_reason": artwork_block,
    }
    if record.status == ManagerCalculatorQuote.Status.SUPERSEDED and record.next_versions.exists():
        newest = record.next_versions.order_by("-id").first()
        payload["new_version_id"] = newest.id if newest else None
        # The calculator token itself is stored only as a hash, so the link
        # target is the new version's legacy share token (same quote), which
        # /q/<token> resolves through the share-link path.
        new_token = ""
        if newest is not None and newest.quote_id:
            link = newest.quote.share_links.order_by("-id").first()
            new_token = link.token if link is not None else ""
        payload["new_token"] = new_token
    return payload


def mark_viewed(record, *, actor=None):
    if record.status == ManagerCalculatorQuote.Status.SENT:
        record.status = ManagerCalculatorQuote.Status.VIEWED
        record.viewed_at = timezone.now()
        record.save(update_fields=["status", "viewed_at", "updated_at"])
        _audit(record, "viewed", actor=actor)


@transaction.atomic
def accept_manager_calculator_quote(record, *, user):
    """Idempotent acceptance (law 48): same payment on repeat, never a second."""
    sync_manager_calculator_quote_status(record)
    if record.status == ManagerCalculatorQuote.Status.DRAFT:
        raise ValidationError("This quote has not been sent yet.")
    if record.status == ManagerCalculatorQuote.Status.SUPERSEDED:
        raise ValidationError("This quote was replaced by a newer version.")
    if record.status == ManagerCalculatorQuote.Status.EXPIRED:
        raise ValidationError("This quote has expired.")
    if record.status == ManagerCalculatorQuote.Status.VOIDED:
        raise ValidationError(
            "This quote was withdrawn because the job moved to another manager."
        )

    if getattr(user, "role", "") != User.Role.CLIENT:
        raise PermissionDenied("Sign in with a client account to accept this quote.")

    profile = UserProfile.objects.filter(user_id=user.pk).first()
    user_phone = (profile.phone_normalized if profile else "") or ""
    matches = (
        record.client_user_id == user.pk
        or (record.client_phone_normalized and user_phone == record.client_phone_normalized)
        or (
            record.client_email
            and str(getattr(user, "email", "") or "").lower() == record.client_email.lower()
        )
    )
    if not matches:
        raise PermissionDenied(
            "Sign in with the phone or email this quote was sent to."
        )

    # Link the client to this quote + the manager's client list (law 48).
    # Origin stamps only for manager-created records (invite claim or
    # email-only new signup); a pre-existing marketplace client keeps NULL.
    already_linked = record.client_user_id is not None
    if not already_linked:
        record.client_user = user
        record.save(update_fields=["client_user", "updated_at"])
        if record.quote_request_id and record.quote_request.on_behalf_of_id is None:
            record.quote_request.on_behalf_of = user
            record.quote_request.save(update_fields=["on_behalf_of", "updated_at"])
        if record.client_phone_normalized:
            from accounts.models import ClientInvite

            has_invite = ClientInvite.objects.filter(
                phone_normalized=record.client_phone_normalized,
                created_by_id=record.manager_id,
            ).exists()
            if has_invite:
                set_origin_manager(user, record.manager)
        else:
            set_origin_manager(user, record.manager)

    from quotes.acceptance import accept_quote_for_payment

    try:
        quote, payment = accept_quote_for_payment(
            quote=record.quote,
            accepted_by=user,
            payer_phone=record.client_phone_normalized or user_phone,
        )
    except ValidationError as exc:
        payment = _latest_payment(record)
        if payment is not None and payment.status == "paid":
            sync_manager_calculator_quote_status(record)
            return _accept_result(record, payment)
        raise
    if record.status not in (
        ManagerCalculatorQuote.Status.ACCEPTED,
        ManagerCalculatorQuote.Status.PAID,
    ):
        record.status = ManagerCalculatorQuote.Status.ACCEPTED
        record.accepted_at = record.accepted_at or timezone.now()
        record.save(update_fields=["status", "accepted_at", "updated_at"])
        _audit(record, "accepted", actor=user)
    sync_manager_calculator_quote_status(record)
    return _accept_result(record, payment)


def _accept_result(record, payment):
    from jobs.job_codes import job_code

    job = None
    if payment is not None and getattr(payment, "managed_job_id", None):
        job = payment.managed_job
    elif record.quote_request_id:
        job = record.quote_request.managed_jobs.order_by("-id").first()
    return {
        "state": record.status,
        "payment_id": payment.id if payment else None,
        "payment_status": payment.status if payment else "",
        "job_code": job_code(job) if job is not None else "",
        "quote_id": record.quote_id,
        "client_price": str(record.client_price),
        "fee_waived": bool(record.fee_waived),
    }


__all__ = [
    "DailySendLimitExceeded",
    "SpeedPriceChanged",
    "accept_manager_calculator_quote",
    "build_share_message",
    "create_manager_calculator_quote",
    "mark_viewed",
    "public_payload",
    "resend_manager_calculator_quote",
    "resolve_public_token",
    "resolve_speed_terms",
    "revise_manager_calculator_quote",
    "send_manager_calculator_quote",
    "share_link_for",
    "sync_manager_calculator_quote_status",
]
