"""Manager money endpoints (law 49-51): own numbers only, never leaks.

Every endpoint requires an authenticated partner-role manager and scopes
by that manager - other managers/clients/printers get 404/403 with no
money fields. Amounts serialize as decimal strings from the stored split.
"""
from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.services.client_invites import find_account_by_phone
from accounts.services.phone import normalize_phone
from accounts.services.roles import CANONICAL_PARTNER_ROLE, resolve_user_roles
from jobs.models import ManagedJob
from pricing.services.platform_fee_policy import calculate_financial_split
from pricing.services.manager_money import (
    manager_money_for_job,
    manager_money_for_quote,
    manager_money_summary,
)
from quotes.models import Quote


def _is_manager_user(user) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False):
        return True
    return CANONICAL_PARTNER_ROLE in set(resolve_user_roles(user))


def _serialize_money(payload: dict) -> dict:
    serialized = {}
    for key, value in payload.items():
        serialized[key] = str(value) if hasattr(value, "quantize") else value
    return serialized


class ManagerMoneySummaryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not _is_manager_user(request.user):
            return Response(
                {"detail": "Only managers can view earnings summaries."},
                status=status.HTTP_403_FORBIDDEN,
            )
        range_key = str(request.query_params.get("range") or "30d").strip().lower()
        include_test = str(request.query_params.get("include_test") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            summary = manager_money_summary(
                request.user, range_key=range_key, include_test=include_test
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        def finalize(bucket):
            return {
                "job_count": bucket["job_count"],
                "earnings_released": str(bucket["earnings_released"]),
                "earnings_held_in_escrow": str(bucket["earnings_held_in_escrow"]),
                "fees_paid": str(bucket["fees_paid"]),
            }

        return Response(
            {
                "range": summary["range"],
                "include_test": summary["include_test"],
                "currency": summary["currency"],
                "totals": finalize(summary["totals"]),
                "by_source": {
                    kind: finalize(bucket)
                    for kind, bucket in summary["by_source"].items()
                },
            }
        )


class ManagerJobMoneyView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        if not _is_manager_user(request.user):
            return Response(
                {"detail": "Only managers can view job money."},
                status=status.HTTP_403_FORBIDDEN,
            )
        job = get_object_or_404(
            ManagedJob.objects.filter(broker=request.user).select_related(
                "source_quote", "source_quote__financial_split"
            ),
            pk=pk,
        )
        try:
            payload = manager_money_for_job(job, manager=request.user)
        except PermissionDenied:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_money(payload))


class ManagerQuoteMoneyView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        if not _is_manager_user(request.user):
            return Response(
                {"detail": "Only managers can view quote money."},
                status=status.HTTP_403_FORBIDDEN,
            )
        quote = get_object_or_404(
            Quote.objects.select_related(
                "quote_request", "quote_request__assigned_manager", "quote_request__created_by_manager"
            ),
            pk=pk,
        )
        try:
            payload = manager_money_for_quote(quote, manager=request.user)
        except PermissionDenied:
            # Another manager's quote must look exactly like a missing one.
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_money(payload))


class ManagerMoneyPreviewView(APIView):
    """POST /api/manager-money/preview/ — live calculator money preview.

    Manager-only. Prices the spec (production matching) or an explicit
    shop/pricing snapshot, applies the entered markup through the single
    fee function, and returns printer price, markup, Printy fee, client
    price and earnings. The fee decision uses find-only client lookup:
    an unknown contact is a manager-created client (waived, law 46),
    an existing account decides by its frozen origin.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _is_manager_user(request.user):
            return Response(
                {"detail": "Only managers can preview calculator money."},
                status=status.HTTP_403_FORBIDDEN,
            )
        from decimal import Decimal

        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework import serializers as drf_serializers

        from quotes.guardrails import validate_partner_markup_amount
        from quotes.manager_calculator_quotes import (
            _extract_printer_price,
            _fee_decision,
            _resolve_shop_and_pricing,
        )
        from shops.models import Shop as ShopModel

        class PreviewSerializer(drf_serializers.Serializer):
            calculator_inputs_snapshot = drf_serializers.JSONField(required=False)
            shop = drf_serializers.PrimaryKeyRelatedField(
                queryset=ShopModel.objects.all(), required=False, allow_null=True
            )
            pricing_snapshot = drf_serializers.JSONField(required=False)
            markup_pct = drf_serializers.DecimalField(
                max_digits=8, decimal_places=2, required=False, allow_null=True
            )
            markup_amount = drf_serializers.DecimalField(
                max_digits=12, decimal_places=2, required=False, allow_null=True
            )
            client_phone = drf_serializers.CharField(required=False, allow_blank=True, default="")
            client_email = drf_serializers.EmailField(required=False, allow_blank=True, default="")

        serializer = PreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if (data.get("markup_pct") is None) == (data.get("markup_amount") is None):
            return Response(
                {"detail": "Set a markup as a percentage or a fixed amount."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            shop, pricing_snapshot = _resolve_shop_and_pricing(
                shop=data.get("shop"),
                pricing_snapshot=data.get("pricing_snapshot"),
                spec_snapshot=data.get("calculator_inputs_snapshot") or {},
            )
            printer_price = _extract_printer_price(
                pricing_snapshot=pricing_snapshot, shop=shop
            )
            if data.get("markup_pct") is not None:
                markup_amount = (printer_price * Decimal(data["markup_pct"]) / Decimal("100")).quantize(Decimal("0.01"))
            else:
                markup_amount = Decimal(data["markup_amount"]).quantize(Decimal("0.01"))
            validate_partner_markup_amount(base_price=printer_price, markup_amount=markup_amount)

            client_user = None
            phone_raw = str(data.get("client_phone") or "").strip()
            if phone_raw:
                try:
                    normalized = normalize_phone(phone_raw)
                except Exception:
                    normalized = ""
                if normalized:
                    found = find_account_by_phone(normalized)
                    if found is not None and getattr(found, "role", "") == User.Role.CLIENT:
                        client_user = found
            if client_user is None and str(data.get("client_email") or "").strip():
                client_user = User.objects.filter(
                    email__iexact=str(data["client_email"]).strip(), role=User.Role.CLIENT
                ).first()
            fee_waived = _fee_decision(manager=request.user, client_user=client_user)
            result = calculate_financial_split(
                production_cost=printer_price,
                manager_markup=markup_amount,
                fee_waived=fee_waived,
            )
        except (DjangoValidationError, ValueError) as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)

        cost_lines = []
        for entry in (pricing_snapshot or {}).get("selected_shops") or []:
            if isinstance(entry, dict) and entry.get("id") == shop.id:
                cost_lines = entry.get("cost_lines") or []
                break
        def _fmt(value):
            return str(Decimal(str(value)).quantize(Decimal("0.01")))

        return Response(
            {
                "printer_price": _fmt(result.production_cost),
                "markup": _fmt(result.manager_markup),
                "client_price": _fmt(result.client_total),
                "printy_fee": _fmt(result.printy_fee),
                "manager_earnings": _fmt(result.client_total - result.production_cost - result.printy_fee),
                "manager_payout": _fmt(result.manager_payout),
                "fee_waived": bool(result.fee_waived),
                "source_kind": "own_client" if result.fee_waived else "printy_sourced",
                "currency": result.currency,
                "cost_lines": cost_lines,
                "shop_name": shop.name,
            }
        )


__all__ = [
    "ManagerJobMoneyView",
    "ManagerMoneyPreviewView",
    "ManagerMoneySummaryView",
    "ManagerQuoteMoneyView",
]
