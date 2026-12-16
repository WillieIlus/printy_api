"""Manager calculator quotes API (law 45-48): create/send/revise + public accept.

Manager endpoints are owner-only (another manager gets a 404, never a leak).
The public token view lives in api/views.py (PublicQuoteTokenView); this
module owns the authenticated manager surface and the calculator-token
acceptance endpoint.
"""
from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import AnonRateThrottle

from accounts.services.roles import CANONICAL_PARTNER_ROLE, resolve_user_roles
from api.permissions import manager_verification_block
from common.throttling import TrustedIdentMixin
from quotes.manager_calculator_quotes import (
    DailySendLimitExceeded,
    SpeedPriceChanged,
    accept_manager_calculator_quote,
    build_share_message,
    create_manager_calculator_quote,
    mark_viewed,
    public_payload,
    resend_manager_calculator_quote,
    resolve_public_token,
    resolve_speed_terms,
    revise_manager_calculator_quote,
    send_manager_calculator_quote,
    share_link_for,
    sync_manager_calculator_quote_status,
)
from quotes.models import ManagerCalculatorQuote
from jobs.attention import build_attention
from jobs.quote_next_step import resolve_quote_next_step
from shops.models import Shop


from django.conf import settings as _dj_settings


class _PublicQuoteThrottle(TrustedIdentMixin, AnonRateThrottle):
    rate = str(getattr(_dj_settings, "PUBLIC_QUOTE_RATE", "120/min") or "120/min")


def _is_manager_user(user) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False):
        return True
    return CANONICAL_PARTNER_ROLE in set(resolve_user_roles(user))


def _record_payload(record, *, plain_token: str = "") -> dict:
    step = resolve_quote_next_step(
        calculator_quote=record, viewer_role="manager"
    )
    payload = {
        "id": record.id,
        "quote_id": record.quote_id,
        "quote_request_id": record.quote_request_id,
        "status": record.status,
        "version": record.version,
        "client_name": record.client_name,
        "client_phone": record.client_phone_normalized,
        "client_email": record.client_email,
        "note": record.note,
        "ready_by": record.ready_by.isoformat() if record.ready_by else None,
        "printer_price": str(record.printer_price),
        "markup_kind": record.markup_kind,
        "markup_value": str(record.markup_value),
        "markup_amount": str(record.markup_amount),
        "printy_fee": str(record.printy_fee),
        "client_price": str(record.client_price),
        "fee_waived": bool(record.fee_waived),
        "expires_at": record.expires_at.isoformat() if record.expires_at else None,
        "sent_at": record.sent_at.isoformat() if record.sent_at else None,
        "viewed_at": record.viewed_at.isoformat() if record.viewed_at else None,
        "accepted_at": record.accepted_at.isoformat() if record.accepted_at else None,
        "paid_at": record.paid_at.isoformat() if record.paid_at else None,
        "expired_at": record.expired_at.isoformat() if record.expired_at else None,
        "superseded_at": record.superseded_at.isoformat() if record.superseded_at else None,
        "has_token": bool(record.token_hash),
        "spec_snapshot": record.spec_snapshot or {},
        "next_step": step,
        "attention": build_attention(record, "manager", step),
    }
    if plain_token:
        payload["token"] = plain_token
        payload["link"] = share_link_for(record, plain_token)
        payload["share_message"] = build_share_message(record, plain_token)
    return payload


class ManagerCalculatorQuoteCreateSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(
        queryset=Shop.objects.all(), required=False, allow_null=True
    )
    pricing_snapshot = serializers.JSONField(required=False)
    calculator_inputs_snapshot = serializers.JSONField(required=False)
    markup_pct = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    markup_amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True
    )
    client_name = serializers.CharField(max_length=255)
    client_phone = serializers.CharField(required=False, allow_blank=True, default="")
    client_email = serializers.EmailField(required=False, allow_blank=True, default="")
    note = serializers.CharField(required=False, allow_blank=True, default="")
    ready_by = serializers.DateTimeField(required=False, allow_null=True)
    send_now = serializers.BooleanField(required=False, default=True)
    speed_tier = serializers.CharField(required=False, allow_blank=True, default="", max_length=32)
    expected_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True
    )

    def validate(self, attrs):
        if (attrs.get("markup_pct") is None) == (attrs.get("markup_amount") is None):
            raise serializers.ValidationError(
                "Set a markup as a percentage (markup_pct) or a fixed amount (markup_amount)."
            )
        if not str(attrs.get("client_phone") or "").strip() and not str(attrs.get("client_email") or "").strip():
            raise serializers.ValidationError(
                "Enter the client's phone number or email address."
            )
        return attrs


class ManagerCalculatorQuoteCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return ManagerCalculatorQuoteListView().get(request)

    def post(self, request):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can create calculator quotes."}, status=status.HTTP_403_FORBIDDEN)
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        serializer = ManagerCalculatorQuoteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            record = create_manager_calculator_quote(
                manager=request.user,
                client_name=data["client_name"],
                client_phone=data.get("client_phone", ""),
                client_email=data.get("client_email", ""),
                note=data.get("note", ""),
                ready_by=data.get("ready_by"),
                spec_snapshot=data.get("calculator_inputs_snapshot") or {},
                shop=data.get("shop"),
                pricing_snapshot=data.get("pricing_snapshot"),
                markup_pct=data.get("markup_pct"),
                markup_amount=data.get("markup_amount"),
                send_now=data.get("send_now", True),
                speed_tier=data.get("speed_tier") or None,
                expected_price=data.get("expected_price"),
            )
        except SpeedPriceChanged as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except DailySendLimitExceeded as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except (ValidationError, ValueError) as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            _record_payload(record, plain_token=getattr(record, "_plain_token", "")),
            status=status.HTTP_201_CREATED,
        )


class ManagerCalculatorSpeedOptionSerializer(serializers.Serializer):
    calculator_inputs_snapshot = serializers.JSONField(required=False, default=dict)
    speed_tier = serializers.CharField(max_length=32)


class ManagerCalculatorSpeedOptionView(APIView):
    """POST /api/manager-quotes/speed-option/ — the terms for one speed.

    Manager-only: the speed card price (before markup), the printer's
    speed-adjusted cost and the printer's ready-by for that speed. The send
    sheet uses it to prefill the ready-by date and to show the price.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can price a speed."}, status=status.HTTP_403_FORBIDDEN)
        serializer = ManagerCalculatorSpeedOptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            terms = resolve_speed_terms(
                spec=dict(data.get("calculator_inputs_snapshot") or {}),
                speed_tier=data["speed_tier"],
            )
        except (ValidationError, ValueError) as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        option = terms["option"]
        return Response(
            {
                "speed_tier": terms["speed_tier"],
                "label": option["tier"]["label"],
                "speed_card_price": str(terms["base"]),
                "printer_price": str(terms["printer_price"]),
                "production_total": str(terms["production"]),
                "ready_by": option["ready_by"],
                "ready_label": option.get("ready_label") or "",
            }
        )


def _own_record(request, pk):
    return get_object_or_404(
        ManagerCalculatorQuote.objects.select_related("quote_request", "quote").filter(
            manager=request.user
        ),
        pk=pk,
    )


class ManagerCalculatorQuoteListView(APIView):
    """GET /api/manager-quotes/ — the signed-in manager's own calculator quotes."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can list calculator quotes."}, status=status.HTTP_403_FORBIDDEN)
        records = (
            ManagerCalculatorQuote.objects.filter(manager=request.user)
            .select_related("quote_request", "quote")
            .prefetch_related(
                "quote_request__managed_jobs",
                "quote_request__quotes",
                "quote_request__attachments",
            )
            .order_by("-created_at", "-id")[:50]
        )
        results = []
        for record in records:
            sync_manager_calculator_quote_status(record)
            results.append(_record_payload(record))
        return Response({"results": results})


class ManagerCalculatorQuoteDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can view calculator quotes."}, status=status.HTTP_403_FORBIDDEN)
        record = _own_record(request, pk)
        sync_manager_calculator_quote_status(record)
        return Response(_record_payload(record))


class ManagerCalculatorQuoteSendView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can send calculator quotes."}, status=status.HTTP_403_FORBIDDEN)
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        record = _own_record(request, pk)
        try:
            record = send_manager_calculator_quote(record, actor=request.user)
        except DailySendLimitExceeded as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except (ValidationError, ValueError) as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_record_payload(record, plain_token=getattr(record, "_plain_token", "")))


class ManagerCalculatorQuoteResendView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can resend calculator quotes."}, status=status.HTTP_403_FORBIDDEN)
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        record = _own_record(request, pk)
        try:
            record = resend_manager_calculator_quote(record, actor=request.user)
        except DailySendLimitExceeded as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except (ValidationError, ValueError) as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_record_payload(record))


class ManagerCalculatorQuoteReviseSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(
        queryset=Shop.objects.all(), required=False, allow_null=True
    )
    pricing_snapshot = serializers.JSONField(required=False)
    calculator_inputs_snapshot = serializers.JSONField(required=False)
    markup_pct = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    markup_amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True
    )
    client_name = serializers.CharField(required=False, allow_blank=True)
    client_phone = serializers.CharField(required=False, allow_blank=True)
    client_email = serializers.EmailField(required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)
    ready_by = serializers.DateTimeField(required=False, allow_null=True)


class ManagerCalculatorQuoteReviseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if not _is_manager_user(request.user):
            return Response({"detail": "Only managers can revise calculator quotes."}, status=status.HTTP_403_FORBIDDEN)
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        record = _own_record(request, pk)
        serializer = ManagerCalculatorQuoteReviseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        overrides = {k: v for k, v in data.items() if v not in (None, "")}
        if "ready_by" in data and data.get("ready_by") is not None:
            overrides["ready_by"] = data["ready_by"]
        if "calculator_inputs_snapshot" in data:
            overrides["spec_snapshot"] = data["calculator_inputs_snapshot"]
        if "markup_pct" in data and data.get("markup_pct") is not None:
            overrides["markup_amount"] = None
        try:
            new_record = revise_manager_calculator_quote(
                record, actor=request.user, **overrides
            )
        except DailySendLimitExceeded as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except (ValidationError, ValueError) as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            _record_payload(new_record, plain_token=getattr(new_record, "_plain_token", "")),
            status=status.HTTP_201_CREATED,
        )


class PublicCalculatorQuoteAcceptView(APIView):
    """POST /api/q/<calculator-token>/accept/ — authenticated client acceptance.

    Idempotent (law 48): repeating returns the same payment. Unknown or
    draft tokens get the same generic 404 as the public view.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [_PublicQuoteThrottle]

    def post(self, request, token):
        record = resolve_public_token(token)
        if record is None or record.status == ManagerCalculatorQuote.Status.DRAFT:
            response = Response(
                {"state": "invalid", "detail": "This link is not valid."},
                status=status.HTTP_404_NOT_FOUND,
            )
            response["Cache-Control"] = "private, no-store"
            return response
        try:
            result = accept_manager_calculator_quote(record, user=request.user)
        except PermissionDenied as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except ValidationError as exc:
            detail = exc.messages if hasattr(exc, "messages") else str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        response = Response(result)
        response["Cache-Control"] = "private, no-store"
        return response


__all__ = [
    "ManagerCalculatorQuoteCreateView",
    "ManagerCalculatorSpeedOptionView",
    "ManagerCalculatorQuoteDetailView",
    "ManagerCalculatorQuoteResendView",
    "ManagerCalculatorQuoteReviseView",
    "ManagerCalculatorQuoteSendView",
    "PublicCalculatorQuoteAcceptView",
    "_PublicQuoteThrottle",
]
