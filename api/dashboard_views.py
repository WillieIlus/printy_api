from __future__ import annotations

import hashlib
import json
import secrets
import re
from decimal import ROUND_HALF_UP, Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import Q, Prefetch
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.services.roles import (
    CANONICAL_CLIENT_ROLE,
    CANONICAL_PARTNER_ROLE,
    CANONICAL_PRODUCTION_ROLE,
    CANONICAL_SUPER_ADMIN_ROLE,
    is_super_admin,
    resolve_user_roles,
)
from accounts.services.capabilities import has_capability
from accounts.services.client_visibility import (
    client_first_name,
    client_user_for_quote_request,
    first_name_from_text,
    is_paid_job,
    manager_can_see_client_identity,
)
from accounts.models import UserProfile
from api.permissions import manager_verification_block
from api.services.admin_dashboard import build_admin_dashboard_payload
from api.visibility import project_shop_identity, projection_role_for_request, scrub_response_for_role
from jobs.choices import JobAssignmentStatus, ManagedJobAssignmentStatus, ManagedJobPaymentStatus, ManagedJobStatus
from jobs.artwork_confirmation import get_artwork_confirmation_payload
from jobs.artwork_workflow import artwork_payment_block_reason, get_artwork_workflow_payload
from jobs.buyer_tracking import build_tracked_job, buyer_tracked_jobs, tracked_jobs_queryset
from jobs.models import JobAssignment, ManagedJob
from jobs.visibility import partner_managed_job_filter
from inventory.models import Paper
from notifications.models import Notification
from notifications.services import notify_quote_event
from jobs.file_services import managed_job_artwork_state, notify_missing_artwork
from pricing.models import FinishingRate, PrintingRate
from pricing.services.fee_waiver import fee_waived_for_quote_request
from pricing.services.manager_money import is_test_job
from pricing.services.platform_fee_policy import calculate_financial_split, create_quote_financial_split
from pricing.services.production_cost_calculator import calculate_client_price_with_waste_setup_and_quantity_tier
from jobs.settlement_compat import get_financial_split_for_job
from payments.models import Payment
from payments.services import create_payment_for_quote, initiate_stk_push, normalize_mpesa_phone
from quotes.choices import QuoteStatus
from quotes.guardrails import calculate_quote_expiry, validate_partner_markup_amount
from quotes.models import QuoteRequest, Quote
from quotes.status_normalization import normalize_quote_response_status, quote_response_status_label
from quotes.partner_services import apply_revised_quantity, respond_to_assigned_quote_request
from quotes.speed_offer import build_speed_offer_rows, buyer_speed_options_from_snapshot
from services.pricing.speed_tiers import (
    apply_speed_selection,
    build_speed_options,
    select_speed_option,
)
from quotes.services_workflow import update_quote_response
from services.production_matching import (
    build_partner_production_matches,
    confirmed_printer_shop_queryset,
)
from jobs.timing import stage_timeline, timing_fields
from jobs.job_codes import job_code, job_from_quote_ref, job_tracking_url, tracking_url
from jobs.listing import job_flags, order_jobs, order_quotes, quote_flags
from jobs.read_state import (
    JOB as READ_STATE_JOB,
    QUOTE_REQUEST as READ_STATE_QUOTE_REQUEST,
    mark_read,
    read_fields,
    read_map,
)
from services.pricing.role_projection import ROLE_MANAGER, project_canonical, projection_role_for_actor
from .canonical_jobs import build_job_projection, current_job_override_state, preview_job_override
from accounts.services.roles import get_request_active_role_raw, validate_active_role, ActiveRoleNotHeld
from jobs.action_resolver import resolve_next_step
from jobs.attention import build_attention
from jobs.quote_next_step import resolve_quote_next_step
from jobs.workflow_projection import build_workflow
from services.pricing.breakdown_projection import production_breakdown_from_preview
from services.pricing.finishing_normalization import is_empty_finishing, normalize_finishing_slug
from services.pricing.spec_normalization import normalize_color_mode, normalize_print_sides
from services.pricing.partner_market_rates import build_partner_market_rate_payload
from shops.models import Shop
from .workflow_serializers import (
    ClientQuoteRequestDetailSerializer,
    PartnerAssignedRequestShopOptionsSerializer,
    PartnerQuoteAttachClientSerializer,
    PartnerProductionMatchResponseSerializer,
    PartnerAssignedQuoteCreateSerializer,
    QuoteRequestReadSerializer,
    QuoteResponseReadSerializer,
)


# Buyer-facing wording for production stages. The buyer's contract is with
# their Printy manager, never with the production shop, so any "printer"
# ownership is presented as the manager handling the job.
_BUYER_NEXT_ACTION = {
    "print the job": "Your manager is running production",
    "approve the quality check": "Your manager is checking the finished work",
    "deliver or hand off the job": "Your manager is arranging delivery",
}


class PartnerClientCreateSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    phone = serializers.CharField(required=False, allow_blank=True, max_length=50)
    email = serializers.EmailField(required=False, allow_blank=True)
    company = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, attrs):
        if not attrs.get("email") and not attrs.get("phone") and not attrs.get("name"):
            raise serializers.ValidationError("Email, phone, or name is required.")
        if not attrs.get("email") and not attrs.get("phone"):
            raise serializers.ValidationError("Email or phone is required to create a partner client.")
        return attrs


class OfflineQuoteClaimSerializer(serializers.Serializer):
    claim_token = serializers.CharField(max_length=128)


def _new_offline_claim_token() -> str:
    return secrets.token_urlsafe(24)


def _pending_client_invite_token(request_snapshot: dict | None) -> str | None:
    """Token for the phone-first account setup link.

    The offline-claim token belongs to an already signed-in account claiming a
    request. A phone-only client first has to create the account, and the
    ``/app/client-invite`` page claims a ``ClientInvite`` token, so the send
    response has to expose that token separately instead of handing the wrong
    token to the setup page.
    """
    pending_client = (request_snapshot or {}).get("pending_client")
    if not isinstance(pending_client, dict):
        return None
    token = str(pending_client.get("claim_token") or "").strip()
    return token or None


def _pending_client_has_offline_contact(pending_client: dict[str, object], quote_request: QuoteRequest) -> bool:
    return bool(
        str(pending_client.get("phone") or quote_request.customer_phone or "").strip()
        or str(pending_client.get("email") or quote_request.customer_email or "").strip()
        or str(pending_client.get("name") or quote_request.customer_name or "").strip()
    )


def _partner_client_payload(
    *,
    client_user=None,
    name: str = "",
    phone: str = "",
    email: str = "",
    company: str = "",
    is_new: bool = False,
    is_offline: bool = False,
    status: str = "",
    invite=None,
    visible=None,
) -> dict[str, object]:
    display_name = name or getattr(client_user, "name", "") or getattr(client_user, "email", "") or phone or "Client"
    client_email = email or getattr(client_user, "email", "") or ""
    client_phone = phone or getattr(client_user, "username", "") or ""
    if not client_phone and client_user is not None:
        profile = getattr(client_user, "profile", None)
        client_phone = getattr(profile, "phone", "") or ""
    # LAW 37-41: visible=False is the manager list/detail projection - first
    # name only, contact blank. visible=None keeps the legacy full payload
    # for internal resolution and manager-supplied create responses.
    if visible is False:
        display_name = client_first_name(name, client_user, display_name)
        client_email = ""
        client_phone = ""
    payload = {
        "id": getattr(client_user, "id", None),
        "client_id": getattr(client_user, "id", None),
        "name": display_name,
        "phone": client_phone,
        "email": client_email,
        "company": company,
        "is_new": is_new,
        "is_offline": is_offline,
    }
    if status:
        payload["status"] = status
    if invite is not None:
        from accounts.services.client_invites import build_invite_claim_url

        payload["invite_id"] = invite.id
        payload["claim_token"] = invite.token
        payload["claim_url"] = build_invite_claim_url(invite)
        payload["expires_at"] = invite.expires_at.isoformat() if invite.expires_at else None
    return payload

def _project_resolved_client_payload(payload, *, manager, supplied_name="", supplied_email="", supplied_phone=""):
    """LAW 37-41 projection for a resolved-client response payload.

    Values the manager supplied on this very request stay as supplied (they
    typed them); stored values for an existing account surface only when
    entitled (escrow/origin, law 38-39), otherwise first name / blank.
    """
    result = dict(payload)
    client_id = result.get("client_id") or result.get("id")
    resolved_user = None
    if client_id:
        resolved_user = get_user_model().objects.filter(id=client_id).first()
    # A brand-new invite/offline payload has no stored account behind it: the
    # manager captured these contacts directly (law 39).
    manager_added = resolved_user is None
    visible = manager_added or manager_can_see_client_identity(manager, client_user=resolved_user)
    if not str(supplied_name or "").strip() and not visible:
        result["name"] = first_name_from_text(result.get("name"))
    if not str(supplied_email or "").strip() and not visible:
        result["email"] = ""
    if not str(supplied_phone or "").strip() and not visible:
        result["phone"] = ""
    return result


