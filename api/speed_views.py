"""Speed tier options and quote selection (prompt 6).

The numbers are computed in ``services.pricing.speed_tiers``; these views only
validate input and project what each role may see. Buyer payloads contain the
price and time only — never shop identity or a cost breakdown.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.visibility import projection_role_for_request
from catalog.models import Product
from pricing.services.fee_waiver import fee_waived_for_quote_request
from pricing.services.platform_fee_policy import calculate_financial_split, create_quote_financial_split
from quotes.choices import QuoteOfferStatus
from quotes.guardrails import validate_partner_markup_amount
from quotes.models import Quote, QuoteFinancialSplit, QuoteRequest
from quotes.speed_offer import build_speed_offer_rows, buyer_speed_from_snapshot
from pricing.models import ShopSpeedTierOptIn, SpeedTier
from services.pricing.role_projection import ROLE_MANAGER, ROLE_PRINTER
from services.pricing.speed_config import (
    FASTER_TIER,
    FASTEST_TIER,
    STANDARD_TIER,
    surcharge_percent_for_tier,
)
from services.pricing.speed_tiers import (
    apply_speed_selection,
    build_speed_options,
    buyer_speed_payload,
    select_speed_option,
    shop_tier_target_hours,
)
from shops.models import Shop
from shops.services import can_manage_shop, refresh_shop_pricing_ready

MANAGER_ROLES = {ROLE_MANAGER, ROLE_PRINTER}


def _decimal(value, *, field: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} must be a number.")
    if parsed < 0:
        raise ValueError(f"{field} cannot be negative.")
    return parsed


def _parse_start(value) -> datetime:
    if not value:
        return timezone.now()
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("start_at must be an ISO datetime.")
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _category_for(*, product_id, category: str) -> str:
    if category:
        return category.strip().lower()
    if product_id:
        product = Product.objects.select_related("category").filter(pk=product_id).first()
        if product is not None:
            slug = getattr(getattr(product, "category", None), "slug", "")
            return (slug or getattr(product, "slug", "") or "").lower()
    return ""


def _request_production_shop(quote_request: QuoteRequest) -> Shop | None:
    """The shop this request is priced for.

    A request assigned to a Print Manager has no shop of its own: the manager
    chooses one when preparing the quote, so the shop lives on the prepared
    Quote (and in the request snapshot) rather than on ``QuoteRequest.shop``.
    Reading only the request field made speed selection fail with "This request
    has no production shop yet." even though the manager had picked a shop.
    """
    if quote_request.shop_id:
        return quote_request.shop
    latest_quote = (
        quote_request.quotes.select_related("shop")
        .order_by("-created_at", "-id")
        .first()
    )
    if latest_quote is not None and latest_quote.shop_id:
        return latest_quote.shop
    snapshot = quote_request.request_snapshot or {}
    selected_ids = snapshot.get("selected_shop_ids") or []
    preview = snapshot.get("selected_shop_preview") or {}
    shop_id = selected_ids[0] if selected_ids else preview.get("id")
    if shop_id:
        return Shop.objects.filter(pk=shop_id).first()
    return None


def _manager_priced_speed_options(*, options, base, markup_pct, fee_waived):
    """Price every printer timeline with the manager's margin.

    Uses the exact same steps as PartnerQuoteSendToClientView: the base margin
    is rounded once, then the same ratio prices each tier through
    build_speed_offer_rows and the active fee policy. ``price`` stays the
    printer's cost for the tier and ``client_price`` is what the client pays.
    """
    markup_amount = (base * markup_pct / Decimal("100")).quantize(Decimal("0.01"))
    validate_partner_markup_amount(base_price=base, markup_amount=markup_amount)
    base_split = calculate_financial_split(
        production_cost=base,
        broker_client_price=base + markup_amount,
        fee_waived=fee_waived,
    )
    ratio = (base_split.gross_margin / base) if base > 0 else Decimal("0")
    rows = build_speed_offer_rows(
        options=options,
        gross_margin_type="percent",
        gross_margin_amount=Decimal("0"),
        markup_ratio=ratio,
        fee_waived=fee_waived,
        policy=base_split.policy,
    )
    priced = []
    for row in rows:
        tier = row.get("tier") or {}
        estimate = row.get("estimate") or {}
        priced.append(
            {
                "key": tier.get("key") or row.get("key"),
                "label": tier.get("label") or row.get("label"),
                "price": str(row.get("production_total") or ""),
                "client_price": str(row.get("price") or ""),
                "price_change_percent": float((Decimal(str(row.get("multiplier") or "1")) - 1) * 100),
                "surcharge_percent": float(row.get("surcharge_percent") or 0),
                "turnaround_hours": row.get("turnaround_hours"),
                "ready_by": row.get("ready_by"),
                "ready_label": row.get("ready_label"),
                "is_estimate": True,
                "estimate_source": estimate.get("source", "declared"),
                "surcharge_line": row.get("surcharge_line", ""),
                "markup_pct": str(markup_pct),
                "fee_waived": bool(fee_waived),
            }
        )
    return priced, base_split


def _speed_quote_request(request, raw_id):
    """The quote request named by the query, only when this user may see it."""
    user = getattr(request, "user", None)
    if not raw_id or user is None or not getattr(user, "is_authenticated", False):
        return None
    try:
        pk = int(str(raw_id))
    except (TypeError, ValueError):
        return None
    queryset = QuoteRequest.objects.filter(pk=pk)
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return queryset.first()
    return (
        queryset.filter(
            Q(assigned_manager=user)
            | Q(created_by=user)
            | Q(created_by_manager=user)
            | Q(managed_jobs__broker=user)
        )
        .distinct()
        .first()
    )


class SpeedOptionsView(APIView):
    """GET /api/pricing/speed-options/?shop=&product=&quantity=&base_production_cost="""

    permission_classes = [AllowAny]

    def get(self, request):
        shop_id = request.query_params.get("shop") or request.query_params.get("shop_id")
        if not shop_id:
            return Response({"detail": "shop is required."}, status=status.HTTP_400_BAD_REQUEST)
        shop = get_object_or_404(Shop, pk=shop_id)
        try:
            base = _decimal(
                request.query_params.get("base_production_cost"),
                field="base_production_cost",
            )
            start = _parse_start(request.query_params.get("start_at"))
        except ValueError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        category = _category_for(
            product_id=request.query_params.get("product"),
            category=request.query_params.get("product_category", ""),
        )
        options = build_speed_options(
            shop=shop,
            product_category=category,
            base_production_cost=base,
            start_at=start,
        )
        buyer = buyer_speed_payload(options=options)
        role = projection_role_for_request(request)
        if role not in MANAGER_ROLES:
            # The raw options carry internal pricing inputs. Managers and
            # printers may inspect them; buyers get only the public price/time
            # presentation, never the surcharge breakdown.
            for option in buyer.get("options") or []:
                option.pop("surcharge_percent", None)
                option.pop("surcharge_line", None)
        payload = {**buyer, "role": role}
        if role in MANAGER_ROLES:
            payload["options_detail"] = options
            payload["shop"] = {"id": shop.id, "name": shop.name}
        raw_markup = request.query_params.get("markup_pct")
        if role == ROLE_MANAGER and raw_markup not in (None, ""):
            try:
                markup_pct = _decimal(raw_markup, field="markup_pct")
                quote_request = _speed_quote_request(
                    request,
                    request.query_params.get("quote_request") or request.query_params.get("quote_request_id"),
                )
                fee_waived = bool(fee_waived_for_quote_request(quote_request)) if quote_request is not None else False
                priced_options, base_split = _manager_priced_speed_options(
                    options=options,
                    base=base,
                    markup_pct=markup_pct,
                    fee_waived=fee_waived,
                )
            except (ValueError, ValidationError) as error:
                messages = getattr(error, "messages", None)
                detail = messages[0] if messages else str(error)
                return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)


            payload["options"] = priced_options
            payload["markup_pct"] = str(markup_pct)
            payload["fee_waived"] = fee_waived
            payload["base_client_price"] = str(base_split.client_total)
        return Response(payload)


class QuoteSpeedSelectionView(APIView):
    """POST /api/pricing/quote-speed/ {quote_request, speed_tier}."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        quote_request_id = request.data.get("quote_request") or request.data.get("quote_request_id")
        tier_key = str(request.data.get("speed_tier") or "").strip().lower()
        if not quote_request_id or not tier_key:
            return Response(
                {"detail": "quote_request and speed_tier are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        quote_request = get_object_or_404(
            QuoteRequest.objects.select_related("shop"),
            pk=quote_request_id,
        )
        user = request.user
        if not (
            getattr(user, "is_staff", False)
            or quote_request.created_by_id == user.id
            or quote_request.assigned_manager_id == user.id
            or quote_request.created_by_manager_id == user.id
        ):
            return Response({"detail": "You cannot change this request."}, status=status.HTTP_403_FORBIDDEN)
        shop = _request_production_shop(quote_request)
        if shop is None:
            return Response(
                {"detail": "This request has no production shop yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        base_value = request.data.get("base_production_cost")
        if base_value in (None, ""):
            base_value = sum(
                (item.line_total or Decimal("0")) for item in quote_request.items.all()
            )
        try:
            base = _decimal(base_value, field="base_production_cost")
            start = _parse_start(request.data.get("start_at"))
        except ValueError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        category = _category_for(
            product_id=request.data.get("product"),
            category=str(request.data.get("product_category") or ""),
        )
        options = build_speed_options(
            shop=shop,
            product_category=category,
            base_production_cost=base,
            start_at=start,
        )
        option = select_speed_option(options=options, tier_key=tier_key)
        if option is None:
            return Response(
                {"detail": "That speed option is not available for this printer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        snapshot = apply_speed_selection(quote_request=quote_request, option=option)
        return Response({"quote_request": quote_request.id, "speed": snapshot})


class ClientResponseSpeedView(APIView):
    """POST /api/client/responses/<id>/speed/ {speed_tier}.

    The manager sends every timeline the printer can meet, each priced with the
    manager's margin. The buyer picks one before paying; this reprices the same
    offer and keeps the production/payout split in lockstep with the new total.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        tier_key = str(request.data.get("speed_tier") or "").strip().lower()
        if not tier_key:
            return Response(
                {"detail": "speed_tier is required."}, status=status.HTTP_400_BAD_REQUEST
            )
        with transaction.atomic():
            quote = get_object_or_404(
                Quote.objects.select_for_update()
                .select_related("quote_request", "shop")
                .filter(
                    Q(quote_request__created_by=request.user)
                    | Q(quote_request__on_behalf_of=request.user)
                ),
                pk=response_id,
            )
            if quote.client_quote_status == "superseded":
                return Response(
                    {
                        "detail": (
                            "This offer was replaced by a newer revision. Refresh and "
                            "review the latest offer."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if quote.is_expired:
                return Response(
                    {"detail": "This quote has expired."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if quote.status not in {
                QuoteOfferStatus.SENT,
                QuoteOfferStatus.REVISED,
                QuoteOfferStatus.MODIFIED,
            }:
                return Response(
                    {"detail": "Only sent or revised quotes can change speed."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            snapshot = dict(quote.response_snapshot or {})
            rows = snapshot.get("speed_options")
            option = next(
                (
                    row
                    for row in rows or []
                    if isinstance(row, dict)
                    and str(
                        row.get("key")
                        or (row.get("tier") or {}).get("key")
                        or ""
                    ).strip().lower() == tier_key
                ),
                None,
            )
            if option is None:
                return Response(
                    {"detail": "That speed option is not part of this quote."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                production = Decimal(str(option.get("production_total") or ""))
                price = Decimal(str(option.get("price") or ""))
            except (InvalidOperation, TypeError, ValueError):
                return Response(
                    {"detail": "This speed option has no usable price."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if production <= 0 or price <= 0:
                return Response(
                    {"detail": "This speed option has no usable price."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            existing_split = QuoteFinancialSplit.objects.select_for_update().filter(quote=quote).first()
            if existing_split is not None and existing_split.locked:
                return Response(
                    {"detail": "This quote is already locked and cannot change speed."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                split = create_quote_financial_split(
                    quote=quote,
                    production_cost=production,
                    broker_client_price=price,
                    production_option=(
                        existing_split.production_option
                        if existing_split is not None
                        else quote.production_option
                    ),
                    policy=existing_split.policy_used if existing_split is not None else None,
                    fee_waived=(
                        existing_split.fee_waived if existing_split is not None else None
                    ),
                )
            except ValidationError as exc:
                return Response(
                    {"detail": exc.messages[0] if exc.messages else str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            apply_speed_selection(quote_request=quote.quote_request, option=option)
            customer_pricing = dict(snapshot.get("customer_pricing") or {})
            customer_pricing.update(
                {
                    "final_client_price": str(split.client_total),
                    "estimated_total": str(split.client_total),
                    "speed_tier": (option.get("tier") or {}).get("key") or option.get("key"),
                    "speed_label": (option.get("tier") or {}).get("label") or option.get("label"),
                    "ready_by": option.get("ready_by"),
                    "ready_label": option.get("ready_label"),
                    "is_estimate": True,
                }
            )
            snapshot["speed"] = option
            snapshot["customer_pricing"] = customer_pricing
            pricing = dict(snapshot.get("pricing") or {})
            pricing["grand_total"] = str(split.client_total)
            snapshot["pricing"] = pricing
            totals = dict(snapshot.get("totals") or {})
            totals["grand_total"] = str(split.client_total)
            snapshot["totals"] = totals
            internal = dict(snapshot.get("internal_pricing_snapshot") or {})
            internal.update(
                {
                    "production_cost": str(split.production_cost),
                    "gross_margin": str(split.gross_margin),
                    "broker_margin_amount": str(split.gross_margin),
                    "printer_side_fee": str(split.printer_side_fee),
                    "broker_margin_fee": str(split.broker_margin_fee),
                    "printy_fee": str(split.printy_fee),
                    "shop_payout": str(split.shop_payout),
                    "broker_payout": str(split.broker_payout),
                    "final_client_price": str(split.client_total),
                    "speed_tier": (option.get("tier") or {}).get("key") or option.get("key"),
                    "speed_multiplier": option.get("multiplier"),
                    "production_uplift": option.get("uplift"),
                }
            )
            snapshot["internal_pricing_snapshot"] = internal

            ready_at = None
            if option.get("ready_by"):
                try:
                    ready_at = datetime.fromisoformat(str(option["ready_by"]))
                except ValueError:
                    ready_at = None
            quote.total = split.client_total
            quote.response_snapshot = snapshot
            quote.turnaround_hours = option.get("turnaround_hours") or quote.turnaround_hours
            quote.estimated_ready_at = ready_at or quote.estimated_ready_at
            quote.human_ready_text = str(option.get("ready_label") or quote.human_ready_text or "")
            quote.save(
                update_fields=[
                    "total",
                    "response_snapshot",
                    "turnaround_hours",
                    "estimated_ready_at",
                    "human_ready_text",
                    "updated_at",
                ]
            )
        return Response(
            {
                "status": "selected",
                "quote_id": quote.id,
                "request_id": quote.quote_request_id,
                "price": str(quote.total),
                "speed": buyer_speed_from_snapshot(snapshot),
            }
        )


class ShopSpeedSettingsView(APIView):
    """GET/POST /api/pricing/shop-speed-settings/ — printer's own speed setup.

    LAW 17/19: the owner declares the shop's standard turnaround, may override
    either rush tier's hours, and may switch either tier off. Standard is always
    on. A switched-off tier is excluded from every speed option list.
    """

    permission_classes = [IsAuthenticated]

    def _shop_for(self, request, shop_id):
        if not shop_id:
            return None, Response({"detail": "shop is required."}, status=status.HTTP_400_BAD_REQUEST)
        shop = get_object_or_404(Shop, pk=shop_id)
        if not can_manage_shop(shop, request.user):
            return None, Response(
                {"detail": "You cannot change this shop's speed settings."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return shop, None

    def _payload(self, shop) -> dict:
        tiers = []
        for tier in SpeedTier.objects.filter(key__in=[FASTER_TIER, FASTEST_TIER]).order_by("sort_order", "id"):
            optin = ShopSpeedTierOptIn.objects.filter(shop=shop, tier=tier).first()
            tiers.append(
                {
                    "key": tier.key,
                    "label": tier.label,
                    "enabled": bool(optin.is_active) if optin else False,
                    "hours": shop_tier_target_hours(shop=shop, tier=tier),
                    "hours_overridden": bool(optin and optin.target_hours),
                    "surcharge_percent": surcharge_percent_for_tier(tier.key),
                }
            )
        return {
            "shop": shop.id,
            "standard_turnaround_hours": shop.standard_turnaround_hours,
            "tiers": tiers,
        }

    def get(self, request):
        shop, error = self._shop_for(request, request.query_params.get("shop"))
        if error:
            return error
        return Response(self._payload(shop))

    @staticmethod
    def _speed_fingerprint(payload):
        return (
            payload.get("standard_turnaround_hours"),
            tuple((t.get("key"), t.get("enabled"), t.get("hours")) for t in payload.get("tiers") or []),
        )

    def _notify_buyers_speed_changed(self, shop, *, actor):
        """Tell buyers with open requests at this shop that speeds changed.

        The speed a buyer picked (or was quoted) is priced from these tiers
        at quote time; quietly disabling a tier would strand their choice.
        The notification is rendered per recipient-role: it carries the safe
        timeline values (label/hours) and never exposes the shop identity.
        """
        from notifications.models import Notification
        from notifications.services import notify_quote_event
        from quotes.choices import QuoteStatus
        from quotes.models import QuoteRequest

        payload = self._payload(shop)
        params = {
            "standard_turnaround_hours": payload.get("standard_turnaround_hours"),
            "tiers": [
                {
                    "key": tier.get("key"),
                    "label": tier.get("label"),
                    "enabled": bool(tier.get("enabled")),
                    "hours": tier.get("hours"),
                }
                for tier in payload.get("tiers") or []
            ],
        }
        open_statuses = [
            QuoteStatus.SUBMITTED,
            QuoteStatus.AWAITING_SHOP_ACTION,
            QuoteStatus.AWAITING_CLIENT_REPLY,
            QuoteStatus.VIEWED,
            QuoteStatus.QUOTED,
        ]
        requests = (
            QuoteRequest.objects.filter(
                Q(shop=shop) | Q(quotes__shop=shop),
                status__in=open_statuses,
            )
            .distinct()
            .select_related("created_by", "on_behalf_of")
        )
        for quote_request in requests:
            recipient = quote_request.created_by or quote_request.on_behalf_of
            if recipient is None:
                continue
            notify_quote_event(
                recipient=recipient,
                notification_type=Notification.QUOTE_SPEED_CHANGED,
                message=(
                    "Speed options changed for your quote. "
                    "Review the updated turnaround options before you pay."
                ),
                object_type="quote_request",
                object_id=quote_request.id,
                actor=actor,
                template_key=Notification.QUOTE_SPEED_CHANGED,
                params={
                    **params,
                    "reference": getattr(quote_request, "request_reference", "") or "",
                },
                dedupe=False,
            )

    def post(self, request):
        shop, error = self._shop_for(request, request.data.get("shop"))
        if error:
            return error
        before = self._speed_fingerprint(self._payload(shop))
        standard = request.data.get("standard_turnaround_hours")
        if standard not in (None, ""):
            try:
                hours = int(standard)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "standard_turnaround_hours must be a whole number of hours."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if hours < 1:
                return Response(
                    {"detail": "standard_turnaround_hours must be at least 1 hour."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            shop.standard_turnaround_hours = hours
            shop.save(update_fields=["standard_turnaround_hours", "updated_at"])
            refresh_shop_pricing_ready(shop)
        tiers = request.data.get("tiers") or []
        if not isinstance(tiers, list):
            return Response({"detail": "tiers must be a list."}, status=status.HTTP_400_BAD_REQUEST)
        for entry in tiers:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key") or "").strip().lower()
            if key == STANDARD_TIER:
                return Response(
                    {"detail": "The standard speed can never be switched off."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            tier = SpeedTier.objects.filter(key=key).first()
            if tier is None:
                return Response(
                    {"detail": f"Unknown speed tier: {key}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            raw_hours = entry.get("hours")
            if raw_hours in (None, ""):
                override = None
            else:
                try:
                    override = int(raw_hours)
                except (TypeError, ValueError):
                    return Response(
                        {"detail": f"{key} hours must be a whole number."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if override < 1:
                    return Response(
                        {"detail": f"{key} hours must be at least 1 hour."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            ShopSpeedTierOptIn.objects.update_or_create(
                shop=shop,
                tier=tier,
                defaults={"is_active": bool(entry.get("enabled", True)), "target_hours": override},
            )
        after_payload = self._payload(shop)
        if self._speed_fingerprint(after_payload) != before:
            self._notify_buyers_speed_changed(shop, actor=request.user)
        return Response(after_payload)