def _normalize_phone(value: str) -> str:
    """One shared Kenyan normalizer for every dashboard/client row."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from accounts.services.phone import normalize_phone

        return normalize_phone(raw)
    except Exception:
        return raw


def _fallback_partner_client_email(*, partner_id: int, phone: str) -> str:
    digits = "".join(character for character in phone if character.isdigit()) or f"partner{partner_id}"
    return f"partner-client-{partner_id}-{digits}@printy.local"


def _dashboard_int(value):
    try:
        if value in (None, ""):
            return None
        return int(Decimal(str(value)))
    except Exception:
        return None


def _dashboard_size(payload: dict[str, object]) -> dict[str, int | None]:
    width = _dashboard_int(payload.get("width_mm"))
    height = _dashboard_int(payload.get("height_mm"))
    if width and height:
        return {"width_mm": width, "height_mm": height}
    match = re.search(r"(\d+(?:\.\d+)?)\s*[xXx]\s*(\d+(?:\.\d+)?)", str(payload.get("finished_size") or payload.get("size") or ""))
    if match:
        return {"width_mm": _dashboard_int(match.group(1)), "height_mm": _dashboard_int(match.group(2))}
    return {"width_mm": None, "height_mm": None}


def _dashboard_sides(value) -> str:
    raw = str(value or "").strip().lower()
    return "double" if raw in {"duplex", "double", "both", "two_sided", "two-sided"} else "single"


def _dashboard_color_mode(value) -> str:
    raw = str(value or "").strip().lower()
    return "black_only" if raw in {"black", "black_only", "mono", "monochrome", "bw"} else "full_color"


def _manager_job_client_name(job, manager) -> str:
    """Client name for a manager: full only once paid into escrow / origin."""
    client = getattr(job, "client", None)
    if manager_can_see_client_identity(manager, client_user=client, job=job):
        return getattr(client, "name", "") or getattr(client, "email", "") or "Client"
    request = getattr(job, "source_quote_request", None)
    return client_first_name(
        client,
        getattr(request, "customer_name", "") if request is not None else "",
    )


def _manager_quote_client_name(quote_request, manager) -> str:
    """Client name for a manager on a quote: full only once paid / origin."""
    if manager_can_see_client_identity(
        manager,
        client_user=client_user_for_quote_request(quote_request),
        quote_request=quote_request,
    ):
        return quote_request.customer_name or "Client"
    return first_name_from_text(quote_request.customer_name)


def _quote_request_reference(quote_request: QuoteRequest | None) -> str:
    if quote_request is None:
        return ""
    return getattr(quote_request, "ticket_reference", "") or quote_request.request_reference or f"JT-{quote_request.id}"


def _quote_reference(quote: Quote | None) -> str:
    if quote is None:
        return ""
    return quote.quote_reference or f"Q-{quote.id}"


def _assignment_reference(assignment: JobAssignment | None) -> str:
    if assignment is None:
        return ""
    return f"PA-{assignment.id:04d}"


def _partner_client_username(*, phone: str, email: str, partner_id: int) -> str:
    return phone or email or f"partner-client-{partner_id}"


def _resolve_or_create_partner_client(
    *,
    partner_user,
    client_user=None,
    client_name: str = "",
    client_email: str = "",
    client_phone: str = "",
    client_company: str = "",
):
    """Resolve a client for a manager, or create a phone-first invite.

    Resolution order: explicit client account, then email, then a verified
    phone. When nothing matches and a phone was captured, a single-use client
    invite is stored so the client can claim their own account. An account that
    already owns the phone is linked (clients) or refused (manager/printer) —
    an existing account is never duplicated, claimed or modified here.
    """
    from accounts.services.client_invites import create_client_invite

    User = get_user_model()
    name = str(client_name or "").strip()
    phone = str(client_phone or "").strip()
    email = str(client_email or "").strip().lower()
    company = str(client_company or "").strip()

    resolved_user = client_user
    if resolved_user is None and email:
        resolved_user = User.objects.filter(email__iexact=email).first()

    if resolved_user is not None:
        if getattr(resolved_user, "role", "") != User.Role.CLIENT:
            raise ValueError("Existing account cannot be linked as a partner client.")
        return _partner_client_payload(
            client_user=resolved_user,
            name=name,
            phone=phone,
            email=email,
            company=company,
            is_new=False,
            is_offline=False,
            status="linked",
        )

    if phone:
        invite, linked = create_client_invite(
            created_by=partner_user,
            name=name,
            phone=phone,
            email=email,
            company=company,
        )
        if linked is not None:
            return _partner_client_payload(
                client_user=linked,
                name=name,
                phone=phone,
                email=email,
                company=company,
                is_new=False,
                is_offline=False,
                status="linked",
            )
        return _partner_client_payload(
            client_user=None,
            name=name,
            phone=phone,
            email=email,
            company=company,
            is_new=True,
            is_offline=True,
            status="invite_pending",
            invite=invite,
        )

    return _partner_client_payload(
        client_user=None,
        name=name,
        phone=phone,
        email=email,
        company=company,
        is_new=True,
        is_offline=True,
        status="offline_no_phone",
    )

def _partner_client_row(record) -> dict[str, object]:
    client_user = getattr(record, "client_user", None)
    return {
        "id": record.id,
        "client_id": record.client_user_id,
        "name": record.name or getattr(client_user, "name", "") or getattr(client_user, "email", "") or "Client",
        "phone": record.phone or getattr(client_user, "username", "") or "",
        "email": record.email or getattr(client_user, "email", "") or "",
        "company": record.company or "",
        "is_new": False,
    }


class BaseDashboardHomeView(APIView):
    permission_classes = [IsAuthenticated]
    dashboard_role = ""
    allowed_roles: tuple[str, ...] = ()

    def has_dashboard_access(self, user) -> bool:
        roles = set(resolve_user_roles(user))
        return bool(roles.intersection(self.allowed_roles))

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.user and request.user.is_authenticated and not self.has_dashboard_access(request.user):
            raise PermissionDenied(
                detail={
                    "detail": f"This workspace is only available to {self.dashboard_role} accounts.",
                    "expected_dashboard_role": self.dashboard_role,
                }
            )


class ClientDashboardHomeView(BaseDashboardHomeView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request):
        jobs = ManagedJob.objects.filter(
            Q(client=request.user) | Q(created_by=request.user)
        ).select_related("assigned_shop", "source_quote_request", "source_quote").prefetch_related("job_events").order_by("-updated_at", "-created_at").distinct()
        payments = Payment.objects.filter(managed_job__in=jobs).order_by("-created_at")
        recent_jobs = [
            {
                "id": job.id,
                "reference": job.managed_reference,
                "job_reference": job.managed_reference,
                "quote_request_id": job.source_quote_request_id,
                "quote_id": job.source_quote_id,
                "quote_request_reference": _quote_request_reference(getattr(job, "source_quote_request", None)),
                "quote_reference": _quote_reference(getattr(job, "source_quote", None)),
                "title": job.title or "Print job",
                "status": job.status,
                "payment_status": job.payment_status,
                "assigned_shop_name": project_shop_identity(
                    getattr(job.assigned_shop, "name", ""),
                    actor="client",
                    topology_mode="managed",
                ),
                "client_total": str(job.client_total) if job.client_total is not None else None,
            }
            for job in jobs[:6]
        ]
        payment_rows = [
            {
                "id": payment.id,
                "managed_job_id": payment.managed_job_id,
                "reference": getattr(payment.managed_job, "managed_reference", ""),
                "job_reference": getattr(payment.managed_job, "managed_reference", ""),
                "payment_reference": payment.account_reference or f"Payment {payment.id}",
                "amount": str(payment.amount) if payment.amount is not None else None,
                "payment_status": payment.status,
                "method": payment.method,
                "channel": payment.method,
            }
            for payment in payments.select_related("managed_job")[:6]
        ]
        return Response(
            {
                "role": "client",
                "stats": {
                    "open_jobs": jobs.exclude(status__in=["completed", "cancelled"]).count(),
                    "awaiting_payment": jobs.filter(payment_status__in=["pending", "initiated"]).count(),
                    "in_production": jobs.filter(status__in=["accepted", "in_production", "ready"]).count(),
                },
                "recent_jobs": recent_jobs,
                "payments": payment_rows,
                "actions": {
                    "primary": "/quotes",
                    "secondary": "/dashboard/client#payments",
                },
            }
        )


class PartnerDashboardHomeView(BaseDashboardHomeView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get(self, request):
        jobs = ManagedJob.objects.filter(_partner_managed_job_filter(request.user)).select_related(
            "client",
            "assigned_shop",
        ).order_by("-updated_at", "-created_at")
        quote_requests = QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "assigned_manager").order_by("-updated_at", "-created_at").distinct()
        recent_jobs = [
            {
                "id": job.id,
                "reference": job.managed_reference,
                "job_reference": job.managed_reference,
                "quote_request_id": job.source_quote_request_id,
                "quote_id": job.source_quote_id,
                "quote_request_reference": _quote_request_reference(getattr(job, "source_quote_request", None)),
                "quote_reference": _quote_reference(getattr(job, "source_quote", None)),
                "title": job.title or "Managed print job",
                "status": job.status,
                "payment_status": job.payment_status,
                "assignment_status": job.assignment_status,
                "client_name": _manager_job_client_name(job, request.user),
                "client_total": str(job.client_total) if job.client_total is not None else None,
                "assigned_shop_name": getattr(job.assigned_shop, "name", "") or "Awaiting assignment",
            }
            for job in jobs[:8]
        ]
        request_rows = [
            {
                "id": quote_request.id,
                "reference": _quote_request_reference(quote_request),
                "quote_request_reference": _quote_request_reference(quote_request),
                "status": quote_request.status,
                "customer_name": _manager_quote_client_name(quote_request, request.user),
                "shop_name": getattr(quote_request.shop, "name", "") or "",
            }
            for quote_request in quote_requests[:8]
        ]
        return Response(
            {
                "role": "partner",
                "stats": {
                    "active_clients": jobs.exclude(client_id__isnull=True).values("client_id").distinct().count(),
                    "managed_jobs": jobs.count(),
                    "awaiting_client_payment": jobs.filter(payment_status__in=["pending", "initiated"]).count(),
                },
                "recent_jobs": recent_jobs,
                "quote_requests": request_rows,
                "actions": {
                    "primary": "/quotes",
                    "secondary": "/for-shops",
                },
            }
        )


class PartnerMarketRateListView(BaseDashboardHomeView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get(self, request):
        return Response(build_partner_market_rate_payload(user=request.user))


class PartnerDashboardProfileView(BaseDashboardHomeView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def _get_profile(self, user):
        profile, _ = UserProfile.objects.get_or_create(
            user=user,
            defaults={"default_markup_rate": Decimal("0.75")},
        )
        return profile

    def _payload(self, profile):
        if profile.manager_verified and profile.broker_profile_active:
            verification_status = "verified"
        elif not profile.broker_profile_active:
            verification_status = "rejected"
        else:
            verification_status = "pending"
        return {
            "default_markup_rate": str(profile.default_markup_rate),
            "manager_verified": verification_status == "verified",
            "verification_status": verification_status,
        }

    def get(self, request):
        from quotes.guardrails import (
            get_partner_markup_default_rate,
            get_partner_markup_min_rate,
        )

        profile = self._get_profile(request.user)
        rate = profile.default_markup_rate
        # A profile created before the manager workspace existed stores 0.0000,
        # which is below the quote guardrail's 5% floor and would make every
        # "Prepare quote" fail. Treat an unusable stored rate as unset and heal
        # it to the platform default so the manager can price the first job.
        if rate < get_partner_markup_min_rate():
            rate = get_partner_markup_default_rate()
            profile.default_markup_rate = rate
            profile.save(update_fields=["default_markup_rate", "updated_at"])
        return Response(self._payload(profile))

    def patch(self, request):
        from quotes.guardrails import get_partner_markup_max_rate, get_partner_markup_min_rate

        profile = self._get_profile(request.user)
        serializer = serializers.Serializer(data=request.data)
        serializer.fields["default_markup_rate"] = serializers.DecimalField(
            max_digits=5,
            decimal_places=4,
            min_value=get_partner_markup_min_rate(),
            max_value=get_partner_markup_max_rate(),
        )
        serializer.is_valid(raise_exception=True)
        profile.default_markup_rate = serializer.validated_data["default_markup_rate"]
        profile.save(update_fields=["default_markup_rate", "updated_at"])
        return Response(self._payload(profile))


class ProductionDashboardHomeView(BaseDashboardHomeView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get(self, request):
        assignments = JobAssignment.objects.filter(
            assigned_shop__owner=request.user,
            reassigned_from__isnull=True,
        ).select_related("managed_job", "assigned_shop").order_by("-operational_priority_level", "-id")
        jobs = ManagedJob.objects.filter(assigned_shop__owner=request.user).select_related("assigned_shop", "source_quote", "source_quote_request").order_by(
            "-operational_priority_level",
            "-updated_at",
        )
        recent_assignments = [
            {
                "id": assignment.id,
                "assignment_reference": _assignment_reference(assignment),
                "managed_job_id": assignment.managed_job_id,
                "reference": getattr(assignment.managed_job, "managed_reference", ""),
                "job_reference": getattr(assignment.managed_job, "managed_reference", ""),
                "quote_request_reference": _quote_request_reference(getattr(assignment.managed_job, "source_quote_request", None)),
                "quote_reference": _quote_reference(getattr(assignment.managed_job, "source_quote", None)),
                "status": assignment.status,
                "managed_job_status": getattr(assignment.managed_job, "status", ""),
                "payment_status": getattr(assignment.managed_job, "payment_status", ""),
                "priority": assignment.operational_priority_level,
                "due_at": assignment.due_at,
            }
            for assignment in assignments[:8]
        ]
        queue_rows = [
            {
                "id": job.id,
                "reference": job.managed_reference,
                "job_reference": job.managed_reference,
                "quote_request_id": job.source_quote_request_id,
                "quote_id": job.source_quote_id,
                "quote_request_reference": _quote_request_reference(getattr(job, "source_quote_request", None)),
                "quote_reference": _quote_reference(getattr(job, "source_quote", None)),
                "title": job.title or "Production job",
                "status": job.status,
                "payment_status": job.payment_status,
                "assignment_status": job.assignment_status,
                "source": _job_source(job),
            }
            for job in jobs[:8]
        ]
        return Response(
            {
                "role": "production",
                "stats": {
                    "incoming_assignments": assignments.filter(status="pending").count(),
                    "in_production": assignments.filter(status__in=["accepted", "in_production"]).count(),
                    "payment_holds": jobs.filter(payment_status__in=["pending", "initiated"]).count(),
                },
                "assignments": recent_assignments,
                "queue": queue_rows,
                "actions": {
                    "primary": "/dashboard/production#assignments",
                    "secondary": "/shop/jobs/incoming",
                },
            }
        )


class AdminDashboardHomeView(BaseDashboardHomeView):
    dashboard_role = "super_admin"
    allowed_roles = (CANONICAL_SUPER_ADMIN_ROLE,)

    def has_dashboard_access(self, user) -> bool:
        return is_super_admin(user)

    def get(self, request):
        return Response(build_admin_dashboard_payload())


class DashboardCountsView(APIView):
    permission_classes = [IsAuthenticated]

    def _unread_notifications(self, user) -> int:
        return Notification.objects.filter(user=user, read_at__isnull=True).count()

    def _client_counts(self, user) -> dict[str, int]:
        quotes = QuoteRequest.objects.filter(Q(created_by=user) | Q(on_behalf_of=user)).distinct()
        jobs = ManagedJob.objects.filter(Q(client=user) | Q(created_by=user)).distinct()
        return {
            "new_quotes": quotes.filter(quotes__status__in=["sent", "revised"]).distinct().count(),
            "payments_processing": Payment.objects.filter(
                Q(payer=user) | Q(managed_job__in=jobs),
                status__in=[Payment.STATUS_PENDING, Payment.STATUS_PROCESSING],
            ).distinct().count(),
            "active_jobs": jobs.exclude(status__in=[ManagedJobStatus.COMPLETED, ManagedJobStatus.CANCELLED]).count(),
            "completed_jobs": jobs.filter(status=ManagedJobStatus.COMPLETED).count(),
            "unread_notifications": self._unread_notifications(user),
        }

    def _manager_counts(self, user) -> dict[str, int]:
        requests = QuoteRequest.objects.filter(
            Q(created_by=user) | Q(assigned_manager=user) | Q(managed_jobs__broker=user)
        ).distinct()
        jobs = ManagedJob.objects.filter(_partner_managed_job_filter(user)).distinct()
        # One quote-level definition for every surface: the manager is waiting
        # on a quote when the shared projection says the manager owns the next
        # move. The client is waiting when the projection says the buyer owns it.
        request_rows = list(requests)
        waiting_on_manager = 0
        waiting_on_client = 0
        for quote_request in request_rows:
            step = resolve_quote_next_step(
                quote_request=quote_request, viewer_role="manager"
            )
            if step["is_mine"]:
                waiting_on_manager += 1
            elif step["owner_role"] == "buyer":
                waiting_on_client += 1
        return {
            "new_requests": waiting_on_manager,
            "quotes_awaiting_client": waiting_on_client,
            "paid_jobs_awaiting_dispatch": jobs.filter(
                payment_status=ManagedJobPaymentStatus.CONFIRMED,
                assignment_status=ManagedJobAssignmentStatus.UNASSIGNED,
            ).count(),
            "active_jobs": jobs.exclude(status__in=[ManagedJobStatus.COMPLETED, ManagedJobStatus.CANCELLED]).count(),
            "unread_notifications": self._unread_notifications(user),
        }

    def _shop_counts(self, user) -> dict[str, int]:
        assignments = JobAssignment.objects.filter(assigned_shop__owner=user, reassigned_from__isnull=True)
        jobs = ManagedJob.objects.filter(assigned_shop__owner=user).distinct()
        return {
            "new_assignments": assignments.filter(status=JobAssignmentStatus.PENDING).count(),
            "active_jobs": jobs.filter(status__in=[ManagedJobStatus.ASSIGNED, ManagedJobStatus.IN_PRODUCTION, ManagedJobStatus.FINISHING]).count(),
            "ready_jobs": jobs.filter(status=ManagedJobStatus.READY).count(),
            "unread_notifications": self._unread_notifications(user),
        }

    def get(self, request):
        roles = set(resolve_user_roles(request.user))
        if CANONICAL_PRODUCTION_ROLE in roles:
            role = "production"
            counts = self._shop_counts(request.user)
        elif CANONICAL_PARTNER_ROLE in roles:
            role = "partner"
            counts = self._manager_counts(request.user)
        elif CANONICAL_CLIENT_ROLE in roles:
            role = "client"
            counts = self._client_counts(request.user)
        else:
            role = "super_admin"
            counts = {"unread_notifications": self._unread_notifications(request.user)}
        return Response({"role": role, "counts": counts})


def _production_shop_filter(user):
    return Q(assigned_shop__owner=user)


def _partner_managed_job_filter(user):
    # Canonical rule lives in jobs.visibility so the partner job list and the
    # partner dispatch endpoint can never disagree about who may act on a job.
    return partner_managed_job_filter(user)


def _job_source(job: ManagedJob) -> str:
    quote_request = getattr(job, "source_quote_request", None)
    quote = getattr(job, "source_quote", None)
    request_snapshot = getattr(quote_request, "request_snapshot", None) or {}
    response_snapshot = getattr(quote, "response_snapshot", None) or {}
    if (
        request_snapshot.get("direct_shop_intake")
        or request_snapshot.get("source") == "direct_shop_submission"
        or response_snapshot.get("direct_shop_intake")
    ):
        return "direct_shop"
    return "brokered"


def _job_pricing_snapshot(job: ManagedJob, role: str) -> dict[str, str | None]:
    split = getattr(getattr(job, "source_quote", None), "financial_split", None)
    client_total = str(split.client_total) if split is not None else (str(job.client_total) if job.client_total is not None else None)
    production_cost = str(split.production_cost) if split is not None else None
    shop_payout = str(split.shop_payout) if split is not None else None
    broker_payout = str(split.broker_payout) if split is not None else None
    printy_fee = str(split.printy_fee) if split is not None else None
    if role == CANONICAL_PRODUCTION_ROLE:
        return {
            "production_cost": production_cost,
            "shop_payout": shop_payout,
            "paper_price": None,
            "finishing_price": None,
            "client_total": None,
            "broker_payout": None,
            "printy_fee": None,
        }
    if role == CANONICAL_PARTNER_ROLE:
        return {
            "production_cost": production_cost,
            "shop_payout": shop_payout,
            "client_total": client_total,
            "broker_payout": broker_payout,
            "manager_payout": broker_payout,
            "gross_margin": str(split.gross_margin) if split is not None else None,
            "printy_fee": printy_fee,
        }
    return {
        "client_total": client_total,
        "printy_fee": None,
    }


def _quote_customer_pricing_payload(quote: Quote | None) -> dict[str, str]:
    if quote is None:
        return {}
    split = getattr(quote, "financial_split", None)
    if split is not None:
        return {
            "production_cost": str(split.production_cost),
            "gross_margin": str(split.gross_margin),
            "broker_margin_amount": str(split.gross_margin),
            "broker_payout": str(split.broker_payout),
            "printy_fee": str(split.printy_fee),
            "final_client_price": str(split.client_total),
            "estimated_total": str(split.client_total),
        }
    snapshot = quote.response_snapshot if isinstance(quote.response_snapshot, dict) else {}
    customer_pricing = snapshot.get("customer_pricing")
    return dict(customer_pricing) if isinstance(customer_pricing, dict) else {}

def _dashboard_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dashboard_first_value(*values):
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _quote_product_label(quote_request: QuoteRequest, latest_response: Quote | None = None) -> str:
    root = _dashboard_dict(getattr(quote_request, "request_snapshot", None))
    nested = _dashboard_dict(root.get("request_snapshot"))
    calculator_inputs = _dashboard_dict(root.get("calculator_inputs"))
    response_snapshot = _dashboard_dict(getattr(latest_response, "response_snapshot", None))
    response_request = _dashboard_dict(response_snapshot.get("request_snapshot"))
    response_inputs = _dashboard_dict(response_snapshot.get("calculator_inputs"))
    draft_inputs = _dashboard_dict(getattr(getattr(quote_request, "source_draft", None), "calculator_inputs_snapshot", None))
    item = quote_request.items.select_related("product").order_by("id").first()
    product = getattr(item, "product", None) if item is not None else None
    label = _dashboard_first_value(
        root.get("product_label"),
        root.get("product_type"),
        nested.get("product_label"),
        nested.get("product_type"),
        calculator_inputs.get("product_label"),
        calculator_inputs.get("product_type"),
        response_snapshot.get("product_label"),
        response_snapshot.get("product_type"),
        response_request.get("product_label"),
        response_request.get("product_type"),
        response_inputs.get("product_label"),
        response_inputs.get("product_type"),
        draft_inputs.get("product_label"),
        draft_inputs.get("product_type"),
        getattr(item, "title", None),
        getattr(product, "name", None),
        getattr(quote_request, "notes", None),
    )
    return str(label or "Print request")


def _quote_partner_pricing_payload(
    quote_request: QuoteRequest, latest_response: Quote | None, *, client_view: bool = False
) -> dict[str, object]:
    split = getattr(latest_response, "financial_split", None) if latest_response is not None else None
    response_snapshot = _dashboard_dict(getattr(latest_response, "response_snapshot", None))
    customer_pricing = _dashboard_dict(response_snapshot.get("customer_pricing"))
    internal_pricing = _dashboard_dict(response_snapshot.get("internal_pricing_snapshot"))
    pricing = _dashboard_dict(response_snapshot.get("pricing"))
    totals = _dashboard_dict(response_snapshot.get("totals"))
    managed_job = quote_request.managed_jobs.order_by("-id").first()

    client_total = _dashboard_first_value(
        getattr(split, "client_total", None),
        customer_pricing.get("final_client_price"),
        customer_pricing.get("estimated_total"),
        internal_pricing.get("final_client_price"),
        pricing.get("grand_total"),
        totals.get("grand_total"),
        getattr(latest_response, "total", None),
        getattr(managed_job, "client_total", None),
    )
    production_cost = _dashboard_first_value(
        getattr(split, "production_cost", None),
        internal_pricing.get("production_cost"),
        customer_pricing.get("production_cost"),
        getattr(managed_job, "production_total", None),
    )
    gross_margin = _dashboard_first_value(
        getattr(split, "gross_margin", None),
        internal_pricing.get("gross_margin"),
        internal_pricing.get("broker_margin_amount"),
        customer_pricing.get("gross_margin"),
        customer_pricing.get("broker_margin_amount"),
    )

    margin_percent = None
    try:
        production_decimal = Decimal(str(production_cost))
        margin_decimal = Decimal(str(gross_margin))
        if production_decimal > 0:
            margin_percent = (margin_decimal / production_decimal * Decimal("100")).quantize(Decimal("0.01"))
    except Exception:
        margin_percent = _dashboard_first_value(
            internal_pricing.get("gross_margin_percent"),
            customer_pricing.get("gross_margin_percent"),
        )

    # LAW: a manager's own client pays no Printy fee. The frozen decision on the split
    # is authoritative; a quote that has not been split yet asks the same service the
    # send uses, so the badge can never disagree with what will be charged.
    fee_waived = (
        bool(getattr(split, "fee_waived", False))
        if split is not None
        else bool(fee_waived_for_quote_request(quote_request))
    )

    if client_view:
        # Audit #3b: clients see what they pay, never production cost or the
        # manager's margin. Keys are kept (as null) so the row shape is stable.
        return {
            "client_total": str(client_total) if client_total is not None else None,
            "production_cost": None,
            "gross_margin": None,
            "manager_margin": None,
            "margin_percent": None,
            "fee_waived": fee_waived,
        }
    return {
        "client_total": str(client_total) if client_total is not None else None,
        "production_cost": str(production_cost) if production_cost is not None else None,
        "gross_margin": str(gross_margin) if gross_margin is not None else None,
        "manager_margin": str(gross_margin) if gross_margin is not None else None,
        "printer_payout": (
            str(getattr(split, "shop_payout", None))
            if split is not None and getattr(split, "shop_payout", None) is not None
            else None
        ),
        "manager_payout": (
            str(getattr(split, "broker_payout", None))
            if split is not None and getattr(split, "broker_payout", None) is not None
            else None
        ),
        "broker_payout": (
            str(getattr(split, "broker_payout", None))
            if split is not None and getattr(split, "broker_payout", None) is not None
            else None
        ),
        "printy_fee": (
            str(getattr(split, "printy_fee", None))
            if split is not None and getattr(split, "printy_fee", None) is not None
            else None
        ),
        "margin_percent": str(margin_percent) if margin_percent is not None else None,
        "fee_waived": fee_waived,
    }


class BaseRoleDetailView(BaseDashboardHomeView):
    def _has_artwork(self, job: ManagedJob) -> bool:
        return job.job_files.filter(file_type__in=["artwork", "customer_upload"]).exists()

    def _request_snapshot_root(self, quote_request: QuoteRequest | None) -> dict[str, object]:
        return quote_request.request_snapshot if quote_request and isinstance(quote_request.request_snapshot, dict) else {}

    def _request_snapshot(self, quote_request: QuoteRequest | None) -> dict[str, object]:
        if not quote_request:
            return {}
        snapshot = self._request_snapshot_root(quote_request)
        nested = snapshot.get("request_snapshot")
        if isinstance(nested, dict):
            return nested
        return snapshot

    def _assigned_request_match_payload(self, quote_request: QuoteRequest, overrides: dict[str, object] | None = None) -> dict[str, object]:
        snapshot = self._request_snapshot_root(quote_request)
        nested = self._request_snapshot(quote_request)
        calculator_inputs = snapshot.get("calculator_inputs") if isinstance(snapshot.get("calculator_inputs"), dict) else {}
        overrides = overrides or {}

        def _pick(*values):
            for value in values:
                if value is None:
                    continue
                if isinstance(value, str) and not value.strip():
                    continue
                return value
            return None

        payload = {
            "product_type": _pick(overrides.get("product_type"), nested.get("product_type"), calculator_inputs.get("product_type")),
            "quantity": _pick(overrides.get("quantity"), nested.get("quantity"), calculator_inputs.get("quantity")),
            "finished_size": _pick(overrides.get("finished_size"), nested.get("finished_size"), nested.get("size_label"), calculator_inputs.get("finished_size")),
            "paper_stock": _pick(overrides.get("paper_stock"), nested.get("paper_stock"), calculator_inputs.get("paper_stock")),
            "print_sides": _pick(overrides.get("print_sides"), nested.get("print_sides"), calculator_inputs.get("print_sides")),
            "color_mode": _pick(overrides.get("color_mode"), nested.get("color_mode"), calculator_inputs.get("color_mode")),
            "lamination": _pick(overrides.get("lamination"), nested.get("lamination"), calculator_inputs.get("lamination")),
            "corner_rounding": _pick(overrides.get("corner_rounding"), nested.get("corner_rounding"), calculator_inputs.get("corner_rounding")),
            "finishings": _pick(overrides.get("finishings"), nested.get("finishings"), calculator_inputs.get("finishings")),
            "urgency_type": _pick(overrides.get("urgency_type"), nested.get("urgency_type"), calculator_inputs.get("urgency_type")),
            "requested_paper_category": _pick(overrides.get("requested_paper_category"), nested.get("requested_paper_category"), calculator_inputs.get("requested_paper_category")),
            "requested_gsm": _pick(overrides.get("requested_gsm"), nested.get("requested_gsm"), calculator_inputs.get("requested_gsm")),
            "total_pages": _pick(overrides.get("total_pages"), nested.get("total_pages"), calculator_inputs.get("total_pages")),
            "cover_stock": _pick(overrides.get("cover_stock"), nested.get("cover_stock"), calculator_inputs.get("cover_stock")),
            "insert_stock": _pick(overrides.get("insert_stock"), nested.get("insert_stock"), calculator_inputs.get("insert_stock")),
            "requested_cover_paper_category": _pick(overrides.get("requested_cover_paper_category"), nested.get("requested_cover_paper_category"), calculator_inputs.get("requested_cover_paper_category")),
            "requested_cover_gsm": _pick(overrides.get("requested_cover_gsm"), nested.get("requested_cover_gsm"), calculator_inputs.get("requested_cover_gsm")),
            "requested_insert_paper_category": _pick(overrides.get("requested_insert_paper_category"), nested.get("requested_insert_paper_category"), calculator_inputs.get("requested_insert_paper_category")),
            "requested_insert_gsm": _pick(overrides.get("requested_insert_gsm"), nested.get("requested_insert_gsm"), calculator_inputs.get("requested_insert_gsm")),
            "cover_lamination": _pick(overrides.get("cover_lamination"), nested.get("cover_lamination"), calculator_inputs.get("cover_lamination")),
            "binding_type": _pick(overrides.get("binding_type"), nested.get("binding_type"), calculator_inputs.get("binding_type")),
            "material_type": _pick(overrides.get("material_type"), nested.get("material_type"), calculator_inputs.get("material_type")),
            "product_subtype": _pick(overrides.get("product_subtype"), nested.get("product_subtype"), calculator_inputs.get("product_subtype")),
            "width_mm": _pick(overrides.get("width_mm"), nested.get("width_mm"), calculator_inputs.get("width_mm"), nested.get("custom_width_mm"), calculator_inputs.get("custom_width_mm")),
            "height_mm": _pick(overrides.get("height_mm"), nested.get("height_mm"), calculator_inputs.get("height_mm"), nested.get("custom_height_mm"), calculator_inputs.get("custom_height_mm")),
        }
        for key in ("lamination", "cover_lamination"):
            if payload.get(key) and not is_empty_finishing(payload.get(key)):
                payload[key] = normalize_finishing_slug(payload[key])
        payload["print_sides"] = normalize_print_sides(payload.get("print_sides"))
        payload["color_mode"] = normalize_color_mode(payload.get("color_mode"))
        return {key: value for key, value in payload.items() if value not in (None, "", [])}

    def _production_specs_snapshot(self, job: ManagedJob) -> dict[str, object]:
        request_snapshot = self._request_snapshot(getattr(job, "source_quote_request", None))
        operational_snapshot = job.operational_snapshot if isinstance(job.operational_snapshot, dict) else {}

        def _first_value(*values):
            for value in values:
                if value is None:
                    continue
                if isinstance(value, str) and not value.strip():
                    continue
                return value
            return None

        def _label(raw):
            if raw is None:
                return None
            return str(raw).replace("_", " ").replace("-", " ").strip().title()

        paper_name = _first_value(request_snapshot.get("paper_label"), request_snapshot.get("paper_stock"))
        paper_gsm = request_snapshot.get("requested_gsm")
        paper_label = None
        if paper_name and paper_gsm:
            paper_label = f"{paper_name} ({paper_gsm}gsm)"
        elif paper_name:
            paper_label = str(paper_name)
        elif paper_gsm:
            paper_label = f"{paper_gsm}gsm stock"

        finishing = _first_value(request_snapshot.get("lamination_label"), _label(request_snapshot.get("lamination")))
        notes = _first_value(
            operational_snapshot.get("needs_confirmation"),
            request_snapshot.get("custom_brief"),
            getattr(getattr(job, "source_quote_request", None), "notes", ""),
        )
        if isinstance(notes, list):
            notes = ", ".join(str(item).strip() for item in notes if str(item).strip())

        return {
            "product": _first_value(
                request_snapshot.get("product_label"),
                _label(request_snapshot.get("product_type")),
                job.title,
            ),
            "quantity": request_snapshot.get("quantity"),
            "size": _first_value(request_snapshot.get("finished_size"), request_snapshot.get("size_label")),
            "paper": paper_label,
            "print_sides": _first_value(request_snapshot.get("print_sides_label"), _label(request_snapshot.get("print_sides"))),
            "color_mode": _first_value(request_snapshot.get("color_mode_label"), _label(request_snapshot.get("color_mode"))),
            "finishing": finishing,
            "notes": notes,
            "matched_specs": operational_snapshot.get("matched_specs") or [],
        }

    def _client_tracking_payload(self, job: ManagedJob | None) -> dict[str, object | None]:
        if not job:
            return {
                "tracking_token": None,
                "public_token": None,
            }
        return {
            "tracking_token": str(job.tracking_token) if getattr(job, "tracking_token", None) else None,
            "public_token": None,
        }

    def _latest_response_for(self, quote_request):
        cached = getattr(quote_request, "_prefetched_objects_cache", {}).get("quotes")
        if cached is not None:
            candidates = [
                row
                for row in cached
                if str(getattr(row, "status", "") or "") != Quote.PENDING
            ]
            if not candidates:
                return None
            return max(
                candidates,
                key=lambda row: (
                    getattr(row, "created_at", None),
                    int(getattr(row, "id", 0) or 0),
                ),
            )
        return (
            quote_request.quotes.exclude(status=Quote.PENDING)
            .select_related("financial_split")
            .order_by("-created_at", "-id")
            .first()
        )

    def _latest_job_for(self, quote_request):
        # Job Ticket canonical resolution: paid-payment job, then
        # accepted-quote job, then latest-by-(created_at, id). Prefetched rows
        # are resolved in-memory; see jobs.canonical_job.
        from jobs.canonical_job import canonical_managed_job_for_request

        cached = getattr(quote_request, "_prefetched_objects_cache", {}).get("managed_jobs")
        if cached is not None:
            return canonical_managed_job_for_request(quote_request, jobs=list(cached))
        return canonical_managed_job_for_request(quote_request)

    def _quote_row(self, quote_request: QuoteRequest, *, request=None, viewer_read_at=None, client_view: bool = False) -> dict[str, object]:
        serialized = QuoteRequestReadSerializer(quote_request, context={"request": request}).data
        latest_response = self._latest_response_for(quote_request)
        latest_response_payload = serialized.get("latest_response")
        roles = set(resolve_user_roles(request.user)) if request is not None and getattr(request, "user", None) else set()
        # Audit #3b: the client dashboard never shows production cost or the
        # shop's identity, even when the buyer also holds a manager role.
        can_view_internal_pricing = (not client_view) and bool(
            roles.intersection({CANONICAL_PARTNER_ROLE, CANONICAL_SUPER_ADMIN_ROLE})
        )
        customer_pricing = _quote_customer_pricing_payload(latest_response) if can_view_internal_pricing else {}
        if latest_response_payload and customer_pricing:
            latest_response_payload = dict(latest_response_payload)
            response_snapshot = dict(latest_response_payload.get("response_snapshot") or {})
            response_snapshot["customer_pricing"] = {
                **dict(response_snapshot.get("customer_pricing") or {}),
                **customer_pricing,
            }
            latest_response_payload["response_snapshot"] = response_snapshot
        row = {
            "id": quote_request.id,
            "reference": _quote_request_reference(quote_request),
            "code": _quote_request_reference(quote_request),
            "tracking_url": tracking_url(_quote_request_reference(quote_request)),
            "quote_request_reference": _quote_request_reference(quote_request),
            "quote_reference": _quote_reference(latest_response),
            "product": _quote_product_label(quote_request, latest_response),
            # BUG-002/BUG-009: a submitted request is not a sent quote. The
            # manager quote board must key off whether a response exists, not
            # the request status label ("submitted" normalizes to "sent").
            "status": (
                (getattr(latest_response, "status", "") or "pending")
                if (latest_response is not None and not client_view)
                else ("pending" if not client_view else (serialized.get("status") or quote_request.status))
            ),
            "raw_status": (
                (getattr(latest_response, "status", "") or "")
                if (latest_response is not None and not client_view)
                else (serialized.get("raw_status") or quote_request.status)
            ),
            "status_label": (
                quote_response_status_label(normalize_quote_response_status(getattr(latest_response, "status", "")))
                if (latest_response is not None and not client_view)
                else ("Pending" if not client_view else (serialized.get("status_label") or quote_request.status))
            ),
            "has_response": latest_response is not None,
            "quote_sent_at": getattr(latest_response, "sent_at", None) if latest_response is not None else None,
            # LAW 37-41: a manager sees first name only until escrow/origin;
            # the owning client (client_view) keeps their own full name.
            "customer_name": (
                (quote_request.customer_name or "Client")
                if client_view or not (
                    request is not None
                    and CANONICAL_PARTNER_ROLE in set(resolve_user_roles(getattr(request, "user", None)))
                )
                else _manager_quote_client_name(
                    quote_request,
                    getattr(request, "user", None),
                )
            ),
            "shop_name": (
                (getattr(quote_request.shop, "name", "") or "")
                if not client_view
                else ("Verified Print Partner" if quote_request.shop_id else "")
            ),
            "assigned_manager": serialized.get("assigned_manager"),
            "assigned_manager_name": (serialized.get("assigned_manager") or {}).get("display_name") or "",
            "request_snapshot": serialized.get("request_snapshot") or {},
            "attachments": serialized.get("attachments") or [],
            "artwork": serialized.get("artwork") or {},
            "latest_response": latest_response_payload,
            "created_at": quote_request.created_at,
            "updated_at": quote_request.updated_at,
            **_quote_partner_pricing_payload(quote_request, latest_response, client_view=client_view),
            # Law 7.5: section + attention/muted flags for the quote list.
            **quote_flags(
                request_status=serialized.get("status") or quote_request.status,
                latest_response_status=getattr(latest_response, "status", ""),
                viewer_role=(
                    "partner"
                    if not client_view
                    and request is not None
                    and CANONICAL_PARTNER_ROLE in set(resolve_user_roles(request.user))
                    else "client"
                ),
            ),
            # Law 7.11: per-viewer read state. Never part of status/section/
            # needs_attention/muted.
            **read_fields(viewer_read_at),
        }
        ended = {
            QuoteStatus.CANCELLED: ("cancelled", "Withdrawn"),
            QuoteStatus.REJECTED: ("rejected", "Declined"),
        }.get(quote_request.status)
        if ended and not client_view:
            # The offer keeps its own status. Nothing can be priced or sent any more,
            # so the manager must not see it as pending or sent.
            row["status"], row["status_label"] = ended
            row["raw_status"] = quote_request.status
        if not client_view:
            # What the client picked in the calculator. The manager prices from
            # this, so a request for a faster print cannot go unnoticed.
            asked = _dashboard_dict(self._request_snapshot_root(quote_request).get("request_details"))
            row["client_request"] = {
                "speed": str(asked.get("speed") or ""),
                "delivery_location": str(asked.get("delivery_location") or ""),
                "notes": quote_request.notes or "",
                # One item has one quantity the manager can price again; several have not.
                "quantity": _dashboard_int(self._assigned_request_match_payload(quote_request).get("quantity"))
                if len(quote_request.items.all()) < 2
                else None,
            }
        quote_viewer_role = "buyer" if client_view else "manager"
        row["next_step"] = resolve_quote_next_step(
            quote_request=quote_request,
            viewer_role=quote_viewer_role,
        )
        row["attention"] = build_attention(
            quote_request, quote_viewer_role, row["next_step"]
        )
        managed_job = self._latest_job_for(quote_request)
        # P10 (C04): quote row ticket comes from the quote authority; the
        # nested managed job (if any) gets its own job ticket so one card
        # cannot carry two owners/actions.
        ticket_role = (
            "buyer" if client_view else
            ("manager" if request is not None and CANONICAL_PARTNER_ROLE in set(resolve_user_roles(request.user)) else "buyer")
        )
        try:
            from jobs.ticket_projection import build_ticket
            row["ticket"] = build_ticket(quote_request, viewer_role=ticket_role)
            managed_job_ticket = (
                build_ticket(managed_job, viewer_role=ticket_role)
                if managed_job is not None
                else None
            )
        except Exception:
            row["ticket"] = None
            managed_job_ticket = None
        row["managed_job"] = {
            "id": managed_job.id,
            "job_reference": managed_job.managed_reference,
            "code": job_code(managed_job),
            "from_quote_ref": job_from_quote_ref(managed_job),
            "tracking_url": job_tracking_url(managed_job),
            "quote_request_reference": _quote_request_reference(quote_request),
            "quote_reference": _quote_reference(getattr(managed_job, "source_quote", None)),
            "status": managed_job.status,
            "payment_status": managed_job.payment_status,
            "assignment_status": managed_job.assignment_status,
            "dispatched_at": managed_job.dispatched_at,
            **self._client_tracking_payload(managed_job),
            "ticket": managed_job_ticket,
        } if managed_job else None
        return row

    def _ticket_for_job(self, job: ManagedJob, role: str):
        # P10 (C04): one server-computed ticket (7 stages).
        try:
            from jobs.ticket_projection import build_ticket
            viewer_role = {
                CANONICAL_CLIENT_ROLE: "buyer",
                CANONICAL_PARTNER_ROLE: "manager",
                CANONICAL_PRODUCTION_ROLE: "printer",
                CANONICAL_SUPER_ADMIN_ROLE: "admin",
            }.get(role, "buyer")
            return build_ticket(job, viewer_role=viewer_role)
        except Exception:
            import logging
            logging.getLogger("jobs.ticket").exception("ticket projection failed for job %s", getattr(job, "id", None))
            return None

    def _job_row(self, job: ManagedJob, *, role: str, viewer_read_at=None) -> dict[str, object]:
        artwork_state = managed_job_artwork_state(managed_job=job)
        artwork_workflow = get_artwork_workflow_payload(job)
        payment_block_reason = artwork_payment_block_reason(job)
        if role == CANONICAL_PRODUCTION_ROLE:
            # Law 1.3: the printer view carries no payment information.
            artwork_workflow = {key: value for key, value in artwork_workflow.items() if key != "payment_block_reason"}
            payment_block_reason = None
        cached_assignments = getattr(job, "_prefetched_objects_cache", {}).get("assignments")
        if cached_assignments is not None:
            active = [
                row
                for row in cached_assignments
                if getattr(row, "reassigned_from_id", None) is None
            ]
            assignment = max(active, key=lambda row: int(getattr(row, "id", 0) or 0)) if active else None
        else:
            assignment = job.assignments.filter(reassigned_from__isnull=True).order_by("-id").first()
        row = {
            "id": job.id,
            "reference": job.managed_reference,
            "job_reference": job.managed_reference,
            "code": job_code(job),
            "from_quote_ref": job_from_quote_ref(job),
            "tracking_url": job_tracking_url(job),
            "quote_request_id": job.source_quote_request_id,
            "quote_id": job.source_quote_id,
            "quote_request_reference": _quote_request_reference(getattr(job, "source_quote_request", None)),
            "quote_reference": _quote_reference(getattr(job, "source_quote", None)),
            "tracking_reference": job.managed_reference or (str(job.tracking_token) if getattr(job, "tracking_token", None) else ""),
            "production_assignment_reference": _assignment_reference(assignment),
            "title": job.title or "Managed print job",
            # The list card has no canonical spec, so publish the buyer-visible
            # product label for the row title (QA N11a). It is a product name,
            # never the quote note or client identity.
            "product_label": (
                _quote_product_label(job.source_quote_request, job.source_quote)
                if getattr(job, "source_quote_request", None) is not None
                else ""
            ),
            "status": job.status,
            "payment_status": job.payment_status,
            "assignment_status": job.assignment_status,
            # The manager card renders its dispatched state (and hides the
            # dispatch control) from this field; omitting it made every list
            # refresh look like the job had never been dispatched.
            "dispatched_at": job.dispatched_at,
            "requested_deadline": job.requested_deadline,
            "updated_at": job.updated_at,
            **artwork_state,
            "artwork_confirmation": get_artwork_confirmation_payload(job),
            "artwork_workflow": artwork_workflow,
            "payment_block_reason": payment_block_reason,
            "payment_confirmed": str(job.payment_status or "").lower() in {"confirmed", "release_ready", "released"},
            "pricing": _job_pricing_snapshot(job, role),
            # Law Part 4: due date, current stage, owner, next action, time
            # remaining and (per role) SLAs, timestamps and revisions. The role
            # allowlist decides exactly which timeliness fields are exposed.
            "timing": project_canonical(timing_fields(job), projection_role_for_actor(role)),
            # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
            "ticket": self._ticket_for_job(job, role),
            # Law 7.5: the server decides the section, whether the viewer must
            # act now, and whether the row is a muted (finished/complete) one.
            **job_flags(job=job, role=role),
            # Law 7.11: per-viewer read state, independent of the flags above.
            **read_fields(viewer_read_at),
        }
        if role == CANONICAL_CLIENT_ROLE:
            row.update(self._client_tracking_payload(job))
            from accounts.services.manager_trust import manager_trust_fields

            broker = getattr(job, "broker", None)
            trust = (
                manager_trust_fields(getattr(broker, "profile", None), user=broker)
                if broker is not None
                else {"trust_signal": None, "verification_detail": None, "trust_extras": []}
            )
            row["manager_name"] = (
                getattr(getattr(broker, "profile", None), "public_display_name", "")
                or getattr(broker, "name", "")
                or ""
            )
            row["manager_trust_signal"] = trust["trust_signal"]
            row["manager_verification_detail"] = trust["verification_detail"]
            row["manager_trust_extras"] = trust["trust_extras"]
            # The buyer deals with their Printy manager, never the production
            # shop. Print/printer ownership is projected onto the manager so no
            # buyer surface can say "the printer is responsible".
            timing = row.get("timing")
            if isinstance(timing, dict):
                owner = str(timing.get("stage_owner") or "").strip().lower()
                if owner in {"printer", "shop", "production", "press", "printshop"}:
                    timing["stage_owner"] = "manager"
                action = str(timing.get("next_action") or "").strip()
                timing["next_action"] = _BUYER_NEXT_ACTION.get(action.lower(), action)
        if role == CANONICAL_PARTNER_ROLE:
            # LAW 37-41: first name only until this job is paid into escrow
            # or the client is this manager's origin client. _job_row has no
            # request; the job's broker is the partner viewer by construction
            # of the partner job queryset, so project against them.
            row["client_name"] = _manager_job_client_name(job, getattr(job, "broker", None))
            row["assigned_shop_id"] = job.assigned_shop_id
            row["assigned_shop_name"] = getattr(job.assigned_shop, "name", "") or "Awaiting assignment"
            row["payout_hold"] = bool(job.payout_hold)
            row["is_test_job"] = is_test_job(job)
            row["is_late"] = bool(job.is_late)
            row["lateness_minutes"] = job.lateness_minutes
        if role == CANONICAL_PRODUCTION_ROLE:
            row["assigned_shop_name"] = getattr(job.assigned_shop, "name", "") or "Production Shop"
            row["specs"] = self._production_specs_snapshot(job)
            row["source"] = _job_source(job)
        _resolver_role = {"client": "buyer", "partner": "manager", "production": "printer"}.get(role)
        if _resolver_role is not None:
            row["next_step"] = resolve_next_step(job, _resolver_role)
            row["attention"] = build_attention(job, _resolver_role, row["next_step"])
            row["workflow"] = build_workflow(job, viewer_role=_resolver_role)
        return row


class ClientQuoteListView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request):
        rows = (
            QuoteRequest.objects.filter(Q(created_by=request.user) | Q(on_behalf_of=request.user))
            .select_related("shop", "assigned_manager")
            .prefetch_related(
                Prefetch("quotes", queryset=Quote.objects.select_related("shop", "financial_split")),
                Prefetch(
                    "managed_jobs",
                    queryset=ManagedJob.objects.select_related(
                        "assigned_shop", "source_quote", "source_quote_request"
                    ).prefetch_related("assignments", "job_events", "job_files"),
                ),
                "attachments",
                "items",
            )
            .distinct()
            .order_by("-updated_at", "-created_at")
        )
        payload = [self._quote_row(item, request=request, client_view=True) for item in rows]
        read_states = read_map(viewer=request.user, item_type=READ_STATE_QUOTE_REQUEST, item_ids=[row["id"] for row in payload])
        for row in payload:
            row.update(read_fields(read_states.get(row["id"])))
        return Response({"role": "client", "results": order_quotes(payload)})


class ClientQuoteDetailView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request, pk):
        quote_request = get_object_or_404(
            QuoteRequest.objects.select_related("shop", "on_behalf_of", "assigned_manager"),
            Q(created_by=request.user) | Q(on_behalf_of=request.user),
            pk=pk,
        )
        read_at = mark_read(viewer=request.user, item_type=READ_STATE_QUOTE_REQUEST, item_id=quote_request.id)
        return Response({"role": "client", "quote": ClientQuoteRequestDetailSerializer(quote_request, context={"request": request}).data, **read_fields(read_at)})


class ClientJobListView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request):
        jobs = (
            ManagedJob.objects.filter(Q(client=request.user) | Q(created_by=request.user))
            .select_related("assigned_shop", "source_quote", "source_quote_request", "client", "broker", "created_by")
            .prefetch_related("job_events", "assignments", "job_files")
            .order_by("-updated_at", "-created_at")
            .distinct()
        )
        rows = [self._job_row(job, role=CANONICAL_CLIENT_ROLE) for job in jobs]
        read_states = read_map(viewer=request.user, item_type=READ_STATE_JOB, item_ids=[row["id"] for row in rows])
        for row in rows:
            row.update(read_fields(read_states.get(row["id"])))
        return Response({"role": "client", "results": order_jobs(rows)})


# DEPRECATED (Stage 1A): legacy buyer 7-milestone tracker. New clients use the
# five-stage card envelope (managed-jobs/<pk>/card/).
class ClientTrackedJobsView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request):
        results = buyer_tracked_jobs(
            user=request.user, history=str(request.query_params.get("history") or "") in {"1", "true"}
        )
        # NEW ribbon state, same as the other list endpoints.
        read_states = read_map(viewer=request.user, item_type=READ_STATE_JOB, item_ids=[row["id"] for row in results])
        for row in results:
            row.update(read_fields(read_states.get(row["id"])))
        return Response({"role": "client", "count": len(results), "results": results})


class ClientJobDetailView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request, pk):
        job = get_object_or_404(
            ManagedJob.objects.select_related(
                "assigned_shop",
                "source_quote",
                "source_quote_request",
                "client",
                "broker",
                "created_by",
            ).prefetch_related("assignments", "job_files", "job_events"),
            Q(client=request.user) | Q(created_by=request.user),
            pk=pk,
        )
        read_at = mark_read(viewer=request.user, item_type=READ_STATE_JOB, item_id=job.id)
        return Response(
            {
                "role": "client",
                "job": self._job_row(job, role=CANONICAL_CLIENT_ROLE, viewer_read_at=read_at),
                "settlement": None,
                **read_fields(read_at),
            }
        )


class ClientTrackedJobDetailView(BaseRoleDetailView):
    """The signed-in buyer's full timeline for one of their paid jobs.

    Resolved by the secure job id, not a shareable tracking code. The ownership
    filter is the same one behind the buyer's tracked-jobs list, so a buyer can
    never open another buyer's job (or an unpaid one), and the payload is the
    same buyer projection used on the dashboard plus the canonical stage
    timeline. No manager, shop, cost or margin fields are added here.
    """

    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    # The public tracker may expose who currently holds a stage. The signed-in
    # buyer view keeps the same buyer projection as the dashboard, so remove
    # internal ownership and next-action notes from the canonical timeline.
    _BUYER_TIMELINE_FIELDS = (
        "key",
        "label",
        "started_at",
        "due_at",
        "completed_at",
        "time_taken_minutes",
        "time_remaining_minutes",
        "is_overdue",
        "state",
    )

    def get(self, request, pk):
        job = get_object_or_404(tracked_jobs_queryset(user=request.user), pk=pk)
        events = list(job.job_events.all())
        timeline = stage_timeline(job, events=events)
        timeline["stages"] = [
            {field: stage.get(field) for field in self._BUYER_TIMELINE_FIELDS}
            for stage in timeline.get("stages", [])
        ]
        job_payload = build_tracked_job(job)
        # build_tracked_job leaves private sort helpers on the row for the
        # dashboard list; the detail payload is not a list item, so drop them.
        for internal in ("_due_sort", "_delivered_sort", "_job_id"):
            job_payload.pop(internal, None)
        # Opening the job clears its NEW ribbon on the list.
        read_at = mark_read(viewer=request.user, item_type=READ_STATE_JOB, item_id=job.id)
        return Response(
            {
                "role": "client",
                "job": job_payload,
                "timeline": timeline,
                "tracking_reference": job_code(job),
                "tracking_url": job_tracking_url(job),
                **read_fields(read_at),
            }
        )


class ClientPaymentListView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    def get(self, request):
        jobs = ManagedJob.objects.filter(Q(client=request.user) | Q(created_by=request.user))
        payments = Payment.objects.filter(managed_job__in=jobs).select_related("managed_job").order_by("-created_at")
        return Response(
            {
                "role": "client",
                "results": [
                    {
                        "id": payment.id,
                        "reference": getattr(payment.managed_job, "managed_reference", ""),
                        "job_reference": getattr(payment.managed_job, "managed_reference", ""),
                        "payment_reference": payment.account_reference or f"Payment {payment.id}",
                        "amount": str(payment.amount) if payment.amount is not None else None,
                        "payment_status": payment.status,
                        "channel": payment.method,
                        "created_at": payment.created_at,
                    }
                    for payment in payments
                ],
            }
        )


class ManagerCapablePartnerQuoteView(BaseRoleDetailView):
    def has_dashboard_access(self, user) -> bool:
        return super().has_dashboard_access(user) or (
            has_capability(user, "can_manage_clients")
            or has_capability(user, "can_source_jobs")
        )


class PartnerQuoteListDetailView(ManagerCapablePartnerQuoteView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get_queryset(self, request):
        return QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "on_behalf_of", "assigned_manager").prefetch_related(
            Prefetch("quotes", queryset=Quote.objects.select_related("shop", "financial_split")),
            Prefetch(
                "managed_jobs",
                queryset=ManagedJob.objects.select_related(
                    "assigned_shop", "source_quote", "source_quote_request"
                ).prefetch_related("assignments", "job_events", "job_files"),
            ),
            "attachments",
            "items",
        ).distinct().order_by("-updated_at", "-created_at")

    def get(self, request, pk=None):
        if pk is not None:
            quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
            latest_response = quote_request.quotes.exclude(status=Quote.PENDING).select_related("shop").order_by("-created_at", "-id").first()
            payload = self._quote_row(quote_request, request=request)
            payload.update(read_fields(mark_read(viewer=request.user, item_type=READ_STATE_QUOTE_REQUEST, item_id=quote_request.id)))
            # LAW 37-41: contact/full name only once paid into escrow or for
            # this manager's origin client; otherwise first name only.
            _client_visible = manager_can_see_client_identity(
                request.user,
                client_user=client_user_for_quote_request(quote_request),
                quote_request=quote_request,
            )
            if _client_visible:
                payload["client_name"] = quote_request.customer_name or getattr(quote_request.on_behalf_of, "name", "") or "Client"
                payload["client_email"] = quote_request.customer_email or getattr(quote_request.on_behalf_of, "email", "")
                payload["client_phone"] = quote_request.customer_phone
            else:
                payload["client_name"] = _manager_quote_client_name(quote_request, request.user)
                payload["client_email"] = ""
                payload["client_phone"] = ""
            payload["client_has_account"] = client_user_for_quote_request(quote_request) is not None
            payload["on_behalf_of_user_id"] = quote_request.on_behalf_of_id
            payload["latest_response"] = QuoteResponseReadSerializer(latest_response, context={"request": request}).data if latest_response else None
            managed_job = quote_request.managed_jobs.select_related("assigned_shop").order_by("-id").first()
            if managed_job:
                job_read_at = mark_read(viewer=request.user, item_type=READ_STATE_JOB, item_id=managed_job.id)
                payload["managed_job"] = self._job_row(managed_job, role=CANONICAL_PARTNER_ROLE, viewer_read_at=job_read_at)
            return Response({"role": "partner", "quote": payload})
        rows = [self._quote_row(item, request=request) for item in self.get_queryset(request)]
        read_states = read_map(viewer=request.user, item_type=READ_STATE_QUOTE_REQUEST, item_ids=[row["id"] for row in rows])
        for row in rows:
            row.update(read_fields(read_states.get(row["id"])))
        return Response({"role": "partner", "results": order_quotes(rows)})


def _partner_quote_send_key(*, production_cost_inputs, financial_split, gross_margin_type, gross_margin_value, note, speed_tier: str = "") -> str:
    payload = json.dumps(
        {
            "production_cost_inputs": production_cost_inputs if isinstance(production_cost_inputs, dict) else None,
            "production_cost": str(financial_split["production_cost"]),
            "client_total": str(financial_split["client_total"]),
            "gross_margin_type": gross_margin_type,
            "gross_margin_value": str(gross_margin_value or ""),
            "note": str(note or ""),
            "speed_tier": str(speed_tier or ""),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_partner_speed_option(*, quote_request, base_price, request, shop=None):
    """Resolve the requested tier and every timeline that can be offered."""
    tier_key = str(request.data.get("speed_tier") or "").strip().lower()
    # A manager-prepared quote lives on the response, not on the request: the
    # buyer request is assigned to a manager before any shop is chosen, so
    # quote_request.shop stays NULL until much later. The prepared response is
    # the shop this quote is for.
    selected_shop = shop or quote_request.shop
    if selected_shop is None:
        if tier_key:
            return None, [], Response(
                {"detail": "This request has no production shop yet."}, status=400
            )
        return None, [], None
    options = build_speed_options(
        shop=selected_shop,
        product_category=str(request.data.get("product_category") or "").strip().lower(),
        base_production_cost=base_price,
    )
    if not tier_key:
        return None, options, None
    option = select_speed_option(options=options, tier_key=tier_key)
    if option is None:
        return None, options, Response(
            {"detail": "That speed option is not available for this printer."}, status=400
        )
    return option, options, None


class PartnerQuoteDeclineView(ManagerCapablePartnerQuoteView):
    """The manager's explicit "I cannot take this request" action.

    Declining never deletes the request. The buyer keeps the specs and can
    choose another verified manager, while the manager keeps the audit trail
    in the request snapshot. A request that already has a paid job cannot be
    declined from here.
    """

    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get_queryset(self, request):
        return QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "on_behalf_of", "assigned_manager").distinct()

    def post(self, request, pk):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return Response({"detail": "Tell the client why you cannot take this request."}, status=400)
        if quote_request.status in {QuoteStatus.CANCELLED, QuoteStatus.REJECTED, QuoteStatus.CLOSED}:
            return Response(
                {"detail": "This request is already closed.", "status": quote_request.status},
                status=400,
            )
        from accounts.services.client_visibility import PAID_PAYMENT_STATUSES

        if quote_request.managed_jobs.filter(
            payment_status__in=PAID_PAYMENT_STATUSES
        ).exists():
            return Response({"detail": "A paid job already exists on this request."}, status=400)
        if quote_request.quotes.filter(status="accepted").exists():
            return Response({"detail": "An accepted offer already exists on this request."}, status=400)

        snapshot = dict(quote_request.request_snapshot or {})
        snapshot["manager_declined"] = {
            "reason": reason,
            "declined_at": timezone.now().isoformat(),
            "declined_by": request.user.id,
        }
        quote_request.request_snapshot = snapshot
        quote_request.status = QuoteStatus.REJECTED
        quote_request.save(update_fields=["request_snapshot", "status", "updated_at"])
        # Law 55 / 2e: decline timestamps the manager response and immediately
        # makes the client eligible to switch.
        from jobs.manager_assignments import mark_manager_responded_for_quote_request
        from jobs.models import JobManagerAssignment

        mark_manager_responded_for_quote_request(
            quote_request,
            request.user,
            status=JobManagerAssignment.Status.DECLINED,
        )

        from notifications.fanout import emit_event

        emit_event(
            "quote_declined",
            quote_request=quote_request,
            actor=request.user,
            extra={
                "cycle": f"declined:{quote_request.id}:{quote_request.updated_at.isoformat() if quote_request.updated_at else ''}",
                "reason": reason,
            },
        )
        record = {
            "quote_request_id": quote_request.id,
            "status": quote_request.status,
            "reason": reason,
            "declined_at": snapshot["manager_declined"]["declined_at"],
        }
        return Response(record, status=200)


class PartnerQuoteSendToClientView(ManagerCapablePartnerQuoteView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get_queryset(self, request):
        return QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "on_behalf_of", "assigned_manager").distinct()

    @transaction.atomic
    def post(self, request, pk):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        # Serialise two concurrent sends (double-click / retry). Without the
        # lock both requests saw the old response and both sent an email.
        # Lock only this row: PostgreSQL refuses FOR UPDATE on the nullable
        # side of the LEFT OUTER JOINs created by select_related() for shop,
        # on_behalf_of and assigned_manager.
        quote_request = QuoteRequest.objects.select_for_update(of=("self",)).select_related(
            "shop", "on_behalf_of", "assigned_manager"
        ).get(pk=quote_request.pk)
        # LAW 4-5: one decision for the whole send. The displayed pricing and the
        # persisted split below must both use it, or the sent quote would disagree
        # with what the client is charged.
        fee_waived = fee_waived_for_quote_request(quote_request)
        request_snapshot = dict(quote_request.request_snapshot or {})
        pending_client = dict(request_snapshot.get("pending_client") or {})
        # A client-created request belongs to an account client through
        # created_by even when on_behalf_of is null. Only a request with neither
        # link is an offline (manager-led) quote that needs captured contacts.
        account_client = client_user_for_quote_request(quote_request)
        # LAW 8: the send step carries its own client section - name and phone
        # (WhatsApp), email optional. Writing it into pending_client here means the
        # first-touch resolution further down creates or links the client record on
        # this same request, for a quote that is no longer a draft. Nothing is
        # touched once the request already has a client.
        if quote_request.on_behalf_of_id is None and account_client is None:
            for body_key, snapshot_key in (
                ("client_name", "name"),
                ("client_phone", "phone"),
                ("client_email", "email"),
                ("client_company", "company"),
            ):
                value = str(request.data.get(body_key) or "").strip()
                if value:
                    pending_client[snapshot_key] = value
        if quote_request.on_behalf_of_id is None and pending_client.get("client_user_id"):
            quote_request.on_behalf_of_id = pending_client["client_user_id"]
            quote_request.customer_name = pending_client.get("name") or quote_request.customer_name
            quote_request.customer_email = pending_client.get("email") or quote_request.customer_email
            quote_request.customer_phone = pending_client.get("phone") or quote_request.customer_phone
            quote_request.request_snapshot = request_snapshot
            quote_request.save(
                update_fields=["on_behalf_of", "customer_name", "customer_email", "customer_phone", "request_snapshot", "updated_at"]
            )
        is_offline_quote = quote_request.on_behalf_of_id is None and account_client is None
        if is_offline_quote and not _pending_client_has_offline_contact(pending_client, quote_request):
            return Response({"detail": "Client phone, email, or name is required for offline partner quote requests."}, status=400)
        if is_offline_quote:
            pending_client["offline_client"] = True
            pending_client["name"] = pending_client.get("name") or quote_request.customer_name
            pending_client["email"] = pending_client.get("email") or quote_request.customer_email
            pending_client["phone"] = pending_client.get("phone") or quote_request.customer_phone
            pending_client["company"] = pending_client.get("company") or ""
            # LAW 8-9: the manager adds the client here, at the send-quote step, from the
            # name + phone (WhatsApp) they captured; email is optional. This is the same
            # first-touch path the attach endpoint uses: a phone that already belongs to a
            # client account is linked and never re-originated, and anything else records
            # this manager as the client's origin through a phone-first invite.
            captured_phone = pending_client.get("phone") or ""
            captured_email = pending_client.get("email") or ""
            if captured_phone or captured_email:
                try:
                    captured_client = _resolve_or_create_partner_client(
                        partner_user=request.user,
                        client_name=pending_client.get("name") or "",
                        client_email=captured_email,
                        client_phone=captured_phone,
                        client_company=pending_client.get("company") or "",
                    )
                except ValueError as exc:
                    return Response({"detail": str(exc)}, status=400)
                pending_client["name"] = pending_client.get("name") or captured_client.get("name") or ""
                pending_client["phone"] = captured_client.get("phone") or pending_client.get("phone") or ""
                pending_client["email"] = pending_client.get("email") or captured_client.get("email") or ""
                if captured_client.get("invite_id"):
                    pending_client["invite_id"] = captured_client["invite_id"]
                    pending_client["claim_token"] = captured_client.get("claim_token")
                    pending_client["invite_status"] = captured_client.get("status")
                linked_client_id = captured_client.get("client_id")
                if linked_client_id:
                    pending_client["client_user_id"] = linked_client_id
                    pending_client["offline_client"] = False
                    quote_request.on_behalf_of_id = linked_client_id
            request_snapshot["pending_client"] = pending_client
            request_snapshot.setdefault("offline_claim_token", _new_offline_claim_token())
            quote_request.customer_name = pending_client.get("name") or quote_request.customer_name
            quote_request.customer_email = pending_client.get("email") or quote_request.customer_email
            quote_request.customer_phone = pending_client.get("phone") or quote_request.customer_phone
            quote_request.request_snapshot = request_snapshot
            if quote_request.on_behalf_of_id:
                quote_request.save(
                    update_fields=["on_behalf_of", "customer_name", "customer_email", "customer_phone", "request_snapshot", "updated_at"]
                )
            else:
                quote_request.save(update_fields=["customer_name", "customer_email", "customer_phone", "request_snapshot", "updated_at"])
            # A captured phone that resolved to an existing client account is no longer an
            # offline client: they pay from their own account, so this request must not push
            # an anonymous STK below.
            is_offline_quote = quote_request.on_behalf_of_id is None and account_client is None
        # The client section can link the client on this very request, and the client is
        # what decides the fee. Re-derive once the pair is settled so the pricing shown to
        # the client and the split persisted below use one decision, not two.
        fee_waived = fee_waived_for_quote_request(quote_request)
        latest_response = quote_request.quotes.order_by("-created_at", "-id").first()
        if latest_response is None or latest_response.total is None:
            return Response(
                {
                    "code": "QUOTE_NOT_PREPARED",
                    "detail": "Prepare and price the quote before sending it to the client.",
                },
                status=400,
            )

        # LAW 2.3: a revision that moves the client total must show the buyer the
        # old and new price and require an acknowledgement before payment. The
        # baseline is this quote's own last sent total when it is being re-sent,
        # otherwise the total of the previous quote the client already saw.
        already_sent_to_client = (
            latest_response.client_quote_status == "sent"
            and latest_response.sent_to_client_at is not None
        )
        if already_sent_to_client:
            previous_client_total = latest_response.total
        else:
            previous_sent_quote = (
                quote_request.quotes.filter(client_quote_status="sent")
                .exclude(pk=latest_response.pk)
                .order_by("-sent_to_client_at", "-id")
                .first()
            )
            previous_client_total = previous_sent_quote.total if previous_sent_quote is not None else None

        chosen_speed = None
        speed_options = []
        speed_options_markup_ratio = None
        speed_options_fixed_margin = Decimal("0")
        production_cost_inputs = (
            request.data.get("production_cost_inputs")
            or request_snapshot.get("production_cost_inputs")
            or dict(latest_response.response_snapshot or {}).get("production_cost_inputs")
        )
        quantity_pricing_snapshot = None
        if isinstance(production_cost_inputs, dict):
            gross_margin_type = "quantity_tier"
            try:
                canonical_pricing = calculate_client_price_with_waste_setup_and_quantity_tier(production_cost_inputs)
            except Exception as exc:
                return Response({"detail": str(exc)}, status=400)
            base_price = Decimal(str(canonical_pricing["production_cost"]))
            broker_client_price = Decimal(str(canonical_pricing["final_client_price"]))
            # LAW 18/22: the chosen speed enlarges the production amount before the
            # split runs, so the surcharge passes through fee logic and the waiver.
            speed_option, speed_options, speed_error = _resolve_partner_speed_option(
                quote_request=quote_request, base_price=base_price, request=request,
                shop=latest_response.shop,
            )
            if speed_error is not None:
                return speed_error
            speed_options_markup_ratio = (broker_client_price / base_price) if base_price > 0 else Decimal("1")
            if speed_option is not None:
                markup_ratio = speed_options_markup_ratio
                base_price = Decimal(str(speed_option["production_total"]))
                broker_client_price = (base_price * markup_ratio).quantize(Decimal("0.01"))
                chosen_speed = apply_speed_selection(quote_request=quote_request, option=speed_option)
            try:
                financial_split = calculate_financial_split(
                    production_cost=base_price,
                    broker_client_price=broker_client_price,
                    fee_waived=fee_waived,
                )
            except ValidationError as exc:
                # Audit #6: policy cap / margin floor is a client error, not a 500.
                return Response({"detail": exc.messages[0] if exc.messages else str(exc)}, status=400)
            quantity_pricing_snapshot = {
                "raw_sheets": canonical_pricing["raw_sheets"],
                "fixed_waste_sheets": canonical_pricing["fixed_waste_sheets"],
                "variable_waste_sheets": canonical_pricing["variable_waste_sheets"],
                "billable_sheets": canonical_pricing["billable_sheets"],
                "setup_cost": str(canonical_pricing["setup_cost"]),
                "production_cost": str(canonical_pricing["production_cost"]),
                "volume_multiplier": str(canonical_pricing["volume_multiplier"]),
                "minimum_order_floor": str(canonical_pricing["minimum_order_floor"]),
                "final_client_price": str(canonical_pricing["final_client_price"]),
            }
        else:
            gross_margin_type = str(request.data.get("broker_margin_type") or "percent").strip().lower()
            explicit_margin = request.data.get("broker_margin_value") not in (None, "")
            existing_split = getattr(latest_response, "financial_split", None)
            base_price = Decimal(str(existing_split.production_cost if existing_split is not None else latest_response.total))
            # Re-sending an already surcharged quote must not stack the speed uplift
            # (and the percent margin must stay anchored to the standard base).
            # Only a quote that already went out carries the uplift. A newly prepared
            # price is at standard speed, whatever speed the previous quote had.
            previous_multiplier = (
                Decimal(str(quote_request.speed_multiplier or "1.00"))
                if quote_request.speed_tier and already_sent_to_client
                else Decimal("1.00")
            )
            if previous_multiplier > 0 and previous_multiplier != Decimal("1.00"):
                base_price = (base_price / previous_multiplier).quantize(Decimal("0.01"))

            if not explicit_margin and existing_split is not None:
                # The manager already prepared this price. Sending it to the
                # client must keep that exact margin: defaulting to 75% here
                # silently rewrote a 100% quote back to 75% at send time.
                # The margin was enlarged with the production cost, so it goes back too.
                gross_margin_amount = (
                    Decimal(str(existing_split.gross_margin or "0")) / max(previous_multiplier, Decimal("1.00"))
                ).quantize(Decimal("0.01"))
            elif gross_margin_type == "fixed":
                try:
                    validate_partner_markup_amount(
                        base_price=base_price,
                        markup_amount=Decimal(str(request.data.get("broker_margin_value") or "0")),
                    )
                except ValueError as exc:
                    return Response({"detail": str(exc)}, status=400)
                gross_margin_amount = Decimal(str(request.data.get("broker_margin_value") or "0")).quantize(Decimal("0.01"))
            else:
                rate = Decimal(str(request.data.get("broker_margin_value") or "75.00")).quantize(Decimal("0.01"))
                try:
                    validate_partner_markup_amount(
                        base_price=base_price,
                        markup_amount=(base_price * rate / Decimal("100")).quantize(Decimal("0.01")),
                    )
                except ValueError as exc:
                    return Response({"detail": str(exc)}, status=400)
                gross_margin_amount = (base_price * rate / Decimal("100")).quantize(Decimal("0.01"))

            speed_option, speed_options, speed_error = _resolve_partner_speed_option(
                quote_request=quote_request, base_price=base_price, request=request,
                shop=latest_response.shop,
            )
            if speed_error is not None:
                return speed_error
            if gross_margin_type == "fixed":
                speed_options_fixed_margin = gross_margin_amount
            else:
                speed_options_markup_ratio = (
                    gross_margin_amount / base_price if base_price > 0 else Decimal("0")
                )
            if speed_option is not None:
                if gross_margin_type != "fixed":
                    margin_ratio = speed_options_markup_ratio or Decimal("0")
                    base_price = Decimal(str(speed_option["production_total"]))
                    gross_margin_amount = (base_price * margin_ratio).quantize(Decimal("0.01"))
                else:
                    base_price = Decimal(str(speed_option["production_total"]))
                chosen_speed = apply_speed_selection(quote_request=quote_request, option=speed_option)
            try:
                financial_split = calculate_financial_split(
                    production_cost=base_price,
                    broker_client_price=base_price + gross_margin_amount,
                    fee_waived=fee_waived,
                )
            except ValidationError as exc:
                # Audit #6: policy cap / margin floor is a client error, not a 500.
                return Response({"detail": exc.messages[0] if exc.messages else str(exc)}, status=400)
        # A price prepared for another quantity changes the order when it is sent, not
        # before: until then the client can still accept the earlier offer as it stood.
        # Every check that can refuse this send, and the lookup of the old price, comes first.
        revised_quantity = _dashboard_int((latest_response.response_snapshot or {}).get("revised_quantity"))
        if revised_quantity:
            apply_revised_quantity(
                quote_request=quote_request,
                quote=latest_response,
                request_snapshot=request_snapshot,
                quantity=revised_quantity,
            )
        if speed_option is None and quote_request.speed_tier:
            # Sent without a speed means standard. Without this the request keeps the
            # tier of an earlier quote: a due date and an uplift nobody is paying for.
            standard_option = select_speed_option(options=speed_options, tier_key="standard")
            if standard_option is not None:
                apply_speed_selection(quote_request=quote_request, option=standard_option)
        speed_offer_rows = build_speed_offer_rows(
            options=speed_options,
            gross_margin_type=gross_margin_type,
            gross_margin_amount=speed_options_fixed_margin,
            markup_ratio=speed_options_markup_ratio,
            fee_waived=fee_waived,
            policy=financial_split.policy,
        )
        client_send_key = _partner_quote_send_key(
            production_cost_inputs=production_cost_inputs,
            financial_split=financial_split,
            gross_margin_type=gross_margin_type,
            gross_margin_value=request.data.get("broker_margin_value"),
            note=request.data.get("note"),
            speed_tier=str(request.data.get("speed_tier") or ""),
        )
        stored_snapshot = dict(latest_response.response_snapshot or {})
        if (
            latest_response.sent_to_client_at is not None
            and latest_response.client_quote_status == "sent"
            and stored_snapshot.get("client_send_key") == client_send_key
        ):
            return Response(
                {
                    "quote_request_id": quote_request.id,
                    "quote_id": latest_response.id,
                    "pricing": stored_snapshot.get("customer_pricing") or {},
                    "offline_client": is_offline_quote,
                    "claim_token": request_snapshot.get("offline_claim_token") if is_offline_quote else None,
                    "client_invite_token": _pending_client_invite_token(request_snapshot) if is_offline_quote else None,
                    "payment": None,
                    "already_sent": True,
                }
            )

        gross_margin_percent = ((financial_split["gross_margin"] / base_price) * Decimal("100")).quantize(Decimal("0.01")) if base_price > 0 else Decimal("0.00")

        response_snapshot = dict(latest_response.response_snapshot or {})
        internal_pricing_snapshot = {
            "production_cost": str(financial_split["production_cost"]),
            "gross_margin_type": gross_margin_type,
            "gross_margin_percent": str(gross_margin_percent),
            "gross_margin": str(financial_split["gross_margin"]),
            "broker_margin_amount": str(financial_split["gross_margin"]),
            "printer_side_fee": str(financial_split["printer_side_fee"]),
            "broker_margin_fee": str(financial_split["broker_margin_fee"]),
            "printy_fee": str(financial_split["printy_fee"]),
            "shop_payout": str(financial_split["shop_payout"]),
            "broker_payout": str(financial_split["broker_payout"]),
            "final_client_price": str(financial_split["client_total"]),
        }
        response_snapshot["internal_pricing_snapshot"] = internal_pricing_snapshot
        response_snapshot["client_send_key"] = client_send_key
        if chosen_speed is not None:
            # LAW 20/21: the buyer sees the chosen speed and an honest estimate.
            response_snapshot["speed"] = chosen_speed
            internal_pricing_snapshot["speed_tier"] = chosen_speed["tier"]["key"]
            internal_pricing_snapshot["speed_multiplier"] = chosen_speed["multiplier"]
            internal_pricing_snapshot["production_uplift"] = chosen_speed["uplift"]
        if speed_offer_rows:
            response_snapshot["speed_options"] = speed_offer_rows
        buyer_speed_options = buyer_speed_options_from_snapshot(
            {"speed_options": speed_offer_rows}
        ) if speed_offer_rows else []
        customer_pricing = {
            "currency": response_snapshot.get("currency") or "KES",
            "final_client_price": str(financial_split["client_total"]),
            "estimated_total": str(financial_split["client_total"]),
            "gross_margin_type": gross_margin_type,
        }
        if chosen_speed is not None:
            customer_pricing.update(
                {
                    "speed_tier": chosen_speed["tier"]["key"],
                    "speed_label": chosen_speed["tier"]["label"],
                    "surcharge_percent": chosen_speed["surcharge_percent"],
                    "production_uplift": chosen_speed["uplift"],
                    "ready_by": chosen_speed["ready_by"],
                    "ready_label": chosen_speed["ready_label"],
                    "is_estimate": True,
                }
            )
        if buyer_speed_options:
            customer_pricing["speed_options"] = buyer_speed_options
        response_snapshot["customer_pricing"] = customer_pricing
        if quantity_pricing_snapshot:
            response_snapshot["quantity_pricing_snapshot"] = quantity_pricing_snapshot
        response_snapshot["pricing"] = {**dict(response_snapshot.get("pricing") or {}), "grand_total": str(financial_split["client_total"])}
        response_snapshot["totals"] = {**dict(response_snapshot.get("totals") or {}), "grand_total": str(financial_split["client_total"])}
        service_emitted = latest_response.status == Quote.PENDING
        if latest_response.status == Quote.PENDING:
            latest_response = update_quote_response(
                response=latest_response,
                status=Quote.SENT,
                response_snapshot=response_snapshot,
                total=financial_split["client_total"],
                note=str(request.data.get("note") or latest_response.note or "Partner quote prepared in Printy."),
            )
        else:
            latest_response.response_snapshot = response_snapshot
            latest_response.sent_at = latest_response.sent_at or timezone.now()
        # The split is written below from financial_split; keep the quote's own
        # total in lockstep so the accepted amount the client is charged cannot
        # drift from what was just displayed. The `else` branch used to omit this,
        # leaving `total` at the base estimate while the split held the adjusted
        # price.
        latest_response.total = financial_split["client_total"]
        latest_response.expires_at = calculate_quote_expiry(sent_at=latest_response.sent_at)
        latest_response.sent_to_client_at = timezone.now()
        latest_response.sent_to_client_by = request.user
        latest_response.client_quote_status = "sent"
        latest_response.save(
            update_fields=[
                "response_snapshot",
                "total",
                "sent_at",
                "expires_at",
                "sent_to_client_at",
                "sent_to_client_by",
                "client_quote_status",
                "updated_at",
            ]
        )
        create_quote_financial_split(
            quote=latest_response,
            production_cost=financial_split["production_cost"],
            broker_client_price=financial_split["broker_client_price"],
            policy=financial_split["policy"],
            fee_waived=fee_waived,
        )

        request_snapshot["customer_pricing"] = response_snapshot["customer_pricing"]
        quote_request.request_snapshot = request_snapshot
        update_fields = ["request_snapshot", "updated_at"]
        if quote_request.status == QuoteRequest.DRAFT:
            quote_request.status = QuoteRequest.QUOTED
            update_fields.append("status")
        quote_request.save(update_fields=update_fields)
        # Law 55: sending the quote timestamps the first manager response.
        from jobs.manager_assignments import mark_manager_responded_for_quote_request
        from jobs.models import JobManagerAssignment

        mark_manager_responded_for_quote_request(
            quote_request,
            request.user,
            status=JobManagerAssignment.Status.QUOTED,
        )
        # LAW 2.3: the revised total must be acknowledged by the buyer before
        # payment can start. This is the same flag the override path sets.
        from quotes.overrides import flag_buyer_price_updated

        flag_buyer_price_updated(
            quote_request=quote_request,
            old_total=previous_client_total,
            new_total=financial_split["client_total"],
            actor=request.user,
        )
        client_recipient = quote_request.on_behalf_of or quote_request.created_by
        manager_name = (
            getattr(getattr(quote_request, "assigned_manager", None), "name", "")
            or getattr(request.user, "name", "")
            or "Printy"
        )
        from jobs.order_events import record_order_event

        record_order_event(
            event_type="quote_sent",
            actor=request.user,
            actor_role="manager",
            quote_request=quote_request,
            quote=latest_response,
            recipient_users=[client_recipient] if client_recipient else [],
            payload={
                "quote_id": latest_response.id,
                "total": str(latest_response.total),
                "expires_at": latest_response.expires_at.isoformat() if latest_response.expires_at else None,
            },
        )
        if not service_emitted:
            from notifications.fanout import emit_event

            emit_event(
                "quote_revised",
                quote_request=quote_request,
                actor=request.user,
                extra={
                    "quote_id": latest_response.id,
                    "cycle": f"quote:{latest_response.id}:{latest_response.status}:{latest_response.updated_at.isoformat() if latest_response.updated_at else ''}",
                },
            )
        payment_payload = None
        artwork_payment_block = None
        if is_offline_quote:
            from quotes.artwork_review import payment_block_reason

            artwork_payment_block = payment_block_reason(quote_request)
            payment_phone = str(request.data.get("phone_number") or pending_client.get("phone") or quote_request.customer_phone or "").strip()
            if payment_phone and not artwork_payment_block:
                try:
                    payment_phone = normalize_mpesa_phone(payment_phone)
                    payment = create_payment_for_quote(
                        quote=latest_response,
                        payer=None,
                        method=Payment.METHOD_MPESA,
                        payer_phone=payment_phone,
                    )
                    stk_request = initiate_stk_push(payment=payment, phone_number=payment_phone)
                except ValidationError as exc:
                    return Response({"detail": str(exc)}, status=400)
                except ValueError as exc:
                    return Response({"detail": str(exc)}, status=502)
                payment.refresh_from_db()
                # LAW 37-41: Printy pushes the STK itself; the response only
                # echoes the phone when this manager supplied/captured it on
                # this request (or a manager-created pending client). A phone
                # merely stored on a client-created request stays server-side.
                _manager_supplied_phone = bool(
                    str(request.data.get("phone_number") or request.data.get("client_phone") or "").strip()
                ) or (
                    bool(pending_client.get("phone"))
                    and quote_request.created_by_manager_id == request.user.id
                ) or (
                    bool(pending_client.get("phone"))
                    and quote_request.created_by_id == request.user.id
                    and quote_request.on_behalf_of_id is None
                )
                payment_payload = {
                    "id": payment.id,
                    "status": payment.status,
                    "amount": str(payment.amount),
                    "currency": payment.currency,
                    "method": payment.method,
                    "payer_phone": payment.payer_phone if _manager_supplied_phone else "",
                    # The manager sending the quote is not the payer: no Daraja
                    # identifiers here (audit #1).
                    "stk_request_id": stk_request.id,
                    "stk_status": stk_request.status,
                }

        return Response(
            {
                "quote_request_id": quote_request.id,
                "artwork_payment_block_reason": artwork_payment_block,
                "quote_id": latest_response.id,
                "pricing": response_snapshot["customer_pricing"],
                "speed": chosen_speed,
                "offline_client": is_offline_quote,
                "claim_token": request_snapshot.get("offline_claim_token") if is_offline_quote else None,
                "client_invite_token": _pending_client_invite_token(request_snapshot) if is_offline_quote else None,
                "payment": payment_payload,
            }
        )


class PartnerQuoteAttachClientView(BaseRoleDetailView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get_queryset(self, request):
        return QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "on_behalf_of", "assigned_manager").distinct()

    @transaction.atomic
    def patch(self, request, pk):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        if quote_request.status != "draft":
            return Response({"detail": "Only draft partner quotes can attach a client."}, status=400)
        serializer = PartnerQuoteAttachClientSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            payload = _resolve_or_create_partner_client(
                partner_user=request.user,
                client_user=serializer.validated_data.get("client_user"),
                client_name=serializer.validated_data.get("client_name", ""),
                client_email=serializer.validated_data.get("client_email", ""),
                client_phone=serializer.validated_data.get("client_phone", ""),
                client_company=serializer.validated_data.get("client_company", ""),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)

        request_snapshot = dict(quote_request.request_snapshot or {})
        request_snapshot["pending_client"] = {
            "client_user_id": payload["client_id"],
            "name": payload["name"],
            "email": payload["email"],
            "phone": payload["phone"],
            "company": payload["company"],
        }
        request_details = dict(request_snapshot.get("request_details") or {})
        request_details.update(
            {
                "customer_name": payload["name"],
                "customer_email": payload["email"],
                "customer_phone": payload["phone"],
                "client_company": payload["company"],
            }
        )
        request_snapshot["request_details"] = request_details
        quote_request.customer_name = payload["name"] or quote_request.customer_name
        quote_request.customer_email = payload["email"] or quote_request.customer_email
        quote_request.customer_phone = payload["phone"] or quote_request.customer_phone
        if payload.get("client_id") and quote_request.on_behalf_of_id is None:
            # Associating a client with a draft quote is a link, not consent or
            # acceptance: the quote keeps its current status.
            quote_request.on_behalf_of_id = payload["client_id"]
        quote_request.request_snapshot = request_snapshot
        quote_request.save(
            update_fields=[
                "customer_name",
                "customer_email",
                "customer_phone",
                "on_behalf_of",
                "request_snapshot",
                "updated_at",
            ]
        )
        # LAW 37-41: selecting an existing client by id does not unlock their
        # contact details; only values supplied here or escrow/origin do.
        projected = _project_resolved_client_payload(
            payload,
            manager=request.user,
            supplied_name=serializer.validated_data.get("client_name", ""),
            supplied_email=serializer.validated_data.get("client_email", ""),
            supplied_phone=serializer.validated_data.get("client_phone", ""),
        )
        return Response(
            {
                "quote_request_id": quote_request.id,
                "client_id": payload["client_id"],
                "client_name": projected["name"],
                "client_email": projected["email"],
                "client_phone": projected["phone"],
                "client_company": payload["company"],
                "status": payload.get("status", ""),
                "claim_url": payload.get("claim_url"),
                "claim_token": payload.get("claim_token"),
            }
        )


def _quote_prepare_quantity(quote_request: QuoteRequest, pricing_snapshot: dict) -> int:
    """Quantity the prepared quote is priced per piece against."""
    for entry in pricing_snapshot.get("selected_shops") or []:
        if not isinstance(entry, dict):
            continue
        preview = entry.get("preview") if isinstance(entry.get("preview"), dict) else {}
        quantity = preview.get("quantity") or entry.get("quantity")
        if quantity:
            try:
                return int(quantity)
            except (TypeError, ValueError):
                pass
    # Fall back to the request's own spec rather than guessing.
    snapshot = quote_request.request_snapshot if isinstance(quote_request.request_snapshot, dict) else {}
    calculator = snapshot.get("calculator_inputs") if isinstance(snapshot.get("calculator_inputs"), dict) else {}
    request_details = snapshot.get("request_details") if isinstance(snapshot.get("request_details"), dict) else {}
    return int(_dashboard_int(calculator.get("quantity") or request_details.get("quantity") or snapshot.get("quantity")) or 0)


def _manager_quote_fields(*, preview: dict, quote_request: QuoteRequest, pricing_snapshot: dict, markup_pct) -> dict[str, str | None]:
    """The manager-only money view of a prepared quote (item 4).

    ``printer_total`` is what the printer charges, ``manager_total_to_client`` is
    the manager's client price, and ``per_piece`` divides that by the quantity.
    These keys are never sent to a buyer or printer payload.
    """
    from decimal import ROUND_HALF_UP
    from quotes.guardrails import _money as _quote_money

    printer_total = Decimal(str(preview.get("production_estimate") or "0"))
    markup_amount = Decimal(str(preview.get("gross_margin") or "0"))
    client_total = Decimal(str(preview.get("client_price") or "0"))
    printy_fee = Decimal(str(preview.get("printy_fee") or "0"))
    quantity = _quote_prepare_quantity(quote_request, pricing_snapshot)
    per_piece = (
        (client_total / Decimal(quantity)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if quantity
        else None
    )
    return {
        "printer_total": str(_quote_money(printer_total)),
        "markup_pct": str(Decimal(str(markup_pct or "0")).quantize(Decimal("0.01"))),
        "markup_amount": str(_quote_money(markup_amount)),
        "printy_fee": str(_quote_money(printy_fee)),
        "manager_total_to_client": str(_quote_money(client_total)),
        # What the printer and the manager are paid. With the Printy fee these
        # add up to the client price.
        "printer_payout": str(_quote_money(preview.get("printer_payout") or printer_total)),
        "manager_payout": str(_quote_money(preview.get("broker_payout") or "0")),
        "per_piece": str(per_piece) if per_piece is not None else None,
    }


def _partner_manager_can_manage_quote_request(user, quote_request) -> bool:
    """Managers may manage assigned, own, manager-created or brokered requests.

    Legacy partner-built requests can have ``assigned_manager`` unset while
    ``created_by``/``created_by_manager`` identify the manager. The list/detail
    views already admit those requests, so the prep endpoints must agree.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return True
    return bool(
        quote_request.assigned_manager_id == user.id
        or quote_request.created_by_id == user.id
        or getattr(quote_request, "created_by_manager_id", None) == user.id
        or quote_request.managed_jobs.filter(broker=user).exists()
    )


class PartnerAssignedRequestQuoteCreateView(ManagerCapablePartnerQuoteView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get_queryset(self, request):
        return QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "on_behalf_of", "assigned_manager").distinct()

    def post(self, request, pk):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        if not _partner_manager_can_manage_quote_request(request.user, quote_request):
            raise PermissionDenied("You cannot respond to this quote request.")
        serializer = PartnerAssignedQuoteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            payload = respond_to_assigned_quote_request(
                partner_user=request.user,
                quote_request=quote_request,
                shop=serializer.validated_data["shop"],
                pricing_snapshot=serializer.validated_data["pricing_snapshot"],
                partner_markup=serializer.validated_data["partner_markup"],
                note=str(request.data.get("note") or "").strip(),
                quantity=serializer.validated_data.get("quantity"),
            )
        except ValueError as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc
        role = projection_role_for_request(request)
        preview = payload["preview"]
        response_body = {
            "role": "partner",
            "quote_request_id": payload["quote_request"].id,
            "quote": QuoteResponseReadSerializer(payload["quote"], context={"request": request}).data,
            # Law 1.3: partner economics are manager-only. A buyer/printer active
            # role never receives printy_fee, markup or the printer total.
            "partner_preview": (
                preview
                if role == ROLE_MANAGER
                else scrub_response_for_role(preview, role)
            ),
        }
        if role == ROLE_MANAGER:
            manager_fields = _manager_quote_fields(
                preview=preview,
                quote_request=payload["quote_request"],
                pricing_snapshot=serializer.validated_data["pricing_snapshot"],
                markup_pct=serializer.validated_data["markup_pct"],
            )
            response_body.update(manager_fields)
            response_body["manager_pricing"] = manager_fields
        return Response(scrub_response_for_role(response_body, role), status=201)


class PartnerAssignedRequestShopOptionsView(ManagerCapablePartnerQuoteView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def has_dashboard_access(self, user) -> bool:
        return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False) or super().has_dashboard_access(user))

    def get_queryset(self, request):
        if getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False):
            return QuoteRequest.objects.select_related("shop", "on_behalf_of", "assigned_manager").distinct()
        return QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user) | Q(created_by_manager=request.user) | Q(managed_jobs__broker=request.user)
        ).select_related("shop", "on_behalf_of", "assigned_manager").distinct()

    def post(self, request, pk):
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        if not _partner_manager_can_manage_quote_request(request.user, quote_request):
            raise PermissionDenied("You cannot access production options for this quote request.")
        serializer = PartnerAssignedRequestShopOptionsSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        payload = build_partner_production_matches(
            self._assigned_request_match_payload(quote_request, serializer.validated_data)
        )
        return Response(PartnerProductionMatchResponseSerializer(payload).data)


class ManagerQuoteRequestPrefillView(PartnerAssignedRequestShopOptionsView):
    def get(self, request, pk):
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        if not _partner_manager_can_manage_quote_request(request.user, quote_request):
            raise PermissionDenied("You cannot access this quote request.")
        payload = self._assigned_request_match_payload(quote_request)
        size = _dashboard_size(payload)
        lamination = payload.get("lamination")
        finishing = []
        if lamination and not is_empty_finishing(lamination):
            finishing.append({"type": "lamination", "slug": normalize_finishing_slug(lamination), "sides": "both"})
        return Response(
            {
                "quote_request_id": quote_request.id,
                "product_type": payload.get("product_type"),
                "product_variant": payload.get("product_subtype") or "standard",
                "quantity": _dashboard_int(payload.get("quantity")),
                "size": size,
                "paper": {
                    "gsm": _dashboard_int(payload.get("requested_gsm")),
                    "type": payload.get("requested_paper_category") or payload.get("paper_stock") or "",
                    "tier": payload.get("paper_tier") or "",
                },
                "print": {
                    "sides": _dashboard_sides(payload.get("print_sides")),
                    "color_mode": _dashboard_color_mode(payload.get("color_mode")),
                },
                "finishing": finishing,
                "turnaround": payload.get("urgency_type") or "standard",
                "client_notes": quote_request.notes or self._request_snapshot(quote_request).get("custom_brief") or "",
                "uploaded_artwork_url": self._request_snapshot_root(quote_request).get("uploaded_artwork_url") or "",
                "builder_payload": payload,
            }
        )


class ManagerQuoteRequestPricingPreviewView(PartnerAssignedRequestShopOptionsView):
    def post(self, request, pk):
        quote_request = get_object_or_404(self.get_queryset(request), pk=pk)
        if not _partner_manager_can_manage_quote_request(request.user, quote_request):
            raise PermissionDenied("You cannot access production pricing for this quote request.")
        specs = request.data.get("specs") if isinstance(request.data.get("specs"), dict) else {}
        payload = self._assigned_request_match_payload(quote_request, specs)
        response = build_partner_production_matches(payload)
        rows = response.get("results") or []
        selected_shop_id = _dashboard_int(request.data.get("shop_id"))
        selected = None
        if selected_shop_id:
            selected = next((row for row in rows if row.get("shop_id") == selected_shop_id), None)
        selected = selected or next((row for row in rows if row.get("price_status") == "priced"), None)

        manager_breakdown = None
        if selected and selected.get("preview_snapshot"):
            production = production_breakdown_from_preview(selected["preview_snapshot"])
            production_cost = Decimal(production["production_cost"])
            markup_pct = Decimal(str(request.data.get("markup_pct") or "75")).quantize(Decimal("0.01"))
            markup_amount = (production_cost * markup_pct / Decimal("100")).quantize(Decimal("0.01"))
            try:
                split = calculate_financial_split(
                    production_cost=production_cost,
                    broker_client_price=production_cost + markup_amount,
                    fee_waived=fee_waived_for_quote_request(quote_request),
                )
            except (ValueError, ValidationError) as exc:
                # Audit #6: below the margin floor / above the cap is a 400.
                messages = getattr(exc, "messages", None)
                return Response({"detail": messages[0] if messages else str(exc)}, status=400)
            # Item 4 — the margin panel never calculates on the client: the
            # printer's quote, markup, Printy fee, client total and per-piece
            # price all come back from this response.
            quantity = _dashboard_int(payload.get("quantity")) or _dashboard_int(specs.get("quantity"))
            per_piece = (
                (split["client_total"] / Decimal(quantity)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if quantity
                else None
            )
            manager_breakdown = {
                **production,
                "printer_total": str(production_cost),
                "markup_pct": str(markup_pct),
                "markup_amount": str(split["gross_margin"]),
                "broker_client_price": str(split["broker_client_price"]),
                "platform_fee": str(split["printy_fee"]),
                "printy_fee": str(split["printy_fee"]),
                # The frozen split is the authority for what each party is paid.
                # The preview must publish the manager payout and the printer-side
                # fee; subtracting only the Printy fee from gross margin overstates
                # the manager's earnings (QA N10).
                "broker_payout": str(split["broker_payout"]),
                "manager_payout": str(split["broker_payout"]),
                "printer_side_fee": str(split["printer_side_fee"]),
                "printer_payout": str(split["shop_payout"]),
                "client_total": str(split["client_total"]),
                "manager_total_to_client": str(split["client_total"]),
                "per_piece": str(per_piece) if per_piece is not None else None,
                # LAW: the manager's own client carries a 0% Printy fee. The flag is
                # the one the split above was calculated with.
                "fee_waived": bool(split.get("fee_waived", False)),
            }

        eligible_shops = []
        for row in rows:
            item = {
                "id": row.get("shop_id"),
                "shop_id": row.get("shop_id"),
                "name": row.get("name") or row.get("shop_name") or row.get("shop_display_name"),
                "location": row.get("shop_location"),
                "eligible": row.get("price_status") == "priced",
                "production_cost": row.get("production_cost"),
                "printer_quoted_price": row.get("printer_quoted_price"),
                "printer_quoted_price_per_piece": row.get("printer_quoted_price_per_piece"),
                "ineligible_reason": "" if row.get("price_status") == "priced" else row.get("reason"),
            }
            preview = row.get("preview_snapshot")
            if preview:
                item.update(production_breakdown_from_preview(preview))
            if row.get("cost_lines"):
                item["cost_lines"] = row.get("cost_lines")
            eligible_shops.append(item)

        return Response(
            {
                "quote_request_id": quote_request.id,
                "selected_shop_id": selected.get("shop_id") if selected else None,
                "breakdown": manager_breakdown,
                "eligible_shops": eligible_shops,
                "missing_fields": response.get("missing_fields") or [],
            }
        )


class PrintShopJobBreakdownView(BaseRoleDetailView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get_queryset(self, request):
        return (
            ManagedJob.objects.filter(_production_shop_filter(request.user))
            .select_related("assigned_shop", "source_quote", "source_quote__shop", "source_quote_request")
            .distinct()
        )

    def get(self, request, job_id):
        job = get_object_or_404(self.get_queryset(request), pk=job_id)
        shop = job.assigned_shop or getattr(getattr(job, "source_quote", None), "shop", None)
        if shop is None or getattr(shop, "owner_id", None) != request.user.id:
            raise PermissionDenied("Not authorized to view this job.")
        if job.source_quote_request_id:
            payload = self._assigned_request_match_payload(job.source_quote_request)
        else:
            payload = job.operational_snapshot if isinstance(job.operational_snapshot, dict) else {}
        payload["shop_id"] = shop.id
        response = build_partner_production_matches(payload)
        row = next((item for item in response.get("results") or [] if item.get("shop_id") == shop.id), None)
        eligible = bool(row and row.get("price_status") == "priced")
        preview = row.get("preview_snapshot") if row else None
        production = production_breakdown_from_preview(preview or {})
        size = _dashboard_size(payload)
        lamination = payload.get("lamination")
        finishing = []
        if lamination and not is_empty_finishing(lamination):
            finishing.append({"type": "lamination", "slug": normalize_finishing_slug(lamination), "sides": "both"})
        return Response(
            {
                "job_id": job.id,
                "specs": {
                    "product_type": payload.get("product_type"),
                    "quantity": _dashboard_int(payload.get("quantity")),
                    "size": size,
                    "paper": {
                        "gsm": _dashboard_int(payload.get("requested_gsm")),
                        "type": payload.get("requested_paper_category") or payload.get("paper_stock") or "",
                    },
                    "print": {
                        "sides": _dashboard_sides(payload.get("print_sides")),
                        "color_mode": _dashboard_color_mode(payload.get("color_mode")),
                    },
                    "finishing": finishing,
                    "turnaround": payload.get("urgency_type") or "standard",
                },
                "imposition": {
                    "pieces_per_sheet": production.get("pieces_per_sheet"),
                    "sheets_needed": production.get("sheets_needed"),
                },
                "eligibility": {
                    "eligible": eligible,
                    "missing_capabilities": [] if eligible else ((row or {}).get("missing_requirements") or ["pricing"]),
                },
                "breakdown": {
                    "line_items": production.get("line_items") or [],
                    "production_cost": production.get("production_cost"),
                },
            }
        )


class PartnerJobListDetailView(BaseRoleDetailView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get_queryset(self, request):
        return ManagedJob.objects.filter(_partner_managed_job_filter(request.user)).select_related("client", "assigned_shop", "source_quote", "source_quote_request").prefetch_related("assignments", "job_files", "job_events").order_by("-updated_at", "-created_at")

    def get(self, request, pk=None):
        if pk is not None:
            # 404 (not 500) when the job is not this manager's: a wrong-manager
            # probe must not surface a traceback or confirm existence loudly.
            job = get_object_or_404(self.get_queryset(request), pk=pk)
            artwork_state = managed_job_artwork_state(managed_job=job)
            if artwork_state["artwork_missing"] and not artwork_state["artwork_reminder_sent"]:
                notify_missing_artwork(managed_job=job, actor=request.user, source="manager_requested_artwork")
                job.refresh_from_db()
            return Response(
                {
                    "role": "partner",
                    "job": self._job_row(job, role=CANONICAL_PARTNER_ROLE, viewer_read_at=mark_read(viewer=request.user, item_type=READ_STATE_JOB, item_id=job.id)),
                    "settlement": get_financial_split_for_job(job),
                    "canonical": build_job_projection(job, ROLE_MANAGER),
                }
            )
        rows = [self._job_row(job, role=CANONICAL_PARTNER_ROLE) for job in self.get_queryset(request)]
        read_states = read_map(viewer=request.user, item_type=READ_STATE_JOB, item_ids=[row["id"] for row in rows])
        for row in rows:
            row.update(read_fields(read_states.get(row["id"])))
        return Response({"role": "partner", "results": order_jobs(rows)})


class ManagerJobOverrideSerializer(serializers.Serializer):
    field = serializers.CharField(max_length=40)
    new_value = serializers.JSONField()
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500)

    def validate_field(self, value):
        from quotes.overrides import VALID_OVERRIDE_FIELDS

        if value not in VALID_OVERRIDE_FIELDS:
            raise serializers.ValidationError("Unknown override field.")
        return value


class ManagerJobOverrideView(BaseRoleDetailView):
    """Manager adjusts spoilage/paper/markup/sheet count on a job (law 2.1-2.3).

    ``persist=False`` previews the buyer-facing price impact without saving;
    ``persist=True`` records the override and returns the updated projections.
    """

    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)
    persist = False

    def get_queryset(self, request):
        return (
            ManagedJob.objects.filter(partner_managed_job_filter(request.user))
            .select_related("source_quote", "source_quote_request", "assigned_shop")
            .distinct()
        )

    def post(self, request, job_id):
        if self.persist:
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        job = get_object_or_404(self.get_queryset(request), pk=job_id)
        serializer = ManagerJobOverrideSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        field = serializer.validated_data["field"]
        new_value = serializer.validated_data["new_value"]
        quote_request = getattr(job, "source_quote_request", None)
        if quote_request is None:
            return Response({"detail": "This job has no source quote to adjust."}, status=400)

        if self.persist:
            from quotes.overrides import QuoteLockedError, record_override

            try:
                record_override(
                    quote_request=quote_request,
                    field=field,
                    new_value=new_value,
                    user=request.user,
                    reason=serializer.validated_data.get("reason") or "",
                )
            except QuoteLockedError as exc:
                return Response({"detail": str(exc)}, status=400)
            except ValidationError as exc:
                detail = exc.messages if hasattr(exc, "messages") else str(exc)
                return Response({"detail": detail}, status=400)
            quote_request.refresh_from_db()
            payload = current_job_override_state(job)
            payload["recorded"] = True
            payload["price_updated"] = bool(quote_request.price_updated)
            return Response(payload)

        payload = preview_job_override(job, field=field, new_value=serializer.validated_data["new_value"])
        payload["persisted"] = False
        return Response(payload)


class ManagerJobOverridePreviewView(ManagerJobOverrideView):
    persist = False


class ManagerJobOverrideCreateView(ManagerJobOverrideView):
    persist = True


class OfflineQuoteClaimView(BaseRoleDetailView):
    dashboard_role = "client"
    allowed_roles = (CANONICAL_CLIENT_ROLE,)

    @transaction.atomic
    def post(self, request):
        serializer = OfflineQuoteClaimSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["claim_token"].strip()
        quote_request = None
        for candidate in QuoteRequest.objects.select_for_update().filter(on_behalf_of__isnull=True).order_by("-created_at"):
            snapshot = candidate.request_snapshot if isinstance(candidate.request_snapshot, dict) else {}
            if snapshot.get("offline_claim_token") == token:
                quote_request = candidate
                break
        if quote_request is None:
            return Response({"detail": "Offline quote claim token was not found."}, status=404)

        request_snapshot = dict(quote_request.request_snapshot or {})
        pending_client = dict(request_snapshot.get("pending_client") or {})
        pending_client["client_user_id"] = request.user.id
        pending_client["offline_client"] = False
        pending_client["claimed_at"] = timezone.now().isoformat()
        pending_client["email"] = pending_client.get("email") or getattr(request.user, "email", "")
        pending_client["name"] = pending_client.get("name") or getattr(request.user, "name", "") or getattr(request.user, "email", "")
        request_snapshot["pending_client"] = pending_client
        request_snapshot["offline_claimed_by_user_id"] = request.user.id
        quote_request.on_behalf_of = request.user
        quote_request.customer_name = pending_client.get("name") or quote_request.customer_name
        quote_request.customer_email = pending_client.get("email") or quote_request.customer_email
        quote_request.request_snapshot = request_snapshot
        quote_request.save(update_fields=["on_behalf_of", "customer_name", "customer_email", "request_snapshot", "updated_at"])
        latest_response = quote_request.quotes.exclude(status=Quote.PENDING).order_by("-created_at", "-id").first()
        return Response(
            {
                "quote_request_id": quote_request.id,
                "quote_id": latest_response.id if latest_response else None,
                "claimed": True,
            }
        )


class PartnerClientLookupView(ManagerCapablePartnerQuoteView):
    """LAW 8/10 privacy: validate a phone without disclosing account existence.

    GET /api/dashboard/partner/clients/lookup/?phone=07... — the response is
    identical for every valid Kenyan number. It never carries email, name,
    account id, history, or an existence boolean. Creating/attaching a client
    stays idempotent: an existing client is reused, never duplicated or
    re-originated.
    """

    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get(self, request):
        from accounts.services.phone import normalize_phone

        raw_phone = str(request.query_params.get("phone") or "").strip()
        if not raw_phone:
            return Response(
                {"phone": "", "status": "invalid_phone", "is_client": False, "detail": "Send a phone number to check."},
                status=400,
            )
        try:
            normalized = normalize_phone(raw_phone)
        except Exception:
            return Response(
                {"phone": raw_phone, "status": "invalid_phone", "is_client": False, "detail": "That phone number is not valid."},
                status=400,
            )

        # LAW 8/10 privacy: identical for existing and unknown numbers. Never
        # return email, name, account id, history, or an existence boolean.
        # Creating/attaching a client is idempotent server-side: an existing
        # client is reused, never duplicated or re-originated.
        return Response({"phone": normalized, "status": "new_client", "is_client": False})


class PartnerClientListView(BaseRoleDetailView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def _client_rows_from_quote_history(self, request):
        rows_by_key: dict[tuple[object, str, str], dict[str, object]] = {}
        order: list[tuple[object, str, str]] = []
        quote_requests = QuoteRequest.objects.filter(created_by=request.user).select_related("on_behalf_of").order_by("-updated_at", "-created_at", "-id")[:100]
        for quote_request in quote_requests:
            snapshot = quote_request.request_snapshot if isinstance(quote_request.request_snapshot, dict) else {}
            pending_client = snapshot.get("pending_client") if isinstance(snapshot.get("pending_client"), dict) else {}
            raw_phone = _normalize_phone(pending_client.get("phone") or quote_request.customer_phone or "")
            raw_email = str(pending_client.get("email") or quote_request.customer_email or "").strip().lower()
            # LAW 37-41: manager-captured offline contacts stay visible to the
            # capturing manager; an existing account is visible only under
            # escrow/origin (law 38-39).
            visible = (
                True
                if quote_request.on_behalf_of_id is None
                else manager_can_see_client_identity(
                    request.user,
                    client_user=quote_request.on_behalf_of,
                    quote_request=quote_request,
                )
            )
            row = _partner_client_payload(
                client_user=quote_request.on_behalf_of,
                name=str(pending_client.get("name") or quote_request.customer_name or "").strip(),
                phone=raw_phone,
                email=raw_email,
                company=str(pending_client.get("company") or "").strip(),
                is_offline=quote_request.on_behalf_of_id is None,
                visible=visible,
            )
            if not (row.get("client_id") or row.get("phone") or row.get("email") or row.get("name")):
                continue
            key = (
                ("id", row.get("client_id")) if row.get("client_id") else
                ("contact", raw_phone, raw_email)
            )
            if key not in rows_by_key:
                rows_by_key[key] = row
                order.append(key)
            elif not visible:
                # LAW 37-41: if any linked request is still unpaid, the client
                # list row stays masked even when an older request was paid.
                rows_by_key[key] = row
        return [rows_by_key[key] for key in order]

    def _pending_invite_rows(self, request):
        from accounts.models import ClientInvite

        rows: list[dict[str, object]] = []
        invites = (
            ClientInvite.objects.filter(
                created_by=request.user,
                status=ClientInvite.Status.PENDING,
            )
            .order_by("-created_at")
            .distinct()
        )
        for invite in invites[:50]:
            if invite.is_expired:
                continue
            client_user = invite.client_user
            rows.append(
                _partner_client_payload(
                    client_user=client_user,
                    name=invite.name,
                    phone=invite.phone,
                    email=invite.email or "",
                    company=invite.company,
                    is_new=True,
                    is_offline=client_user is None,
                    status="invite_pending" if client_user is None else "linked",
                    invite=invite if client_user is None else None,
                    # LAW 39: invites this manager created are clients they
                    # added directly - visible to this manager (law 1-3).
                    visible=True,
                )
            )
        return rows

    def get(self, request):
        search = str(request.query_params.get("search") or request.query_params.get("q") or "").strip().lower()
        rows = self._pending_invite_rows(request)
        rows.extend(self._client_rows_from_quote_history(request))
        User = get_user_model()
        # Law 10.5: a manager sees only clients they onboarded or who have jobs
        # with them — never the whole client base.
        from clients.services.managed_clients import visible_client_user_ids

        visible_ids = visible_client_user_ids(request.user)
        user_queryset = User.objects.filter(role=User.Role.CLIENT, id__in=visible_ids)
        if search:
            user_queryset = user_queryset.filter(
                Q(name__icontains=search)
                | Q(email__icontains=search)
                | Q(username__icontains=search)
            )
        for user in user_queryset.order_by("name", "email", "id")[:25]:
            # LAW 37-41: first name only until escrow with this manager or
            # this manager is the client's origin (law 38-39).
            row = _partner_client_payload(
                client_user=user,
                visible=manager_can_see_client_identity(request.user, client_user=user),
            )
            if not any(existing.get("client_id") == row.get("client_id") for existing in rows):
                rows.append(row)
        if search:
            rows = [
                row for row in rows
                if search in " ".join(str(row.get(field) or "").lower() for field in ("name", "phone", "email", "company"))
            ]
        return Response({"role": "partner", "results": rows[:50]})

    @transaction.atomic
    def post(self, request):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        serializer = PartnerClientCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            payload = _resolve_or_create_partner_client(
                partner_user=request.user,
                client_name=serializer.validated_data.get("name", ""),
                client_email=serializer.validated_data.get("email", ""),
                client_phone=serializer.validated_data.get("phone", ""),
                client_company=serializer.validated_data.get("company", ""),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response(
            _project_resolved_client_payload(
                payload,
                manager=request.user,
                supplied_name=serializer.validated_data.get("name", ""),
                supplied_email=serializer.validated_data.get("email", ""),
                supplied_phone=serializer.validated_data.get("phone", ""),
            ),
            status=201,
        )

class PartnerProductionShopListView(BaseRoleDetailView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def has_dashboard_access(self, user) -> bool:
        # Audit #3b: the printer roster is for verified, active managers only.
        # Pending applicants and rejected managers keep the partner role but
        # must not see shop identities.
        from api.permissions import is_verified_active_manager

        return super().has_dashboard_access(user) and is_verified_active_manager(user)

    def get_queryset(self, request):
        queryset = (
            # Single source of truth for the D4 confirmation gate (see
            # services/production_matching.confirmed_printer_shop_queryset).
            confirmed_printer_shop_queryset()
            .filter(is_public=True)
            .filter(Q(supports_custom_requests=True) | Q(supports_catalog_requests=True))
            .filter(
                papers__is_active=True,
                machines__is_active=True,
                machines__printing_rates__is_active=True,
            )
            .select_related("owner")
        )
        search = str(request.query_params.get("search") or request.query_params.get("q") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search)
                | Q(slug__icontains=search)
                | Q(city__icontains=search)
                | Q(service_area__icontains=search)
            )
        location = str(request.query_params.get("location") or request.query_params.get("area") or "").strip()
        if location:
            queryset = queryset.filter(
                Q(city__icontains=location)
                | Q(state__icontains=location)
                | Q(country__icontains=location)
                | Q(service_area__icontains=location)
            )
        capability = str(request.query_params.get("capability") or request.query_params.get("request_type") or "").strip().lower()
        if capability in {"custom", "custom_requests"}:
            queryset = queryset.filter(supports_custom_requests=True)
        elif capability in {"catalog", "catalog_requests"}:
            queryset = queryset.filter(supports_catalog_requests=True)
        return queryset.order_by("name", "id")

    def get(self, request):
        results = []
        for shop in self.get_queryset(request):
            results.append(
                {
                    "id": shop.id,
                    "name": shop.name,
                    "slug": shop.slug,
                    "city": shop.city,
                    "service_area": shop.service_area,
                    "location": ", ".join(part for part in [shop.service_area, shop.city] if part),
                    "can_receive_requests": True,
                    "can_price_requests": True,
                    "supports_custom_requests": shop.supports_custom_requests,
                    "supports_catalog_requests": shop.supports_catalog_requests,
                    "pricing_source": "shop_rate_card",
                }
            )
        return Response({"role": "partner", "results": results})


class PartnerPaymentListView(BaseRoleDetailView):
    dashboard_role = "partner"
    allowed_roles = (CANONICAL_PARTNER_ROLE,)

    def get(self, request):
        return Response({"detail": "Job settlement splits are postponed for MVP."}, status=410)


class ProductionJobListDetailView(BaseRoleDetailView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get_queryset(self, request):
        return (
            ManagedJob.objects.filter(_production_shop_filter(request.user))
            .select_related("assigned_shop", "source_quote", "source_quote_request")
            .prefetch_related("assignments", "job_files", "job_events")
            .distinct()
            .order_by("-operational_priority_level", "-updated_at")
        )

    def get(self, request, pk=None):
        if pk is not None:
            # Audit #3b: another shop's job is a 404, not an unhandled 500.
            job = get_object_or_404(self.get_queryset(request), pk=pk)
            job_read_at = mark_read(viewer=request.user, item_type=READ_STATE_JOB, item_id=job.id)
            return Response(
                {
                    "role": "production",
                    "job": self._job_row(job, role=CANONICAL_PRODUCTION_ROLE, viewer_read_at=job_read_at),
                    "settlement": None,
                    **read_fields(job_read_at),
                }
            )
        rows = [self._job_row(job, role=CANONICAL_PRODUCTION_ROLE) for job in self.get_queryset(request)]
        read_states = read_map(viewer=request.user, item_type=READ_STATE_JOB, item_ids=[row["id"] for row in rows])
        for row in rows:
            row.update(read_fields(read_states.get(row["id"])))
        return Response({"role": "production", "results": order_jobs(rows)})


class ProductionPricingListView(BaseRoleDetailView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get(self, request):
        pricing_rows = PrintingRate.objects.filter(machine__shop__owner=request.user).select_related("machine__shop").order_by("machine__shop__name", "sheet_size")[:100]
        return Response(
            {
                "role": "production",
                "results": [
                    {
                        "id": row.id,
                        "shop_name": row.machine.shop.name,
                        "sheet_size": row.sheet_size,
                        "color_mode": row.color_mode,
                        "single_price": str(row.single_price),
                        "double_price": str(row.double_price) if row.double_price is not None else None,
                    }
                    for row in pricing_rows
                ],
            }
        )


class ProductionPaperStockListView(BaseRoleDetailView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get(self, request):
        papers = Paper.objects.filter(shop__owner=request.user).select_related("shop").order_by("shop__name", "paper_type")[:100]
        return Response(
            {
                "role": "production",
                "results": [
                    {
                        "id": paper.id,
                        "shop_name": paper.shop.name,
                        "paper_type": getattr(paper, "paper_type", ""),
                        "name": getattr(paper, "display_name", "") or getattr(paper, "name", ""),
                        "gsm": paper.gsm,
                        "sheet_size": paper.sheet_size,
                        "is_active": paper.is_active,
                    }
                    for paper in papers
                ],
            }
        )


class ProductionFinishingListView(BaseRoleDetailView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get(self, request):
        finishings = FinishingRate.objects.filter(shop__owner=request.user).select_related("shop").order_by("shop__name", "name")[:100]
        return Response(
            {
                "role": "production",
                "results": [
                    {
                        "id": item.id,
                        "shop_name": item.shop.name,
                        "name": item.name,
                        "unit": item.charge_unit,
                        "price": str(item.price),
                        "is_active": item.is_active,
                    }
                    for item in finishings
                ],
            }
        )


class ProductionPaymentListView(BaseRoleDetailView):
    dashboard_role = "production"
    allowed_roles = (CANONICAL_PRODUCTION_ROLE,)

    def get(self, request):
        jobs = ManagedJob.objects.filter(_production_shop_filter(request.user)).distinct()
        return Response(
            {
                "role": "production",
                "results": [
                    {
                        "managed_job_id": job.id,
                        "reference": job.managed_reference,
                        "job_reference": job.managed_reference,
                        "quote_request_reference": _quote_request_reference(getattr(job, "source_quote_request", None)),
                        "quote_reference": _quote_reference(getattr(job, "source_quote", None)),
                        "shop_payout": str(split["shop_payout"]) if split and split.get("shop_payout") is not None else None,
                        "status": job.payment_status,
                        "source": split.get("source") if split else None,
                    }
                    for job in jobs
                    for split in [get_financial_split_for_job(job)]
                ],
            }
        )



# DEPRECATED (Stage 1A): legacy per-role next-action list. New clients use the
# card envelope at managed-jobs/<pk>/card/.
class NeedsMyActionView(APIView):
    """Per-role list of jobs where the viewer currently has the ball (STEP 4)."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if not user or not getattr(user, "is_authenticated", False):
            return Response({"detail": "Authentication required."}, status=401)
        try:
            active_role = validate_active_role(user, get_request_active_role_raw(request))
        except ActiveRoleNotHeld as exc:
            return Response({"detail": str(exc)}, status=403)
        if active_role == "client":
            viewer_role = "buyer"
            queryset = ManagedJob.objects.filter(Q(client=user) | Q(created_by=user))
        elif active_role == "partner":
            viewer_role = "manager"
            queryset = ManagedJob.objects.filter(_partner_managed_job_filter(user))
        elif active_role == "production":
            viewer_role = "printer"
            queryset = ManagedJob.objects.filter(_production_shop_filter(user)).distinct()
        else:
            return Response({"detail": "Unsupported role."}, status=403)

        jobs = list(queryset.select_related("assigned_shop").order_by("-updated_at"))
        items = []
        for job in jobs:
            step = resolve_next_step(job, viewer_role)
            if not step.get("is_mine"):
                continue
            items.append(
                {
                    "job_id": job.id,
                    "job_code": job.managed_reference,
                    "current_stage": step["current_stage"],
                    "stage_label": step["stage_label"],
                    "owner_role": step["owner_role"],
                    "next_action": step["next_action"],
                    "due_at": step["due_at"],
                    "waiting_since": step["waiting_since"],
                    "overdue_level": step["overdue_level"],
                }
            )
        order = {"late": 0, "warn": 1, "none": 2}
        items.sort(key=lambda item: (order.get(item["overdue_level"], 3), item["due_at"] or timezone.now(), item["job_id"]))
        return Response({"role": viewer_role, "count": len(items), "results": items})

