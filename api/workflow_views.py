import logging
import os
import random
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import FileResponse
from django.db import OperationalError, ProgrammingError, transaction
from django.db.models import Count, OuterRef, Prefetch, Q, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, serializers, status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .permissions import (
    IsBuyerActor,
    IsBuyerActorOrGuest,
    is_verified_active_manager,
    manager_verification_block,
)

from accounts.models import User, UserProfile
from accounts.throttling import AuthScopedRateThrottle
from common.media import absolute_media_url
from accounts.services.capabilities import has_capability
from accounts.services.client_visibility import first_name_from_text, manager_can_see_client_identity
from accounts.services.roles import CANONICAL_PARTNER_ROLE, get_actor_role, has_role, is_client, is_shop_owner, resolve_user_roles
from accounts.services.system_accounts import ensure_printy_manager_user, get_printy_manager_user, is_system_account
from common.renderers import ForceJSONNegotiationMixin
from jobs.listing import order_quotes, quote_flags
from jobs.attention import build_attention
from jobs.quote_next_step import resolve_quote_next_step, _latest_quote_for_request
from jobs.ticket_projection import build_ticket
from jobs.read_state import (
    QUOTE_REQUEST as READ_STATE_QUOTE_REQUEST,
    mark_read,
    read_fields,
    read_map,
)
from .visibility import (
    CLIENT_ACTOR,
    TOPOLOGY_MANAGED,
    project_calculator_preview_for_role,
    project_identity,
    projection_role_for_request,
    project_public_pricing_response,
)
from notifications.models import Notification
from notifications.services import notify_quote_event
from jobs.managed_services import create_assignment_for_managed_job, create_managed_job_from_accepted_quote
from jobs.models import ManagedJob
from jobs.timing import on_time_rate
from payments.serializers import PaymentSerializer
from payments.models import Payment
from quotes.choices import CalculatorDraftContext, CalculatorDraftIntent, CalculatorDraftStatus, QuoteStatus, QuoteOfferStatus
from quotes.guardrails import expire_quote
from quotes.messaging import create_quote_message
from quotes.models import CalculatorDraft, QuoteRequest, QuoteRequestMessage, Quote
from quotes.pending_artwork import (
    create_pending_artwork_upload,
    delete_pending_artwork,
    get_pending_artwork_for_token,
    pending_artwork_is_expired,
    serialize_pending_artwork_upload,
)
from quotes.partner_services import build_partner_quote_preview, create_partner_quote
from quotes.traffic_source import traffic_source_from_request
from quotes.acceptance import accept_quote_for_payment
from quotes.direct_shop_submission import ExistingBrokerRequired, submit_direct_shop_draft
from quotes.services_workflow import (
    create_quote_response,
    create_production_option_from_calculator,
    save_calculator_draft,
    send_calculator_draft_to_shops,
    update_calculator_draft,
    update_quote_response,
)
from services.pricing.quote_builder import build_quote_preview
from services.pricing.booklet_builder import build_booklet_preview
from services.pricing.large_format_builder import build_large_format_preview
from services.pricing.calculator_config import get_calculator_config
from services.pricing.calculator_preview import build_public_calculator_preview
from services.pricing.urgency import apply_priority_pricing
from services.production_matching import build_partner_production_matches
from services.pricing.for_shops_wizard import (
    build_public_rate_wizard_config,
    build_public_rate_wizard_preview,
    build_rate_wizard_config,
    build_step_preview,
    complete_rate_wizard,
    save_step_values,
)
from services.pricing.mvp_rate_card import (
    RateCardNotUsable,
    StaleRateCardVersion,
    build_public_rate_card_builder_config,
    build_shop_rate_card_setup,
    complete_shop_rate_card_setup,
    preview_public_rate_card_builder,
    preview_shop_rate_card_table,
    save_shop_rate_card_setup,
    stored_master_settings,
)
from setup.services import SHOP_STATUS_ONLY_FIELDS, get_setup_status_for_shop, get_setup_status_for_user
from shops.models import Shop
from shops.services import can_manage_quotes, can_manage_shop
from inventory.models import Machine, Paper
from services.pricing.engine import calculate_sheet_pricing

from .throttling import GuestQuoteRequestThrottle
from .workflow_serializers import (
    BookletCalculatorPreviewSerializer,
    CalculatorConfigPreviewSerializer,
    CalculatorConfigSerializer,
    CalculatorPreviewSerializer,
    ClientResponseListItemSerializer,
    ClientResponseRejectSerializer,
    ClientResponseReplySerializer,
    ClientQuoteRequestDetailSerializer,
    DashboardCalculatorPayloadSerializer,
    GuestArtworkUploadSerializer,
    GuestDraftClaimSerializer,
    GuestCalculatorDraftSerializer,
    DashboardQuoteRequestSummarySerializer,
    IntakeRecommendedManagerQuerySerializer,
    IntakeSubmitSerializer,
    LargeFormatCalculatorPreviewSerializer,
    MvpRateCardPublicSaveSerializer,
    MvpRateCardPreviewSerializer,
    MvpRateCardSetupSerializer,
    MvpRateCardTablePreviewSerializer,
    PartnerQuoteCreateSerializer,
    PartnerProductionMatchResponseSerializer,
    PartnerQuotePreviewSerializer,
    ProductionOptionCreateSerializer,
    ProductionOptionReadSerializer,
    CalculatorDraftCreateSerializer,
    CalculatorDraftReadSerializer,
    RecommendedPrintManagerSerializer,
    CalculatorDraftSendSerializer,
    CalculatorDraftUpdateSerializer,
    PublicRateWizardPreviewSerializer,
    RateWizardStepActionSerializer,
    QuoteRequestReadSerializer,
    build_request_artwork_payload,
    QuoteResponseCreateSerializer,
    QuoteResponseReadSerializer,
    QuoteResponseUpdateSerializer,
    QuoteConversationMessageSerializer,
    ShopResponseReplySerializer,
)

logger = logging.getLogger("api.workflow")
_MANAGER_ACTIVITY_LOOKBACK_DAYS = 30


def _assert_client_route_has_no_shops(*, route_name: str, user, shops: list[Shop]) -> None:
    if not shops:
        return
    logger.warning(
        "Blocked non-empty shop routing through client calculator route.",
        extra={
            "route": route_name,
            "user_id": getattr(user, "id", None),
            "shop_ids": [getattr(shop, "id", None) for shop in shops],
        },
    )
    raise PermissionError("Client calculator routes cannot pass shops.")


def _can_source_calculator_production(user) -> bool:
    roles = set(resolve_user_roles(user))
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return True
    if CANONICAL_PARTNER_ROLE in roles:
        # Audit #3b: production matches reveal shops; verified managers only.
        from api.permissions import is_verified_active_manager

        return has_capability(user, "can_source_jobs") and is_verified_active_manager(user)
    return False


def _validate_source_production_route(data):
    calculator_context = data.get("calculator_context")
    intent = data.get("intent")
    if not calculator_context or not intent:
        return "calculator_context and intent are required."
    if calculator_context not in {
        CalculatorDraftContext.MANAGER_DASHBOARD,
        CalculatorDraftContext.BROKER_DASHBOARD,
        CalculatorDraftContext.ADMIN_DASHBOARD,
    }:
        return "Production sourcing is only available to manager, broker, or admin calculators."
    if intent != CalculatorDraftIntent.SOURCE_PRODUCTION:
        return "Production sourcing requires source_production intent."
    return ""


def _partner_quote_client_error():
    return Response(
        {"detail": "client_id is required for partner quote requests."},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _safe_manager_profile(user: User) -> UserProfile | None:
    try:
        return user.profile
    except UserProfile.DoesNotExist:
        return None


def _safe_manager_display_name(user: User) -> str:
    if is_system_account(user):
        return "Printy"
    return (getattr(user, "name", "") or "").strip() or "Print Manager"


def _mask_manager_name(name: str) -> str:
    """Reduce a manager name to ``First L.`` for unauthenticated social proof."""
    parts = [part for part in (name or "").split() if part]
    if not parts:
        return "Print Manager"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def _manager_location_area(user: User) -> str:
    profile = _safe_manager_profile(user)
    if profile is None:
        return ""
    city = (getattr(profile, "city", "") or "").strip()
    state = (getattr(profile, "state", "") or "").strip()
    if city and state and city.lower() != state.lower():
        return f"{city}, {state}"
    return city or state


def _manager_bio(user: User) -> str:
    profile = _safe_manager_profile(user)
    if profile is None:
        return ""
    return (getattr(profile, "bio", "") or "").strip()


def _manager_brand_name(user: User) -> str:
    return _safe_manager_display_name(user)


def _product_type_from_snapshot(snapshot: dict | None) -> str:
    data = snapshot if isinstance(snapshot, dict) else {}
    nested = data.get("request_snapshot") if isinstance(data.get("request_snapshot"), dict) else {}
    calculator = data.get("calculator_inputs") if isinstance(data.get("calculator_inputs"), dict) else {}
    return str(
        nested.get("product_type")
        or data.get("product_type")
        or calculator.get("product_type")
        or ""
    ).strip().lower()


def _quoted_product_types_for_manager(user: User) -> set[str]:
    product_types: set[str] = set()
    quote_requests = QuoteRequest.objects.filter(
        Q(assigned_manager=user) | Q(managed_jobs__broker=user)
    ).distinct()
    for quote_request in quote_requests:
        product_type = _product_type_from_snapshot(getattr(quote_request, "request_snapshot", None))
        if product_type:
            product_types.add(product_type)
    return product_types


def _completed_product_types_for_manager(user: User) -> dict[str, int]:
    counts: dict[str, int] = {}
    jobs = ManagedJob.objects.filter(broker=user, status="completed").select_related("source_quote_request")
    for job in jobs:
        product_type = _product_type_from_snapshot(getattr(getattr(job, "source_quote_request", None), "request_snapshot", None))
        if not product_type:
            continue
        counts[product_type] = counts.get(product_type, 0) + 1
    return counts


def _manager_specializations(user: User) -> list[str]:
    product_counts = _completed_product_types_for_manager(user)
    ranked = sorted(product_counts.items(), key=lambda item: (-item[1], item[0]))
    return [product_type.replace("_", " ").title() for product_type, _count in ranked[:3]]


def _has_active_shop_relationship(user: User) -> bool:
    roles = set(resolve_user_roles(user))
    return "production" in roles


def _average_response_hours_for_manager(user: User) -> float | None:
    requests = (
        QuoteRequest.objects.filter(assigned_manager=user)
        .exclude(shop__isnull=False)
        .annotate(
            latest_response_created_at=Subquery(
                Quote.objects.filter(quote_request=OuterRef("pk")).order_by("-created_at").values("created_at")[:1]
            ),
            latest_response_sent_at=Subquery(
                Quote.objects.filter(quote_request=OuterRef("pk")).order_by("-created_at").values("sent_at")[:1]
            ),
        )
    )
    durations: list[float] = []
    for request_row in requests:
        response_at = getattr(request_row, "latest_response_sent_at", None) or getattr(request_row, "latest_response_created_at", None)
        created_at = getattr(request_row, "created_at", None)
        if not response_at or not created_at:
            continue
        durations.append(max((response_at - created_at).total_seconds(), 0) / 3600)
    if not durations:
        return None
    return round(sum(durations) / len(durations), 2)


def _response_speed_score(average_response_hours: float | None) -> Decimal:
    if average_response_hours is None:
        return Decimal("0.10")
    if average_response_hours < 2:
        return Decimal("1.0")
    if average_response_hours < 6:
        return Decimal("0.7")
    if average_response_hours < 24:
        return Decimal("0.4")
    return Decimal("0.1")


def _distance_km_for_manager(user: User, *, request) -> float | None:
    return None


def _proximity_score(distance_km: float | None) -> Decimal:
    if distance_km is None:
        return Decimal("0.0")
    if distance_km < 5:
        return Decimal("1.0")
    if distance_km < 15:
        return Decimal("0.6")
    if distance_km < 30:
        return Decimal("0.3")
    return Decimal("0.0")


def _satisfaction_rating_for_manager(user: User) -> float | None:
    return None


def _satisfaction_score(rating: float | None) -> Decimal:
    if rating is None:
        return Decimal("0.5")
    return Decimal(str(max(0.0, min(rating / 5.0, 1.0))))


def _manager_active_recently(user: User) -> bool:
    cutoff = timezone.now() - timezone.timedelta(days=_MANAGER_ACTIVITY_LOOKBACK_DAYS)
    if getattr(user, "last_login", None) and user.last_login >= cutoff:
        return True
    if Quote.objects.filter(created_by=user).filter(Q(sent_at__gte=cutoff) | Q(created_at__gte=cutoff)).exists():
        return True
    return False


def _has_explicit_manager_signal(user: User) -> bool:
    roles = set(resolve_user_roles(user))
    overrides = getattr(user, "capability_overrides", {}) or {}
    return bool(
        "partner" in roles
        or getattr(user, "partner_profile_enabled", False)
        or overrides.get("can_manage_clients") is True
        or overrides.get("can_source_jobs") is True
    )


def _eligible_manager_candidate(user: User, *, current_user=None, product_type: str = "") -> bool:
    if not user or not getattr(user, "is_active", False):
        return False
    if is_system_account(user):
        return False
    if not is_verified_active_manager(user):
        return False
    if current_user is not None and getattr(current_user, "id", None) == user.id:
        return False
    if not _has_explicit_manager_signal(user):
        return False
    can_manage = bool(
        has_capability(user, "can_manage_clients")
        or has_capability(user, "can_source_jobs")
        or getattr(user, "partner_profile_enabled", False)
    )
    if not can_manage:
        return False
    product_types = _quoted_product_types_for_manager(user)
    return bool(
        getattr(user, "partner_profile_enabled", False)
        or (product_type and product_type in product_types)
        or not product_type
    )


def _client_manager_ids(user) -> list[int]:
    """The client's own managers, in display order, for pinning (B1.3).

    Only a signed-in client has them; a signed-out or manager caller gets an empty
    list and the list keeps its normal order. Read-only and display-only.
    """
    if user is None or not getattr(user, "is_authenticated", False) or not is_client(user):
        return []
    from accounts.services.manager_relationships import managers_for_client

    try:
        rows = managers_for_client(user)
    except Exception:  # the list must render even if the relationship read fails
        return []
    return [int(row["id"]) for row in rows if row.get("id") is not None]


def _previous_manager_id_for_client(user) -> int | None:
    if not user or not getattr(user, "is_authenticated", False) or not is_client(user):
        return None
    return (
        ManagedJob.objects.filter(
            client=user,
            broker_id__isnull=False,
            status__in={
                "accepted",
                "payment_confirmed",
                "assigned",
                "in_production",
                "ready",
                "completed",
            },
        )
        .order_by("-completed_at", "-accepted_at", "-created_at")
        .values_list("broker_id", flat=True)
        .first()
    )


def _product_match_score(user: User, *, product_type: str) -> Decimal:
    completed_counts = _completed_product_types_for_manager(user)
    if completed_counts.get(product_type, 0) > 5:
        return Decimal("1.0")
    if product_type and product_type in _quoted_product_types_for_manager(user):
        return Decimal("0.6")
    return Decimal("0.3")


def _manager_completed_jobs(user: User) -> int:
    return ManagedJob.objects.filter(broker=user, status="completed").count()


def _is_previous_manager_eligible(user: User, *, client_user, product_type: str) -> bool:
    previous_manager_id = _previous_manager_id_for_client(client_user)
    if not previous_manager_id or user.id != previous_manager_id:
        return False
    return True


def _manager_badge(*, manager_payloads: list[dict[str, object]], index: int) -> str | None:
    payload = manager_payloads[index]
    if payload.get("is_previous_manager"):
        return None
    if index == 0:
        return "most_recommended"
    fastest_hours = min(
        [row["avg_response_hours"] for row in manager_payloads if row.get("avg_response_hours") is not None],
        default=None,
    )
    if fastest_hours is not None and payload.get("avg_response_hours") == fastest_hours:
        return "fast_responder"
    most_completed = max([int(row.get("completed_jobs") or 0) for row in manager_payloads], default=0)
    if most_completed and int(payload.get("completed_jobs") or 0) == most_completed:
        return "experienced"
    return None


def _build_printy_fallback_payload() -> dict[str, object] | None:
    manager = get_printy_manager_user()
    fallback_id = getattr(manager, "id", None) or getattr(settings, "PRINTY_MANAGER_USER_ID", None)
    if not fallback_id:
        return None
    return {
        "id": fallback_id,
        "display_name": "Printy",
        "short_title": "Managed by Printy",
        "is_printy_fallback": True,
        "avg_response_hours": 2,
        "completed_jobs": None,
        "badge": "printy_managed",
        "support_email": "support@printy.ke",
    }


def _build_recommended_manager_payloads(*, request, current_user, product_type: str, quantity: int, paper_gsm=None, size: str = "") -> dict[str, object]:
    candidates = (
        User.objects.filter(is_active=True)
        .select_related("profile")
    )
    previous_manager_id = _previous_manager_id_for_client(current_user)
    # B1.3: a signed-in client's own managers (origin manager + managers with a paid
    # job for them) are pinned to the top of the list. Derived, display-only - see
    # accounts/services/manager_relationships.py; it never reaches a fee decision.
    client_manager_ids = _client_manager_ids(current_user)
    client_manager_id_set = set(client_manager_ids)
    eligible: list[User] = [
        candidate for candidate in candidates
        if _eligible_manager_candidate(candidate, current_user=current_user, product_type=product_type)
    ]

    scored: list[tuple[Decimal, User, dict[str, object]]] = []
    previous_payload: dict[str, object] | None = None
    previous_user: User | None = None
    for manager in eligible:
        avg_response_hours = _average_response_hours_for_manager(manager)
        completed_jobs = _manager_completed_jobs(manager)
        satisfaction_rating = _satisfaction_rating_for_manager(manager)
        manager_on_time_rate = on_time_rate(
            completed_jobs=ManagedJob.objects.filter(broker=manager, status="completed")
        )
        distance_km = _distance_km_for_manager(manager, request=request)
        is_previous_manager = bool(previous_manager_id and manager.id == previous_manager_id)
        product_score = _product_match_score(manager, product_type=product_type)
        response_score = _response_speed_score(avg_response_hours)
        proximity_score = _proximity_score(distance_km)
        satisfaction_score = _satisfaction_score(satisfaction_rating)
        score = (
            product_score * Decimal("0.40")
            + response_score * (Decimal("3") / Decimal("10"))
            + proximity_score * Decimal("0.15")
            + satisfaction_score * Decimal("0.15")
        )
        from accounts.services.manager_trust import manager_trust_fields

        trust = manager_trust_fields(
            getattr(manager, "profile", None),
            user=manager,
            completed_jobs=completed_jobs,
            on_time_pct=manager_on_time_rate,
        )
        payload = {
            "id": manager.id,
            "display_name": _safe_manager_display_name(manager),
            "brand_name": _manager_brand_name(manager),
            "specializations": _manager_specializations(manager),
            "avg_response_hours": avg_response_hours,
            "completed_jobs": completed_jobs,
            "satisfaction_rating": satisfaction_rating,
            "on_time_rate": manager_on_time_rate,
            "distance_km": distance_km,
            "is_previous_manager": is_previous_manager,
            **trust,
            # B1.3: "Your managers" - the client already works with this manager.
            # Verified is a different, manual Printy decision; the UI must draw them
            # differently and never show the client anything about fees.
            "is_client_manager": manager.id in client_manager_id_set,
            "is_verified": bool(getattr(getattr(manager, "profile", None), "manager_verified", False)),
            "badge": None,
            "recommendation_reason": (
                "You have worked with this Print Manager before."
                if is_previous_manager
                else f"Completed {completed_jobs} managed jobs and can handle {product_type.replace('_', ' ')} requests."
                if completed_jobs
                else "Available to review your specs and prepare an exact quote."
            ),
        }
        if _is_previous_manager_eligible(manager, client_user=current_user, product_type=product_type):
            previous_payload = payload
            previous_user = manager
        scored.append((score, manager, payload))

    scored.sort(key=lambda item: (item[0], int(item[2].get("completed_jobs") or 0), bool(item[2].get("avg_response_hours") is not None)), reverse=True)
    # The server owns the order (law 7.5): the client's own managers first, in the
    # derived order (origin manager first), then the previous manager, then score.
    payload_by_id = {manager.id: payload for _score, manager, payload in scored}
    selected_payloads: list[dict[str, object]] = []
    selected_ids: set[int] = set()

    def _append(manager_id: int | None) -> None:
        if manager_id is None or manager_id in selected_ids or len(selected_payloads) >= 3:
            return
        payload = payload_by_id.get(manager_id)
        if payload is None:
            return
        selected_payloads.append(payload)
        selected_ids.add(manager_id)

    for manager_id in client_manager_ids:
        _append(manager_id)
    if previous_payload is not None and previous_user is not None:
        _append(previous_user.id)
    for _score, manager, _payload in scored:
        _append(manager.id)
    selected_payloads = selected_payloads[:3]
    for index in range(len(selected_payloads)):
        selected_payloads[index]["badge"] = _manager_badge(manager_payloads=selected_payloads, index=index)
    fallback = _build_printy_fallback_payload() if not selected_payloads else None
    return {
        "results": selected_payloads,
        "message": (
            ""
            if selected_payloads
            else "No specialist managers are available for this job type right now. Printy will handle your job directly."
        ),
        "fallback": fallback,
        "meta": {
            "product_type": product_type,
            "quantity": quantity,
            "paper_gsm": paper_gsm,
            "size": size,
            "previous_manager_active": bool(previous_payload),
        },
    }


def _broadcast_group_requests(quote_request: QuoteRequest):
    if quote_request.source_draft_id:
        return quote_request.source_draft.generated_requests.select_related("shop")
    return QuoteRequest.objects.filter(pk=quote_request.pk).select_related("shop")


def _resolve_wizard_shop(*, request, shop_slug: str | None = None):
    slug = (shop_slug or "").strip()
    if slug:
        shop = get_object_or_404(Shop, slug=slug)
    else:
        shop = Shop.objects.filter(owner=request.user).order_by("id").first()
        if shop is None:
            return None
    if not can_manage_shop(shop, request.user):
        return None
    return shop


def _create_shop_from_rate_card_draft(*, user, shop_details: dict[str, str]):
    shop_name = (shop_details.get("shop_name") or "").strip() or "Print Shop"
    location_area = (shop_details.get("location_area") or "").strip() or "Nairobi"
    whatsapp = (shop_details.get("whatsapp_number") or "").strip()
    return Shop.objects.create(
        owner=user,
        name=shop_name,
        business_email=(getattr(user, "email", "") or "shop@printy.ke").strip() or "shop@printy.ke",
        public_email=(getattr(user, "email", "") or "").strip(),
        phone_number=whatsapp or "+254 700 000 000",
        public_whatsapp_number=whatsapp,
        address_line=location_area,
        city=location_area,
        state=location_area,
        country="Kenya",
        service_area=location_area,
        description="Created from Printy MVP rate card onboarding.",
        is_active=True,
        is_public=True,
    )


NO_MANAGEABLE_SHOP_DETAIL = "No manageable shop was found for this user. Complete shop setup before setting your rate card."


def _resolve_or_bootstrap_rate_card_shop(*, request, shop_slug: str | None = None, shop_details: dict | None = None):
    """Resolve the shop a rate card targets, bootstrapping a minimal Shop for
    shop-owner users who haven't created one yet (MVP rate card onboarding).

    Returns ``(shop, created)``. ``shop`` is ``None`` when the user is not a
    shop owner and has no manageable shop — callers respond with a clear error.
    """
    if Shop.objects.filter(owner=request.user).exists():
        return _resolve_wizard_shop(request=request, shop_slug=shop_slug), False
    if not is_shop_owner(request.user):
        return None, False
    return _create_shop_from_rate_card_draft(user=request.user, shop_details=shop_details or {}), True


def _client_counterpart(quote: Quote):
    """Who hears from the client about a quote: their print manager when there is one.

    The shop behind a managed quote must not be told about it. The client deals
    with the manager, and the client's price is not the shop's business.
    """
    quote_request = quote.quote_request
    manager = quote_request.assigned_manager or quote_request.created_by_manager
    if manager is not None:
        return manager, QuoteRequestMessage.RecipientRole.MANAGER
    return quote.shop.owner, QuoteRequestMessage.RecipientRole.SHOP_OWNER


def _create_conversation_message(
    *,
    quote_request: QuoteRequest,
    quote: Quote,
    sender,
    recipient,
    sender_role: str,
    recipient_role: str,
    subject: str = "",
    message: str = "",
    conversation_type: str = "",
    proposed_price=None,
    proposed_turnaround: str = "",
    proposed_quantity=None,
    proposed_material: str = "",
    proposed_gsm: str = "",
    proposed_size: str = "",
    proposed_finishing=None,
):
    message_obj = create_quote_message(
        quote_request=quote_request,
        quote=quote,
        sender=sender,
        recipient=recipient,
        recipient_email=getattr(recipient, "email", "") if recipient else "",
        sender_role=sender_role,
        recipient_role=recipient_role,
        message_kind=QuoteRequestMessage.MessageKind.REPLY,
        message_type=QuoteRequestMessage.MessageType.QUOTE_CONVERSATION,
        direction=QuoteRequestMessage.Direction.INBOUND,
        subject=subject or "",
        body=message,
        metadata={},
        send_email_copy=bool(getattr(recipient, "email", "") if recipient else ""),
        create_failure_notice=True,
    )
    message_obj.conversation_type = conversation_type
    message_obj.proposed_price = proposed_price
    message_obj.proposed_turnaround = proposed_turnaround or ""
    message_obj.proposed_quantity = proposed_quantity
    message_obj.proposed_material = proposed_material or ""
    message_obj.proposed_gsm = proposed_gsm or ""
    message_obj.proposed_size = proposed_size or ""
    message_obj.proposed_finishing = proposed_finishing
    message_obj.save(
        update_fields=[
            "conversation_type",
            "proposed_price",
            "proposed_turnaround",
            "proposed_quantity",
            "proposed_material",
            "proposed_gsm",
            "proposed_size",
            "proposed_finishing",
            "updated_at",
        ]
    )
    return message_obj


class DashboardCalculatorPreviewView(APIView):
    """
    Shop-owner specific calculator preview.
    Uses the authenticated user's shop rate card and finishings.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # Resolve shop
        shop = Shop.objects.filter(owner=request.user).order_by("id").first()
        
        if not shop:
            return Response({"detail": "No active shop was found for your account. Please set up your shop first."}, status=status.HTTP_404_NOT_FOUND)
        
        serializer = DashboardCalculatorPayloadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        
        paper = validated["paper_id"]
        color_mode = validated.get("color_mode", "COLOR")
        sides = validated.get("sides", "SIMPLEX")
        
        # Ensure paper belongs to shop
        if paper.shop_id != shop.id:
            return Response({"detail": "Selected paper does not belong to your shop."}, status=status.HTTP_400_BAD_REQUEST)

        # Resolve machine
        machine = Machine.objects.filter(
            shop=shop, 
            is_active=True,
            printing_rates__sheet_size=paper.sheet_size,
            printing_rates__color_mode=color_mode,
            printing_rates__is_active=True
        ).first()
        
        if not machine:
            machine = Machine.objects.filter(shop=shop, is_active=True, printing_rates__is_default=True).first()
            if machine and not machine.printing_rates.filter(sheet_size=paper.sheet_size, color_mode=color_mode, is_active=True).exists():
                machine = None
        
        if not machine:
            return Response({
                "detail": "Add your price for printing on a standard sheet to price this job."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Ensure finishings belong to shop
        for fin in validated.get("finishings", []):
            if fin["rule"].shop_id != shop.id:
                return Response({"detail": f"Finishing '{fin['rule'].name}' does not belong to your shop."}, status=status.HTTP_400_BAD_REQUEST)

        # Calculate pricing
        try:
            result = calculate_sheet_pricing(
                shop=shop,
                quantity=validated["quantity"],
                paper=paper,
                machine=machine,
                color_mode=color_mode,
                sides=sides,
                finishing_selections=validated.get("finishings", []),
                width_mm=validated.get("width_mm"),
                height_mm=validated.get("height_mm"),
            )
            
            data = result.to_dict()
            data = apply_priority_pricing(
                data,
                urgency_type=validated.get("urgency_type"),
                requested_deadline=validated.get("requested_deadline"),
                requested_delivery_time=validated.get("requested_delivery_time"),
            )
            contract = data.get("calculation_result", {})
            
            response_data = {
                "can_calculate": result.can_calculate,
                "total": result.totals.get("grand_total"),
                "currency": result.currency,
                "price_mode": "exact", # Dashboard uses real rates
                "production_preview": {
                    "pieces_per_sheet": result.copies_per_sheet,
                    "sheets_required": result.good_sheets,
                    "good_sheets": result.good_sheets,
                    "billable_sheets": result.billable_sheets,
                    "production_sheets": result.production_sheets,
                    "max_billable_sheets": result.max_billable_sheets,
                    "maximum_spoilage_rate": result.maximum_spoilage_rate,
                    "spoilage_capped": result.spoilage_capped,
                    "parent_sheet": result.parent_sheet_name,
                    "quantity": result.quantity,
                    "cutting_required": result.breakdown.get("imposition", {}).get("cutting_required", True),
                    "warnings": contract.get("warnings", []),
                },
                "pricing_breakdown": {
                    "currency": result.currency,
                    "lines": contract.get("line_items", []),
                },
                "warnings": contract.get("warnings", []),
                "summary": f"Quote for {result.quantity} units on {paper.paper_type} {paper.gsm}gsm",
            }
            return Response(response_data)
        except Exception as e:
            logger.exception("Dashboard calculator error: %s", e)
            return Response({"detail": "We could not calculate this quote. Please check your rate card and try again."}, status=status.HTTP_400_BAD_REQUEST)


class SetupStatusCompatView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(get_setup_status_for_user(request.user))


class ShopSetupStatusCompatView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, shop_slug):
        shop = get_object_or_404(Shop.objects.only(*SHOP_STATUS_ONLY_FIELDS), slug=shop_slug)
        if not can_manage_shop(shop, request.user):
            return Response({"detail": "You cannot access this shop setup status."}, status=status.HTTP_403_FORBIDDEN)
        return Response(get_setup_status_for_shop(shop))


class CalculatorPreviewView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = CalculatorPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        pricing = build_quote_preview(
            shop=validated["shop"],
            product=validated.get("product"),
            quantity=validated["quantity"],
            paper=validated["paper"],
            machine=validated["machine"],
            color_mode=validated["color_mode"],
            sides=validated["sides"],
            apply_duplex_surcharge=validated.get("apply_duplex_surcharge"),
            finishing_selections=validated.get("finishings") or [],
            width_mm=validated.get("width_mm"),
            height_mm=validated.get("height_mm"),
        )
        pricing = apply_priority_pricing(
            pricing,
            urgency_type=validated.get("urgency_type"),
            requested_deadline=validated.get("requested_deadline"),
            requested_delivery_time=validated.get("requested_delivery_time"),
        )
        role = projection_role_for_request(request)
        return Response(project_public_pricing_response(pricing, role=role))


class CalculatorConfigView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        logger = logging.getLogger(__name__)
        try:
            return Response(CalculatorConfigSerializer(get_calculator_config()).data)
        except (OperationalError, ProgrammingError) as exc:
            logger.error("calculator/config DB error (run migrations): %s", exc)
            return Response(
                {"detail": "Calculator configuration unavailable. Pending database migration."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as exc:
            logger.exception("calculator/config unexpected error: %s", exc)
            return Response(
                {"detail": "Calculator configuration unavailable."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class ForShopsRateWizardConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        shop = _resolve_wizard_shop(request=request, shop_slug=request.query_params.get("shop_slug"))
        if shop is None:
            return Response({"detail": "No manageable shop was found for this user."}, status=status.HTTP_404_NOT_FOUND)
        return Response(build_rate_wizard_config(shop))


class ForShopsRateWizardPublicConfigView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(build_public_rate_wizard_config())


class ForShopsRateWizardPublicPreviewView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = PublicRateWizardPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data["preset_key"] != "business_cards":
            return Response({"detail": "Only business_cards is supported right now."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            build_public_rate_wizard_preview(
                quantity=serializer.validated_data["quantity"],
                rates=serializer.validated_data.get("rates") or {},
            )
        )


class ForShopsMvpRateCardPublicConfigView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(build_public_rate_card_builder_config())


class ForShopsMvpRateCardPublicPreviewView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = MvpRateCardPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            preview_public_rate_card_builder(
                paper_rows=serializer.validated_data.get("paper_rows") or [],
                finishing_rows=serializer.validated_data.get("finishing_rows") or [],
                master_settings=serializer.validated_data.get("master_settings"),
            )
        )


class ForShopsMvpRateCardSaveView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = MvpRateCardPublicSaveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if not request.user.is_authenticated:
            return Response(
                {
                    "pending_auth": True,
                    "shop_details": serializer.validated_data.get("shop_details") or {},
                    "paper_rows": serializer.validated_data.get("paper_rows") or [],
                    "finishing_rows": serializer.validated_data.get("finishing_rows") or [],
                    "master_settings": serializer.validated_data.get("master_settings"),
                },
                status=status.HTTP_202_ACCEPTED,
            )

        shop = _resolve_wizard_shop(request=request)
        if shop is None:
            shop = _create_shop_from_rate_card_draft(
                user=request.user,
                shop_details=serializer.validated_data.get("shop_details") or {},
            )

        payload = save_shop_rate_card_setup(
            shop,
            paper_rows=serializer.validated_data.get("paper_rows") or [],
            finishing_rows=serializer.validated_data.get("finishing_rows") or [],
            shop_details=serializer.validated_data.get("shop_details") or {},
            completed=True,
            master_settings=serializer.validated_data.get("master_settings"),
        )
        setup_status = get_setup_status_for_shop(shop)
        return Response(
            {
                "saved": True,
                "shop_slug": shop.slug,
                "redirect_url": "/dashboard/shop/setup",
                "setup_status": setup_status,
                **payload,
            }
        )


class ShopMvpRateCardSetupView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        shop, _created = _resolve_or_bootstrap_rate_card_shop(
            request=request,
            shop_slug=request.query_params.get("shop_slug"),
        )
        if shop is None:
            return Response({"detail": NO_MANAGEABLE_SHOP_DETAIL}, status=status.HTTP_404_NOT_FOUND)
        payload = build_shop_rate_card_setup(
            shop,
            activate_defaults=request.query_params.get("activate_defaults") in {"1", "true", "yes"},
        )
        payload["setup_status"] = get_setup_status_for_shop(shop)["setup_status"]
        return Response(payload)

    def patch(self, request):
        serializer = MvpRateCardSetupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shop, _created = _resolve_or_bootstrap_rate_card_shop(
            request=request,
            shop_slug=request.data.get("shop_slug") or request.query_params.get("shop_slug"),
            shop_details=serializer.validated_data.get("shop_details") or {},
        )
        if shop is None:
            return Response({"detail": NO_MANAGEABLE_SHOP_DETAIL}, status=status.HTTP_404_NOT_FOUND)
        try:
            payload = save_shop_rate_card_setup(
                shop,
                paper_rows=serializer.validated_data.get("paper_rows") or [],
                finishing_rows=serializer.validated_data.get("finishing_rows") or [],
                shop_details=serializer.validated_data.get("shop_details") or {},
                completed=False,
                expected_version=serializer.validated_data.get("expected_version"),
                master_settings=serializer.validated_data.get("master_settings"),
            )
        except StaleRateCardVersion as exc:
            return Response(
                {
                    "detail": str(exc),
                    "code": "rate_card_version_conflict",
                    "version": exc.current_version,
                },
                status=status.HTTP_409_CONFLICT,
            )
        payload["setup_status"] = get_setup_status_for_shop(shop)["setup_status"]
        return Response(payload)


class ShopMvpRateCardTablePreviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = MvpRateCardTablePreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shop, _created = _resolve_or_bootstrap_rate_card_shop(
            request=request,
            shop_slug=serializer.validated_data.get("shop_slug") or request.query_params.get("shop_slug"),
        )
        if shop is None:
            return Response({"detail": NO_MANAGEABLE_SHOP_DETAIL}, status=status.HTTP_404_NOT_FOUND)
        preview = preview_shop_rate_card_table(
            paper_rows=serializer.validated_data.get("paper_rows") or [],
            finishing_rows=serializer.validated_data.get("finishing_rows") or [],
            quantity=serializer.validated_data.get("quantity") or 100,
            product_key=serializer.validated_data.get("product_key") or "business-cards",
            finishing_keys=serializer.validated_data.get("finishing_keys"),
            master_settings=serializer.validated_data.get("master_settings") or stored_master_settings(shop),
            sides=serializer.validated_data.get("sides") or "DUPLEX",
        )
        return Response(preview)


class ShopMvpRateCardCompleteView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        shop, _created = _resolve_or_bootstrap_rate_card_shop(
            request=request,
            shop_slug=request.data.get("shop_slug"),
        )
        if shop is None:
            return Response({"detail": NO_MANAGEABLE_SHOP_DETAIL}, status=status.HTTP_404_NOT_FOUND)
        try:
            return Response(complete_shop_rate_card_setup(shop))
        except RateCardNotUsable as exc:
            return Response(exc.payload, status=status.HTTP_400_BAD_REQUEST)


class ForShopsRateWizardPreviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = RateWizardStepActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shop = _resolve_wizard_shop(request=request, shop_slug=serializer.validated_data.get("shop_slug"))
        if shop is None:
            return Response({"detail": "No manageable shop was found for this user."}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            save_step_values(shop, serializer.validated_data["step_key"], serializer.validated_data.get("values") or [])
            preview = build_step_preview(
                shop,
                serializer.validated_data["step_key"],
                quantity=serializer.validated_data.get("quantity"),
            )
            transaction.set_rollback(True)
        return Response(preview)


class ForShopsRateWizardSaveStepView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = RateWizardStepActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shop = _resolve_wizard_shop(request=request, shop_slug=serializer.validated_data.get("shop_slug"))
        if shop is None:
            return Response({"detail": "No manageable shop was found for this user."}, status=status.HTTP_404_NOT_FOUND)
        return Response(save_step_values(shop, serializer.validated_data["step_key"], serializer.validated_data.get("values") or []))


class ForShopsRateWizardCompleteView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        shop = _resolve_wizard_shop(request=request, shop_slug=request.data.get("shop_slug"))
        if shop is None:
            return Response({"detail": "No manageable shop was found for this user."}, status=status.HTTP_404_NOT_FOUND)
        return Response(complete_rate_wizard(shop))


class CalculatorConfigPreviewView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        serializer = CalculatorConfigPreviewSerializer(data=request.query_params.dict())
        serializer.is_valid(raise_exception=True)
        response = build_public_calculator_preview(serializer.validated_data)
        role = projection_role_for_request(request)
        return Response(project_calculator_preview_for_role(response, role=role))

    def post(self, request):
        """
        Public homepage calculator preview.

        Example payload for DRF/curl:
        {
          "product_type": "business_card",
          "quantity": 100,
          "finished_size": "85x55mm",
          "print_sides": "DUPLEX",
          "color_mode": "COLOR",
          "requested_paper_category": "matt",
          "requested_gsm": 300,
          "lamination": "matt-lamination"
        }
        """
        serializer = CalculatorConfigPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        response = build_public_calculator_preview(serializer.validated_data)
        role = projection_role_for_request(request)
        return Response(project_calculator_preview_for_role(response, role=role))


class BookletCalculatorPreviewView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = BookletCalculatorPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        pricing = build_booklet_preview(
            shop=validated["shop"],
            quantity=validated["quantity"],
            width_mm=validated["width_mm"],
            height_mm=validated["height_mm"],
            total_pages=validated.get("total_pages"),
            binding_type=validated["binding_type"],
            cover_paper=validated.get("cover_paper"),
            insert_paper=validated.get("insert_paper"),
            cover_sides=validated["cover_sides"],
            insert_sides=validated["insert_sides"],
            cover_color_mode=validated["cover_color_mode"],
            insert_color_mode=validated["insert_color_mode"],
            cover_lamination_mode=validated["cover_lamination_mode"],
            cover_lamination_finishing_rate=validated.get("cover_lamination_finishing_rate"),
            finishing_selections=validated.get("finishings") or [],
            binding_finishing_rate=validated.get("binding_finishing_rate"),
            turnaround_hours=validated.get("turnaround_hours"),
        )
        pricing = apply_priority_pricing(
            pricing,
            urgency_type=validated.get("urgency_type"),
            turnaround_hours=validated.get("turnaround_hours"),
            requested_deadline=validated.get("requested_deadline"),
            requested_delivery_time=validated.get("requested_delivery_time"),
        )
        role = projection_role_for_request(request)
        return Response(project_public_pricing_response(pricing, role=role))


class LargeFormatCalculatorPreviewView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LargeFormatCalculatorPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        pricing = build_large_format_preview(
            shop=validated["shop"],
            product_subtype=validated["product_subtype"],
            quantity=validated["quantity"],
            width_mm=validated["width_mm"],
            height_mm=validated["height_mm"],
            material=validated["material"],
            finishing_selections=validated.get("finishings") or [],
            hardware_finishing_rate=validated.get("hardware_finishing_rate"),
            turnaround_hours=validated.get("turnaround_hours"),
        )
        pricing = apply_priority_pricing(
            pricing,
            urgency_type=validated.get("urgency_type"),
            turnaround_hours=validated.get("turnaround_hours"),
            requested_deadline=validated.get("requested_deadline"),
            requested_delivery_time=validated.get("requested_delivery_time"),
        )
        role = projection_role_for_request(request)
        return Response(project_public_pricing_response(pricing, role=role))


def _latest_guest_draft(*, session_key: str):
    return (
        CalculatorDraft.objects.filter(guest_session_key=session_key, user__isnull=True)
        .select_related("selected_product")
        .order_by("-updated_at", "-created_at")
        .first()
    )


def _claim_guest_draft_to_user(*, session_key: str, user):
    draft = _latest_guest_draft(session_key=session_key)
    if draft is None:
        return None
    draft.user = user
    draft.guest_session_key = ""
    draft.calculator_context = CalculatorDraftContext.CLIENT_DASHBOARD
    draft.intent = CalculatorDraftIntent.SAVE_DRAFT
    draft.save(update_fields=["user", "guest_session_key", "calculator_context", "intent", "updated_at"])
    return draft


class GuestCalculatorDraftUpsertView(APIView):
    permission_classes = [IsBuyerActorOrGuest]

    def post(self, request):
        serializer = GuestCalculatorDraftSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        draft = _latest_guest_draft(session_key=validated["session_key"])
        if draft is None:
            draft = save_calculator_draft(
                user=None,
                guest_session_key=validated["session_key"],
                calculator_context=CalculatorDraftContext.PUBLIC_GUEST,
                intent=CalculatorDraftIntent.SAVE_DRAFT,
                title=validated.get("title", ""),
                calculator_inputs_snapshot=validated["calculator_inputs_snapshot"],
                pricing_snapshot=validated.get("pricing_snapshot"),
                request_details_snapshot=validated.get("request_details_snapshot"),
                artwork_token=validated.get("artwork_token", ""),
                artwork_filename=validated.get("artwork_filename", ""),
            )
        else:
            draft = update_calculator_draft(
                draft=draft,
                title=validated.get("title", ""),
                calculator_context=CalculatorDraftContext.PUBLIC_GUEST,
                intent=CalculatorDraftIntent.SAVE_DRAFT,
                calculator_inputs_snapshot=validated["calculator_inputs_snapshot"],
                pricing_snapshot=validated.get("pricing_snapshot"),
                request_details_snapshot=validated.get("request_details_snapshot"),
                artwork_token=validated.get("artwork_token", ""),
                artwork_filename=validated.get("artwork_filename", ""),
            )
        return Response(CalculatorDraftReadSerializer(draft).data, status=status.HTTP_201_CREATED)


class GuestCalculatorDraftClaimView(APIView):
    permission_classes = [IsAuthenticated, IsBuyerActor]

    def post(self, request):
        if not is_client(request.user):
            return Response({"detail": "Only client accounts can claim calculator drafts."}, status=status.HTTP_403_FORBIDDEN)
        serializer = GuestDraftClaimSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        draft = _claim_guest_draft_to_user(session_key=serializer.validated_data["session_key"], user=request.user)
        if draft is None:
            return Response({"detail": "No guest calculator draft was found for this session."}, status=status.HTTP_404_NOT_FOUND)
        return Response(CalculatorDraftReadSerializer(draft).data)


class GuestQuoteByPhoneSerializer(serializers.Serializer):
    """A guest's phone-verified submission of their calculator draft."""

    session_key = serializers.CharField(max_length=64)
    phone = serializers.CharField(max_length=20)
    phone_code = serializers.CharField(max_length=12)
    name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    referral_code = serializers.CharField(required=False, allow_blank=True, max_length=16, default="")

    def validate_phone(self, value):
        from accounts.services.phone import normalize_phone

        return normalize_phone(value)


class GuestQuoteByPhoneView(APIView):
    """Submit a guest calculator draft as a quote request, by phone only.

    The visitor proves the number with an SMS code (requested anonymously
    from ``POST /api/auth/phone/request-code/``), then the draft built as a
    guest becomes a real quote request carrying ``customer_phone`` — no
    account, no email. The assigned manager reaches them by SMS at that
    number. Signed-in buyers keep using ``POST /api/intake/submit/``.
    """

    permission_classes = [IsBuyerActorOrGuest]

    def get_throttles(self):
        from api.phone_views import PhoneCodeVerifyThrottle

        return [PhoneCodeVerifyThrottle()]

    def _payload(self, quote_request, *, already_submitted=False):
        from quotes.manager_response import awaiting_manager_match

        manager = getattr(quote_request, "assigned_manager", None)
        expected = quote_request.expected_manager_response_by
        # Canonical Job Ticket reference (JT-...): the guest uses this exact
        # value with GET /api/tickets/<reference>/?phone=<their number>.
        ticket_reference = (
            getattr(quote_request, "ticket_reference", "")
            or quote_request.request_reference
            or ""
        )
        return {
            "intake_id": quote_request.id,
            "intake_reference": ticket_reference,
            "ticket_reference": ticket_reference,
            "ticket_id": ticket_reference,
            "manager_name": (
                getattr(manager, "name", "") or getattr(manager, "email", "") or "Printy"
            ),
            "expected_response_by": expected.isoformat() if expected is not None else None,
            "awaiting_manager_match": awaiting_manager_match(quote_request),
            "already_submitted": already_submitted,
        }

    def post(self, request):
        serializer = GuestQuoteByPhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        phone = validated["phone"]

        from accounts.services.phone import phone_is_linked_elsewhere
        from accounts.services.phone_verification import PAUSED_MESSAGE, otp_enabled

        if not otp_enabled():
            # Paused means no billable SMS at all — and no code could have
            # been issued for this flow to accept.
            return Response(
                {"code": "otp_paused", "otp_paused": True, "detail": PAUSED_MESSAGE},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        from clients.models import ClientOtp
        from clients.services.otp import OtpError, OtpLocked, verify_otp

        try:
            verify_otp(
                phone_normalized=phone,
                code=validated["phone_code"],
                purpose=ClientOtp.Purpose.PROFILE_PHONE,
            )
        except OtpLocked as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except OtpError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Said only after the code was right: nobody can probe other people's
        # numbers here. An existing account should simply sign in with it.
        if phone_is_linked_elsewhere(phone):
            return Response(
                {"detail": "This number already has a Printy account. Sign in with it instead."},
                status=status.HTTP_409_CONFLICT,
            )

        draft = _latest_guest_draft(session_key=validated["session_key"].strip())
        if draft is None:
            return Response(
                {"detail": "We could not find your quote draft. Please build your quote again."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Retry/double-submit safety, mirroring intake submit: a draft that
        # already produced a quote request returns that same request.
        if draft.status == CalculatorDraftStatus.SENT:
            existing = draft.generated_requests.order_by("created_at", "id").first()
            if existing is not None:
                return Response(self._payload(existing, already_submitted=True), status=status.HTTP_200_OK)
            return Response(
                {"detail": "This draft was already used. Please build a new quote."},
                status=status.HTTP_409_CONFLICT,
            )

        request_details_snapshot = dict(draft.request_details_snapshot or {})
        request_details_snapshot["calculator_context"] = CalculatorDraftContext.CLIENT_DASHBOARD
        request_details_snapshot["intent"] = CalculatorDraftIntent.CLIENT_QUOTE_REQUEST
        request_details_snapshot["customer_name"] = validated.get("name") or ""
        request_details_snapshot["customer_email"] = validated.get("email") or ""
        request_details_snapshot["customer_phone"] = phone
        referral_code = (validated.get("referral_code") or "").strip().upper()
        if referral_code:
            # Kept on the draft as well, so referral_stats can count the requests this link brought in.
            request_details_snapshot["referral_code"] = referral_code
            draft.request_details_snapshot = {**(draft.request_details_snapshot or {}), "referral_code": referral_code}
            draft.save(update_fields=["request_details_snapshot", "updated_at"])

        try:
            quote_requests = send_calculator_draft_to_shops(
                draft=draft,
                shops=[],
                request_details_snapshot=request_details_snapshot,
                traffic_source=traffic_source_from_request(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        quote_request = quote_requests[0]

        # Confirm by SMS: a guest has no inbox, so this text is their thread
        # with Printy. A failed text must never fail the submission itself.
        try:
            from clients.services.messaging import send_client_message

            send_client_message(
                recipient=phone,
                message=(
                    "Printy received your quote request "
                    f"{getattr(quote_request, 'ticket_reference', '') or quote_request.request_reference}. "
                    "Your print manager will reply with a quotation by SMS."
                ),
            )
        except Exception:
            logger.exception("guest_quote_sms_failed quote_request_id=%s", quote_request.id)

        return Response(self._payload(quote_request), status=status.HTTP_201_CREATED)


# Multipart framing (boundaries, part headers, the session_key field) on top
# of the file itself. Bodies larger than the artwork cap plus this are refused
# from Content-Length before DRF reads or spools them.
GUEST_ARTWORK_MULTIPART_OVERHEAD_BYTES = 64 * 1024


def _guarded_file_response(stored_file, *, filename: str, inline: bool) -> FileResponse:
    """Serve an uploaded file without letting the browser execute it.

    ``inline`` is only honoured by callers after validation; everything else is
    a download. ``nosniff`` stops content sniffing and the sandbox CSP stops a
    document from running script even if it were rendered.
    """
    from common.uploads import CONTENT_TYPES

    extension = os.path.splitext(filename or "")[1].lower().lstrip(".")
    response = FileResponse(
        stored_file,
        as_attachment=not inline,
        filename=filename,
        content_type=CONTENT_TYPES.get(extension, "application/octet-stream"),
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


class GuestArtworkUploadView(APIView):
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser]
    # Audit #9: signed-out uploads (up to 50MB each) are rate-limited per
    # trusted client IP.
    throttle_classes = [AuthScopedRateThrottle]
    throttle_scope = "guest_artwork_upload"

    def post(self, request):
        from common.uploads import ARTWORK

        try:
            declared_length = int(request.META.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            declared_length = 0
        if declared_length > ARTWORK.max_bytes + GUEST_ARTWORK_MULTIPART_OVERHEAD_BYTES:
            return Response(
                {"detail": f"Artwork files must be {ARTWORK.max_mb}MB or smaller."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        serializer = GuestArtworkUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            upload = create_pending_artwork_upload(
                uploaded_file=serializer.validated_data["file"],
                session_key=serializer.validated_data["session_key"],
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(serialize_pending_artwork_upload(request=request, upload=upload), status=status.HTTP_201_CREATED)


class GuestArtworkUploadDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, token):
        upload = get_pending_artwork_for_token(token=token)
        if upload is None:
            return Response({"detail": "Artwork upload not found."}, status=status.HTTP_404_NOT_FOUND)
        if pending_artwork_is_expired(upload):
            delete_pending_artwork(upload)
            return Response({"detail": "Artwork upload expired."}, status=status.HTTP_410_GONE)
        return Response(serialize_pending_artwork_upload(request=request, upload=upload))


class GuestArtworkUploadPreviewView(ForceJSONNegotiationMixin, APIView):
    permission_classes = [AllowAny]

    def get(self, request, token):
        from common.uploads import content_matches_extension, read_head
        from quotes.pending_artwork import IMAGE_PENDING_ARTWORK_EXTENSIONS

        upload = get_pending_artwork_for_token(token=token)
        if upload is None or not upload.file:
            return Response({"detail": "Artwork preview not found."}, status=status.HTTP_404_NOT_FOUND)
        if pending_artwork_is_expired(upload):
            delete_pending_artwork(upload)
            return Response({"detail": "Artwork upload expired."}, status=status.HTTP_410_GONE)
        filename = upload.original_filename or upload.file.name.rsplit("/", 1)[-1]
        extension = os.path.splitext(filename)[1].lower()
        handle = upload.file.open("rb")
        # Audit #9: inline only for a raster image whose stored bytes still
        # match its extension. PDF, AI, EPS and anything unexpected (rows
        # stored before validation existed) are served as a download.
        inline = extension in IMAGE_PENDING_ARTWORK_EXTENSIONS and content_matches_extension(
            read_head(handle), extension
        )
        return _guarded_file_response(handle, filename=filename, inline=inline)


class CalculatorDraftListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsBuyerActor]
    serializer_class = CalculatorDraftReadSerializer

    def get_queryset(self):
        return CalculatorDraft.objects.filter(user=self.request.user).select_related("selected_product")

    def get_serializer_class(self):
        if self.request.method == "POST":
            return CalculatorDraftCreateSerializer
        return CalculatorDraftReadSerializer

    def create(self, request, *args, **kwargs):
        if not is_client(request.user):
            return Response({"detail": "Only client accounts can save quote drafts."}, status=status.HTTP_403_FORBIDDEN)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data
        session_key = validated.get("session_key", "")
        draft = _claim_guest_draft_to_user(session_key=session_key, user=request.user) if session_key else None
        if draft is None:
            draft = save_calculator_draft(
                user=request.user,
                selected_product=validated.get("selected_product"),
                shop=None,
                calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
                intent=CalculatorDraftIntent.SAVE_DRAFT,
                title=validated.get("title", ""),
                calculator_inputs_snapshot=validated["calculator_inputs_snapshot"],
                pricing_snapshot=validated.get("pricing_snapshot"),
                custom_product_snapshot=validated.get("custom_product_snapshot"),
                request_details_snapshot=validated.get("request_details_snapshot"),
                artwork_token=validated.get("artwork_token", ""),
                artwork_filename=validated.get("artwork_filename", ""),
            )
        else:
            draft = update_calculator_draft(
                draft=draft,
                title=validated.get("title", ""),
                shop=None,
                selected_product=validated.get("selected_product"),
                calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
                intent=CalculatorDraftIntent.SAVE_DRAFT,
                calculator_inputs_snapshot=validated["calculator_inputs_snapshot"],
                pricing_snapshot=validated.get("pricing_snapshot"),
                custom_product_snapshot=validated.get("custom_product_snapshot"),
                request_details_snapshot=validated.get("request_details_snapshot"),
                artwork_token=validated.get("artwork_token", ""),
                artwork_filename=validated.get("artwork_filename", ""),
            )
        return Response(CalculatorDraftReadSerializer(draft).data, status=status.HTTP_201_CREATED)


class CalculatorDraftDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = CalculatorDraftReadSerializer

    def get_queryset(self):
        return CalculatorDraft.objects.filter(user=self.request.user)

    def patch(self, request, pk):
        draft = get_object_or_404(CalculatorDraft, pk=pk, user=request.user)
        serializer = CalculatorDraftUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        validated = dict(serializer.validated_data)
        validated.pop("session_key", None)
        try:
            updated = update_calculator_draft(draft=draft, **validated)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CalculatorDraftReadSerializer(updated).data)


class CalculatorDraftSendView(APIView):
    permission_classes = [IsAuthenticated, IsBuyerActor]

    def post(self, request, pk):
        actor = get_actor_role(request.user)
        if not is_client(request.user):
            return Response({"detail": "Use a manager, broker, or admin sourcing endpoint to route drafts to shops."}, status=status.HTTP_403_FORBIDDEN)
        draft = get_object_or_404(CalculatorDraft, pk=pk, user=request.user)
        serializer = CalculatorDraftSendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        request_details_snapshot = serializer.validated_data.get("request_details_snapshot") or {}
        request_details_snapshot["calculator_context"] = CalculatorDraftContext.CLIENT_DASHBOARD
        request_details_snapshot["intent"] = CalculatorDraftIntent.CLIENT_QUOTE_REQUEST
        request_details_snapshot["actor"] = actor
        if "selected_manager_id" in serializer.validated_data:
            request_details_snapshot["selected_manager_id"] = serializer.validated_data.get("selected_manager_id")
        request_details_snapshot["manager_selection_mode"] = serializer.validated_data.get("manager_selection_mode")
        if CANONICAL_PARTNER_ROLE in resolve_user_roles(request.user) and not request_details_snapshot.get("client_id"):
            return _partner_quote_client_error()
        shops: list[Shop] = []
        try:
            _assert_client_route_has_no_shops(route_name="calculator_draft_send", user=request.user, shops=shops)
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        try:
            quote_requests = send_calculator_draft_to_shops(
                draft=draft,
                shops=shops,
                request_details_snapshot=request_details_snapshot,
                caller=request.user,
                traffic_source=traffic_source_from_request(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(QuoteRequestReadSerializer(quote_requests, many=True, context={"request": request}).data, status=status.HTTP_201_CREATED)


class DirectShopDraftSubmitView(APIView):
    permission_classes = [IsAuthenticated, IsBuyerActor]

    def post(self, request, pk):
        if not is_client(request.user):
            return Response({"detail": "Only client accounts can submit direct-shop drafts."}, status=status.HTTP_403_FORBIDDEN)
        draft = get_object_or_404(
            CalculatorDraft.objects.select_related("direct_intake_shop", "direct_intake_shop__owner"),
            pk=pk,
            user=request.user,
        )
        try:
            result = submit_direct_shop_draft(
                draft=draft,
                client=request.user,
                traffic_source=traffic_source_from_request(request),
            )
        except ExistingBrokerRequired as exc:
            return Response(exc.payload, status=status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except ValidationError as exc:
            return Response({"detail": "; ".join(getattr(exc, "messages", [str(exc)]))}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "quote_request_id": result.quote_request.id,
                "production_option_id": result.production_option.id,
                "quote_id": result.quote.id,
                "payment": PaymentSerializer(result.payment, context={"request": request}).data,
                "next_action": "initiate_payment",
            },
            status=status.HTTP_201_CREATED,
        )


class RecommendedPrintManagerListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = IntakeRecommendedManagerQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        payload = _build_recommended_manager_payloads(
            request=request,
            current_user=request.user,
            product_type=str(serializer.validated_data["product_type"]).strip().lower(),
            quantity=serializer.validated_data["quantity"],
            paper_gsm=serializer.validated_data.get("paper_gsm"),
            size=serializer.validated_data.get("size", ""),
        )
        payload["results"] = RecommendedPrintManagerSerializer(payload["results"], many=True).data
        return Response(payload)


class PublicRecommendedPrintManagerListView(APIView):
    """Anonymous social proof for the marketing homepage.

    Same ranking as the authenticated intake endpoint but with manager
    surnames masked so we never expose real identities to anonymous visitors.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        serializer = IntakeRecommendedManagerQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        payload = _build_recommended_manager_payloads(
            request=request,
            current_user=request.user,
            product_type=str(serializer.validated_data["product_type"]).strip().lower(),
            quantity=serializer.validated_data["quantity"],
            paper_gsm=serializer.validated_data.get("paper_gsm"),
            size=serializer.validated_data.get("size", ""),
        )
        for row in payload["results"]:
            row["display_name"] = _mask_manager_name(str(row.get("display_name") or ""))
            row["brand_name"] = row["display_name"]
        payload["results"] = RecommendedPrintManagerSerializer(payload["results"], many=True).data
        return Response(payload)


FEATURED_MANAGER_MINIMUM = 3


def _featured_manager_rows(request=None) -> list[dict[str, object]]:
    """LAW 14: only verified, opted-in managers with a complete public profile.

    Route-level independence from the intake ranking above is deliberate: no score, no
    job counts, no prices, no ratings, no shops or printers - four fields and nothing else.
    """
    from accounts.models import User as AccountsUser, UserProfile

    profiles = (
        UserProfile.objects.select_related("user")
        .filter(
            manager_verified=True,
            manager_public_opt_in=True,
            user__is_active=True,
            user__role__in=[AccountsUser.Role.BROKER, AccountsUser.Role.PARTNER],
        )
    )
    rows: list[dict[str, object]] = []
    for profile in profiles:
        first_name = str(profile.user.first_name or "").strip()
        if not first_name:
            first_name = (str(profile.user.name or "").strip().split() or [""])[0]
        photo = absolute_media_url(request, getattr(profile, "manager_photo", None)) or ""
        if not photo:
            photo = absolute_media_url(request, getattr(profile, "avatar", "")) or ""
        speciality = str(profile.manager_speciality or "").strip()
        if not first_name or not photo or not speciality:
            continue
        rows.append(
            {
                "first_name": first_name,
                "photo": photo,
                "speciality": speciality,
                "verified": True,
            }
        )
    return rows


class PublicFeaturedManagersView(APIView):
    """LAW 14-16: the homepage's featured managers.

    Manually verified + opted in with a photo + public profile, four fields only, random
    order on every request, and nothing at all below three qualifying managers.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        rows = _featured_manager_rows(request=request)
        if len(rows) < FEATURED_MANAGER_MINIMUM:
            return Response({"results": [], "count": 0})
        random.shuffle(rows)
        response = Response({"results": rows, "count": len(rows)})
        response["Cache-Control"] = "no-store"
        return response


class PublicStatsView(APIView):
    """GET /api/public/stats/ — honest platform counters for the homepage.

    Real counts only, computed live (cached two minutes): LAW-14 featured
    print managers, public print shops, and managed jobs completed.
    Zero is a valid, honest answer — the homepage hides a counter rather
    than inventing one.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        from django.core.cache import cache

        cached = cache.get("public-platform-stats:v1")
        if cached is not None:
            return Response(cached)
        from jobs.choices import ManagedJobStatus
        from jobs.models import ManagedJob
        from shops.models import Shop

        payload = {
            "print_managers": len(_featured_manager_rows(request=request)),
            "print_shops": Shop.objects.filter(is_active=True, is_public=True).count(),
            "jobs_completed": ManagedJob.objects.filter(status=ManagedJobStatus.COMPLETED).count(),
        }
        cache.set("public-platform-stats:v1", payload, timeout=120)
        return Response(payload)


class IntakeSubmitView(APIView):
    permission_classes = [IsAuthenticated, IsBuyerActor]

    def post(self, request):
        if not is_client(request.user):
            logger.warning(
                "permission_denied gate=intake_client path=%s user_id=%s reason=not_client",
                request.path, getattr(request.user, "pk", None),
            )
            return Response({"detail": "Only client accounts can submit intake requests."}, status=status.HTTP_403_FORBIDDEN)
        serializer = IntakeSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        draft_id = validated.get("draft_id")
        session_key = (validated.get("session_key") or "").strip()
        if draft_id:
            draft = get_object_or_404(CalculatorDraft, pk=draft_id, user=request.user)
        elif session_key:
            # Guest-quote persistence: the browser's stable draft key finds the
            # draft it already built (guest-saved or claimed at sign-up). A
            # SENT draft falls into the already-submitted branch below instead
            # of creating a duplicate request on retry/refresh/double-submit.
            # The key is KEPT on claim (unlike register-claim) so that retry
            # lookup keeps working; the lookup is scoped to this user.
            draft = (
                CalculatorDraft.objects.filter(guest_session_key=session_key)
                .filter(Q(user=request.user) | Q(user__isnull=True))
                .order_by("-updated_at", "-created_at")
                .first()
            )
            if draft is not None and draft.user_id is None:
                draft.user = request.user
                draft.calculator_context = CalculatorDraftContext.CLIENT_DASHBOARD
                draft.intent = CalculatorDraftIntent.SAVE_DRAFT
                draft.save(update_fields=["user", "calculator_context", "intent", "updated_at"])
            if draft is None:
                draft = save_calculator_draft(
                    user=request.user,
                    guest_session_key=session_key,
                    title=validated.get("title", ""),
                    calculator_inputs_snapshot=validated["calculator_inputs_snapshot"],
                    pricing_snapshot=validated.get("pricing_snapshot"),
                    request_details_snapshot=validated.get("request_details_snapshot"),
                    artwork_token=validated.get("artwork_token", ""),
                    artwork_filename=validated.get("artwork_filename", ""),
                    calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
                    intent=CalculatorDraftIntent.SAVE_DRAFT,
                )
        else:
            draft = save_calculator_draft(
                user=request.user,
                title=validated.get("title", ""),
                calculator_inputs_snapshot=validated["calculator_inputs_snapshot"],
                pricing_snapshot=validated.get("pricing_snapshot"),
                request_details_snapshot=validated.get("request_details_snapshot"),
                artwork_token=validated.get("artwork_token", ""),
                artwork_filename=validated.get("artwork_filename", ""),
                calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
                intent=CalculatorDraftIntent.SAVE_DRAFT,
            )

        # A draft that already produced a quote request is a completed intake.
        # Sign-up completion and dashboard entry can race each other, so return
        # the same request instead of failing with a "draft was already sent".
        if draft.status == CalculatorDraftStatus.SENT:
            existing_request = (
                draft.generated_requests.filter(
                    Q(created_by=request.user) | Q(on_behalf_of=request.user)
                )
                .select_related("assigned_manager")
                .order_by("created_at", "id")
                .first()
            )
            if existing_request is not None:
                manager = existing_request.assigned_manager
                existing_ticket_reference = (
                    getattr(existing_request, "ticket_reference", "")
                    or existing_request.request_reference
                    or ""
                )
                return Response(
                    {
                        "intake_id": existing_request.id,
                        "intake_reference": existing_ticket_reference,
                        "ticket_reference": existing_ticket_reference,
                        "ticket_id": existing_ticket_reference,
                        "manager_name": (
                            getattr(manager, "name", "")
                            or getattr(manager, "email", "")
                            or "Printy"
                        ),
                        "expected_response_by": (
                            existing_request.expected_manager_response_by.isoformat()
                            if existing_request.expected_manager_response_by is not None
                            else None
                        ),
                        "already_submitted": True,
                    },
                    status=status.HTTP_200_OK,
                )

        request_details_snapshot = dict(validated.get("request_details_snapshot") or draft.request_details_snapshot or {})
        request_details_snapshot["calculator_context"] = CalculatorDraftContext.CLIENT_DASHBOARD
        request_details_snapshot["intent"] = CalculatorDraftIntent.CLIENT_QUOTE_REQUEST
        request_details_snapshot["selected_manager_id"] = validated.get("selected_manager_id")
        request_details_snapshot["manager_selection_mode"] = validated.get("manager_selection_mode")
        if validated.get("artwork_reference"):
            request_details_snapshot["artwork_reference"] = validated.get("artwork_reference")
        if validated.get("artwork_token"):
            request_details_snapshot["artwork_token"] = validated.get("artwork_token")
        if validated.get("artwork_filename"):
            request_details_snapshot["artwork_filename"] = validated.get("artwork_filename")
        if validated.get("artwork_token") and validated.get("artwork_token") != draft.artwork_token:
            draft = update_calculator_draft(
                draft=draft,
                artwork_token=validated.get("artwork_token", ""),
                artwork_filename=validated.get("artwork_filename", ""),
                calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
                intent=CalculatorDraftIntent.SAVE_DRAFT,
            )
        shops: list[Shop] = []
        try:
            _assert_client_route_has_no_shops(route_name="intake_submit", user=request.user, shops=shops)
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        try:
            quote_requests = send_calculator_draft_to_shops(
                draft=draft,
                shops=shops,
                request_details_snapshot=request_details_snapshot,
                caller=request.user,
                traffic_source=traffic_source_from_request(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        quote_request = quote_requests[0]
        manager_name = (
            getattr(getattr(quote_request, "assigned_manager", None), "name", "")
            or getattr(getattr(quote_request, "assigned_manager", None), "email", "")
            or "Printy"
        )
        expected = quote_request.expected_manager_response_by
        from quotes.manager_response import awaiting_manager_match

        # The 201 response MUST carry the Job Ticket reference: without it
        # the frontend has no identifier to fetch the just-created ticket
        # with (GET /api/tickets/<reference>/), which surfaced as
        # "Job ticket not found" immediately after creation. The
        # already-submitted (200) branch above always returned it; the 201
        # branch did not.
        ticket_reference = (
            getattr(quote_request, "ticket_reference", "")
            or quote_request.request_reference
            or ""
        )
        return Response(
            {
                "intake_id": quote_request.id,
                "intake_reference": ticket_reference,
                "ticket_reference": ticket_reference,
                "ticket_id": ticket_reference,
                "manager_name": manager_name,
                # Real enforced deadline when a manager was assigned one;
                # None in the matching queue (no promise made).
                "expected_response_by": expected.isoformat() if expected is not None else None,
                "awaiting_manager_match": awaiting_manager_match(quote_request),
            },
            status=status.HTTP_201_CREATED,
        )


class QuoteRequestArtworkView(APIView):
    """Read or declare the artwork state on a live quote request.

    Files themselves use the existing request-attachments endpoint. This view
    records the buyer telling Printy the manager/printer already holds the
    artwork, so the manager sees a real reference instead of an empty panel.
    """

    permission_classes = [IsAuthenticated]

    _CLOSED_STATUSES = {
        QuoteStatus.ACCEPTED,
        QuoteStatus.REJECTED,
        QuoteStatus.EXPIRED,
        QuoteStatus.CLOSED,
        QuoteStatus.CANCELLED,
    }

    def _get_request(self, request, quote_request_pk):
        return get_object_or_404(QuoteRequest, pk=quote_request_pk)

    def _is_buyer(self, quote_request, user):
        return quote_request.created_by_id == user.id or quote_request.on_behalf_of_id == user.id

    def _is_manager(self, quote_request, user):
        if user.is_staff:
            return True
        if quote_request.assigned_manager_id == user.id:
            return True
        if getattr(quote_request, "created_by_manager_id", None) == user.id:
            return True
        return bool(quote_request.shop_id and quote_request.shop.owner_id == user.id)

    def get(self, request, quote_request_pk):
        quote_request = self._get_request(request, quote_request_pk)
        if not (
            self._is_buyer(quote_request, request.user)
            or quote_request.assigned_manager_id == request.user.id
            or request.user.is_staff
        ):
            return Response({"detail": "Not authorized."}, status=status.HTTP_403_FORBIDDEN)
        return Response(build_request_artwork_payload(quote_request, request))

    def post(self, request, quote_request_pk):
        quote_request = self._get_request(request, quote_request_pk)
        from quotes.artwork_review import (
            approve_artwork,
            mark_manager_holds,
            mark_pending,
            request_changes,
        )

        is_manager_action = self._is_manager(quote_request, request.user) and bool(
            str(request.data.get("action") or "").strip()
        )
        if is_manager_action:
            if has_role(request.user, "partner"):
                blocked = manager_verification_block(request.user)
                if blocked is not None:
                    return blocked
            action = str(request.data.get("action") or "").strip().lower()
            note = str(request.data.get("note") or request.data.get("reason") or "").strip()[:500]
            attachment_id = request.data.get("attachment_id")
            try:
                attachment_id = int(attachment_id) if attachment_id not in (None, "") else None
                if action in {"approve", "accept_claim"}:
                    approve_artwork(
                        quote_request,
                        actor=request.user,
                        attachment_id=attachment_id,
                        note=note,
                    )
                elif action in {"manager_holds", "hold"}:
                    mark_manager_holds(quote_request, actor=request.user, note=note)
                elif action in {"request_changes", "changes_requested"}:
                    request_changes(quote_request, actor=request.user, note=note)
                else:
                    return Response(
                        {"detail": "Choose 'approve', 'manager_holds' or 'request_changes'."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except (TypeError, ValueError):
                return Response(
                    {"detail": "That artwork version is not valid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except ValidationError as exc:
                return Response(
                    {"detail": "; ".join(exc.messages)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return Response(build_request_artwork_payload(quote_request, request))

        if not self._is_buyer(quote_request, request.user):
            return Response(
                {"detail": "Only the client or the assigned manager can manage artwork for this request."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if quote_request.status in self._CLOSED_STATUSES:
            return Response(
                {"detail": "Artwork can no longer be changed after a quote is accepted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        state = str(request.data.get("state") or "").strip()
        if state != "with_manager":
            return Response(
                {"state": ["Choose 'with_manager' or upload a file."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        snapshot = dict(quote_request.request_snapshot or {})
        snapshot["artwork_claim"] = {
            "state": "with_manager",
            "message": str(request.data.get("message") or "").strip()[:500],
            "declared_by_id": request.user.id,
            "declared_at": timezone.now().isoformat(),
        }
        quote_request.request_snapshot = snapshot
        quote_request.save(update_fields=["request_snapshot", "updated_at"])
        from notifications.fanout import emit_event

        emit_event(
            "artwork_claim_created",
            quote_request=quote_request,
            actor=request.user,
            extra={"cycle": f"request-claim:{snapshot['artwork_claim'].get('declared_at') or ''}"},
        )
        mark_pending(quote_request, None)
        return Response(build_request_artwork_payload(quote_request, request))


class PartnerQuotePreviewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not has_capability(request.user, "can_source_jobs"):
            return Response({"detail": "You cannot create partner quotes."}, status=status.HTTP_403_FORBIDDEN)
        serializer = PartnerQuotePreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            payload = build_partner_quote_preview(
                pricing_snapshot=serializer.validated_data["pricing_snapshot"],
                shop=serializer.validated_data["shop"],
                partner_markup=serializer.validated_data["partner_markup"],
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(payload)


class PartnerProductionMatchView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _can_source_calculator_production(request.user):
            return Response({"detail": "You cannot access production matches."}, status=status.HTTP_403_FORBIDDEN)
        route_error = _validate_source_production_route(request.data)
        if route_error:
            return Response({"detail": route_error}, status=status.HTTP_400_BAD_REQUEST)
        serializer = CalculatorConfigPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = build_partner_production_matches(serializer.validated_data)
        return Response(PartnerProductionMatchResponseSerializer(payload).data)


class ProductionOptionCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _can_source_calculator_production(request.user):
            return Response({"detail": "You cannot create production options."}, status=status.HTTP_403_FORBIDDEN)
        serializer = ProductionOptionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            option = create_production_option_from_calculator(
                created_by=request.user,
                **serializer.validated_data,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ProductionOptionReadSerializer(option).data, status=status.HTTP_201_CREATED)


class PartnerQuoteCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not has_capability(request.user, "can_source_jobs"):
            return Response({"detail": "You cannot create partner quotes."}, status=status.HTTP_403_FORBIDDEN)
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        serializer = PartnerQuoteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not serializer.validated_data.get("save_as_draft") and serializer.validated_data.get("client_user") is None:
            return _partner_quote_client_error()
        try:
            payload = create_partner_quote(
                partner_user=request.user,
                shop=serializer.validated_data["shop"],
                client_user=serializer.validated_data.get("client_user"),
                client_name=serializer.validated_data.get("client_name", ""),
                client_email=serializer.validated_data.get("client_email", ""),
                client_phone=serializer.validated_data.get("client_phone", ""),
                client_company=serializer.validated_data.get("client_company", ""),
                calculator_inputs_snapshot=serializer.validated_data["calculator_inputs_snapshot"],
                pricing_snapshot=serializer.validated_data["pricing_snapshot"],
                partner_markup=serializer.validated_data["partner_markup"],
                title=serializer.validated_data.get("title", ""),
                note=serializer.validated_data.get("note", ""),
                save_as_draft=serializer.validated_data.get("save_as_draft", False),
                traffic_source=traffic_source_from_request(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "quote_request_id": payload["quote_request"].id,
                "quote": QuoteResponseReadSerializer(payload["quote"], context={"request": request}).data,
                "partner_preview": payload["preview"],
                "status": payload["quote_request"].status,
            },
            status=status.HTTP_201_CREATED,
        )


class PartnerQuoteListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not has_capability(request.user, "can_source_jobs"):
            return Response({"detail": "You cannot access partner quotes."}, status=status.HTTP_403_FORBIDDEN)
        responses = Quote.objects.filter(
            created_by=request.user,
            quote_request__request_snapshot__quote_source="partner_quote_builder",
        ).select_related("quote_request", "shop").order_by("-created_at")
        payload = []
        for response in responses:
            request_snapshot = getattr(response.quote_request, "request_snapshot", {}) or {}
            payload.append(
                {
                    "id": response.id,
                    "quote_request_id": response.quote_request_id,
                    # LAW 37-41: first name only until escrow/origin.
                    "client_name": (
                        response.quote_request.customer_name
                        if manager_can_see_client_identity(request.user, quote_request=response.quote_request)
                        else first_name_from_text(response.quote_request.customer_name)
                    ),
                    "shop_name": response.shop.name if response.shop_id else "",
                    "status": response.status,
                    "total": str(response.total) if response.total is not None else None,
                    "partner_markup": request_snapshot.get("partner_markup"),
                    "partner_brand_name": request_snapshot.get("partner_brand_name"),
                    "share_token": response.share_links.first().token if response.share_links.exists() else None,
                    "created_at": response.created_at,
                }
            )
        return Response(payload)


class BuyerQuotesListView(APIView):
    """Unified 'my quotes' feed for a buyer dashboard.

    Returns the authenticated client's own calculator drafts (not yet sent)
    and already-submitted quote requests in one list, ordered by law 7.5
    (section, then needs_attention, then newest first).
    Each item is tagged ``item_type`` ("draft" | "quote_request") so the
    frontend can render the two kinds together. Drafts that already produced
    a quote request are omitted — the request itself represents them.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not is_client(request.user):
            return Response(
                {"detail": "Only client accounts have a buyer quotes list."},
                status=status.HTTP_403_FORBIDDEN,
            )
        drafts = (
            CalculatorDraft.objects.filter(user=request.user)
            .select_related("selected_product")
            .exclude(generated_requests__isnull=False)
        )
        requests = QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(on_behalf_of=request.user)
        ).select_related(
            "source_draft", "assigned_manager", "created_by", "on_behalf_of"
        ).prefetch_related("quotes", "managed_jobs", "attachments", "items")

        draft_items = []
        for draft in drafts:
            draft_step = resolve_quote_next_step(
                calculator_draft=draft, viewer_role="buyer"
            )
            draft_items.append(
                {
                    "item_type": "draft",
                    "draft": CalculatorDraftReadSerializer(draft, context={"request": request}).data,
                    "section": "unresponded",
                    "section_label": "Unresponded / sent",
                    "needs_attention": True,
                    "muted": False,
                    "next_step": draft_step,
                    "attention": build_attention(draft, "buyer", draft_step),
                    "created_at": draft.created_at,
                    "updated_at": draft.updated_at,
                }
            )
        request_items = []
        request_rows = list(requests)
        read_states = read_map(
            viewer=request.user,
            item_type=READ_STATE_QUOTE_REQUEST,
            item_ids=[qr.id for qr in request_rows],
        )
        for qr in request_rows:
            serialized = QuoteRequestReadSerializer(qr, context={"request": request}).data
            ticket = build_ticket(qr, viewer_role="buyer", viewer_user=request.user)
            serialized = dict(serialized)
            serialized["ticket"] = ticket
            latest_response, _latest_status = _latest_quote_for_request(qr)
            request_step = resolve_quote_next_step(
                quote_request=qr, viewer_role="buyer"
            )
            request_items.append(
                {
                    "item_type": "quote_request",
                    "quote_request": serialized,
                    "ticket": ticket,
                    **quote_flags(
                        request_status=serialized.get("status") or qr.status,
                        latest_response_status=getattr(latest_response, "status", ""),
                        viewer_role="client",
                    ),
                    "next_step": request_step,
                    "attention": build_attention(qr, "buyer", request_step),
                    **read_fields(read_states.get(qr.id)),
                    "created_at": qr.created_at,
                    "updated_at": qr.updated_at,
                }
            )
        items = draft_items + request_items
        return Response(order_quotes(items))


class QuoteRequestListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        customer_requests = QuoteRequest.objects.filter(
            Q(created_by=request.user) | Q(assigned_manager=request.user)
        )
        managed_shop_ids = list(
            Shop.objects.filter(owner=request.user).values_list("id", flat=True)
        )
        shop_requests = QuoteRequest.objects.filter(shop_id__in=managed_shop_ids)
        combined = (customer_requests | shop_requests).distinct().select_related("shop", "source_draft", "assigned_manager", "created_by_manager").order_by("-created_at")
        return Response(QuoteRequestReadSerializer(combined, many=True, context={"request": request}).data)


class QuoteRequestDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        quote_request = get_object_or_404(
            QuoteRequest.objects.select_related("shop", "source_draft", "assigned_manager"),
            pk=pk,
        )
        is_owner = quote_request.created_by_id == request.user.id
        is_assigned_manager = quote_request.assigned_manager_id == request.user.id
        can_manage = bool(quote_request.shop_id and can_manage_quotes(quote_request.shop, request.user))
        if not is_owner and not is_assigned_manager and not can_manage:
            return Response({"detail": "You cannot access this quote request."}, status=status.HTTP_403_FORBIDDEN)
        return Response(QuoteRequestReadSerializer(quote_request, context={"request": request}).data)


class QuoteResponseListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, request_id):
        quote_request = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=request_id)
        is_owner = quote_request.created_by_id == request.user.id
        is_assigned_manager = quote_request.assigned_manager_id == request.user.id
        can_manage = bool(quote_request.shop_id and can_manage_quotes(quote_request.shop, request.user))
        if not is_owner and not is_assigned_manager and not can_manage:
            return Response({"detail": "You cannot access responses for this quote request."}, status=status.HTTP_403_FORBIDDEN)
        responses = quote_request.quotes.order_by("-created_at")
        if (is_owner or is_assigned_manager) and not can_manage:
            responses = responses.exclude(status=QuoteOfferStatus.PENDING)
        return Response(QuoteResponseReadSerializer(responses, many=True, context={"request": request}).data)

    def post(self, request, request_id):
        quote_request = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=request_id)
        if not quote_request.shop_id or not can_manage_quotes(quote_request.shop, request.user):
            return Response({"detail": "You cannot respond to quote requests for this shop."}, status=status.HTTP_403_FORBIDDEN)
        serializer = QuoteResponseCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        response = create_quote_response(
            quote_request=quote_request,
            shop=quote_request.shop,
            user=request.user,
            status=serializer.validated_data["status"],
            response_snapshot=serializer.validated_data["response_snapshot"],
            revised_pricing_snapshot=serializer.validated_data.get("revised_pricing_snapshot"),
            total=serializer.validated_data.get("total"),
            note=serializer.validated_data.get("note", ""),
            turnaround_days=serializer.validated_data.get("turnaround_days"),
        )
        return Response(QuoteResponseReadSerializer(response, context={"request": request}).data, status=status.HTTP_201_CREATED)


class QuoteResponseDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        response = get_object_or_404(Quote.objects.select_related("quote_request", "shop"), pk=pk)
        is_owner = response.quote_request.created_by_id == request.user.id
        can_manage = can_manage_quotes(response.shop, request.user)
        if not is_owner and not can_manage:
            return Response({"detail": "You cannot access this quote response."}, status=status.HTTP_403_FORBIDDEN)
        return Response(QuoteResponseReadSerializer(response, context={"request": request}).data)

    def patch(self, request, pk):
        response = get_object_or_404(Quote.objects.select_related("quote_request", "shop"), pk=pk)
        if not can_manage_quotes(response.shop, request.user):
            return Response({"detail": "You cannot update this quote response."}, status=status.HTTP_403_FORBIDDEN)
        serializer = QuoteResponseUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        if "status" not in serializer.validated_data:
            return Response({"detail": "status is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            updated = update_quote_response(response=response, **serializer.validated_data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(QuoteResponseReadSerializer(updated, context={"request": request}).data)


class ShopHomeDashboardView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, shop_slug=None):
        if shop_slug:
            shop = get_object_or_404(Shop, slug=shop_slug)
        else:
            shop = Shop.objects.filter(owner=request.user).order_by("id").first()
        if not shop or not can_manage_quotes(shop, request.user):
            return Response({"detail": "No accessible shop dashboard."}, status=status.HTTP_403_FORBIDDEN)

        latest_response = Quote.objects.filter(
            quote_request_id=OuterRef("pk")
        ).order_by("-created_at", "-id")
        received = QuoteRequest.objects.filter(shop=shop).select_related("source_draft").annotate(
            latest_response_id=Subquery(latest_response.values("id")[:1]),
            latest_response_reference=Subquery(latest_response.values("quote_reference")[:1]),
            latest_response_status=Subquery(latest_response.values("status")[:1]),
            latest_response_total=Subquery(latest_response.values("total")[:1]),
            latest_response_created_at=Subquery(latest_response.values("created_at")[:1]),
            latest_response_sent_at=Subquery(latest_response.values("sent_at")[:1]),
        )
        status_buckets = received.aggregate(
            pending=Count("id", filter=Q(latest_response_status__isnull=True) | Q(latest_response_status="pending")),
            modified=Count("id", filter=Q(latest_response_status="modified")),
            accepted=Count("id", filter=Q(latest_response_status="accepted")),
            rejected=Count("id", filter=Q(latest_response_status="rejected")),
        )
        responded_requests = received.exclude(latest_response_id__isnull=True)
        response_durations_hours = []
        for request_row in responded_requests:
            response_at = getattr(request_row, "latest_response_sent_at", None) or getattr(request_row, "latest_response_created_at", None)
            created_at = getattr(request_row, "created_at", None)
            if not response_at or not created_at:
                continue
            response_durations_hours.append(max((response_at - created_at).total_seconds(), 0) / 3600)

        average_response_hours = (
            round(sum(response_durations_hours) / len(response_durations_hours), 2)
            if response_durations_hours
            else None
        )
        stale_requests_count = received.filter(
            latest_response_id__isnull=True,
            created_at__lt=timezone.now() - timezone.timedelta(hours=24),
        ).count()

        return Response(
            {
                "shop": {"id": shop.id, "name": shop.name, "slug": shop.slug},
                "new_quote_requests": received.count(),
                "received_quote_requests": received.count(),
                "pending_responses_count": status_buckets["pending"],
                "responded_requests_count": responded_requests.count(),
                "accepted_quotes_count": status_buckets["accepted"],
                "average_response_hours": average_response_hours,
                "stale_requests_count": stale_requests_count,
                "status_counts": {
                    "pending": status_buckets["pending"],
                    "modified": status_buckets["modified"],
                    "responded": responded_requests.count(),
                    "accepted": status_buckets["accepted"],
                    "rejected": status_buckets["rejected"],
                },
                "recent_requests": DashboardQuoteRequestSummarySerializer(
                    received.order_by("-created_at")[:10],
                    many=True,
                    context={"request": request},
                ).data,
            }
        )


class GuestQuoteRequestView(APIView):
    """
    DEPRECATED: public shop routing is disabled.
    """

    permission_classes = [AllowAny]
    throttle_classes = [GuestQuoteRequestThrottle]

    def post(self, request):
        return Response(
            {
                "detail": "Public shop routing is disabled. Use /api/intake/submit/ from an authenticated client flow.",
                "forbidden_fields": ["shop_ids", "shops", "shop", "selected_shop", "selected_shop_ids"],
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

class ClientQuoteRequestDetailView(generics.RetrieveAPIView):
    """
    Client-specific detail view for a quote request.
    Returns full job details + all shop responses for comparison.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = ClientQuoteRequestDetailSerializer

    def get_queryset(self):
        return QuoteRequest.objects.filter(
            Q(created_by=self.request.user) | Q(on_behalf_of=self.request.user)
        ).select_related(
            "shop", "source_draft"
        ).prefetch_related(
            "items__product", "items__paper", "items__finishings__finishing_rate",
            "attachments", "quotes__shop", "quotes__messages__sender"
        )

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        read_at = mark_read(viewer=request.user, item_type=READ_STATE_QUOTE_REQUEST, item_id=instance.id)
        return Response({**serializer.data, **read_fields(read_at)})


class ClientResponseListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        responses = Quote.objects.filter(
            Q(quote_request__created_by=request.user) | Q(quote_request__on_behalf_of=request.user),
        ).exclude(
            status=QuoteOfferStatus.PENDING,
        ).exclude(
            client_quote_status="superseded",
        ).select_related(
            "quote_request", "shop",
        ).prefetch_related(
            "messages",
            Prefetch("payments", queryset=Payment.objects.order_by("-created_at", "-id")),
        ).order_by("-updated_at", "-created_at")
        data = ClientResponseListItemSerializer(responses, many=True, context={"request": request}).data
        rows = []
        read_states = read_map(
            viewer=request.user,
            item_type=READ_STATE_QUOTE_REQUEST,
            item_ids=[response.quote_request_id for response in responses],
        )
        for response, serialized in zip(responses, data):
            serialized = dict(serialized)
            serialized.update(
                quote_flags(
                    request_status=getattr(response.quote_request, "status", ""),
                    latest_response_status=getattr(response, "status", ""),
                    viewer_role="client",
                )
            )
            serialized.update(read_fields(read_states.get(response.quote_request_id)))
            rows.append(serialized)
        return Response(order_quotes(rows))


class ClientResponseAcknowledgeView(APIView):
    """Buyer acknowledges a manager price update so payment may start (law 2.3)."""

    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        quote = get_object_or_404(
            Quote.objects.select_related("quote_request").filter(
                Q(quote_request__created_by=request.user) | Q(quote_request__on_behalf_of=request.user)
            ),
            pk=response_id,
        )
        if quote.client_quote_status == "superseded":
            return Response(
                {"detail": "This offer was replaced by a newer revision. Refresh and review the latest offer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from quotes.overrides import acknowledge_price_update

        acknowledge_price_update(quote_request=quote.quote_request, user=request.user)
        return Response({"status": "acknowledged"})


class ClientResponseDateAcknowledgeView(APIView):
    """Buyer acknowledges a manager due-date change so it takes effect (law 6.5).

    Mirrors the price-update acknowledgement: the change is visible with old and
    new dates and only becomes the effective date once the buyer acknowledges.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        quote = get_object_or_404(
            Quote.objects.select_related("quote_request").filter(
                Q(quote_request__created_by=request.user) | Q(quote_request__on_behalf_of=request.user)
            ),
            pk=response_id,
        )
        if quote.client_quote_status == "superseded":
            return Response(
                {"detail": "This offer was replaced by a newer revision. Refresh and review the latest offer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from jobs.timing_services import acknowledge_date_update

        revision = acknowledge_date_update(quote_request=quote.quote_request, user=request.user)
        return Response(
            {
                "status": "acknowledged",
                "due_date": quote.quote_request.due_date,
                "revision_id": getattr(revision, "id", None),
            }
        )


class ClientResponseAcceptView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        quote = get_object_or_404(
            Quote.objects.select_related("quote_request", "shop", "shop__owner").filter(
                Q(quote_request__created_by=request.user) | Q(quote_request__on_behalf_of=request.user)
            ),
            pk=response_id,
        )
        if quote.client_quote_status == "superseded":
            return Response(
                {"detail": "This offer was replaced by a newer revision. Refresh and review the latest offer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if quote.is_expired:
            expire_quote(quote=quote)
            return Response(
                {"detail": "This quote has expired. Please request a new quote from your print manager."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if quote.status not in (QuoteOfferStatus.SENT, QuoteOfferStatus.REVISED, QuoteOfferStatus.MODIFIED):
            return Response({"detail": "Only sent or revised quotes can be accepted."}, status=status.HTTP_400_BAD_REQUEST)
        quote_request = quote.quote_request
        if quote_request.status in (QuoteStatus.REJECTED, QuoteStatus.CANCELLED, QuoteStatus.EXPIRED, QuoteStatus.CLOSED):
            return Response({"detail": "This request can no longer be accepted."}, status=status.HTTP_400_BAD_REQUEST)
        # accept_quote_for_payment refuses this too, but by then the messages are sent.
        if quote_request.price_updated or quote_request.date_updated:
            changed = "price" if quote_request.price_updated else "ready date"
            return Response(
                {
                    "detail": f"Your manager changed the {changed}. Please confirm the change before you accept.",
                    "code": "change_not_acknowledged",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        counterpart, counterpart_role = _client_counterpart(quote)
        with transaction.atomic():
            quote.status = QuoteOfferStatus.ACCEPTED
            quote.accepted_at = now
            quote.rejected_at = None
            quote.rejection_reason = ""
            quote.rejection_message = ""
            quote.save(
                update_fields=[
                    "status",
                    "accepted_at",
                    "rejected_at",
                    "rejection_reason",
                    "rejection_message",
                    "updated_at",
                ]
            )
            quote_request.status = QuoteStatus.CLOSED
            quote_request.save(update_fields=["status", "updated_at"])
            Quote.objects.filter(
                quote_request=quote_request,
            ).exclude(
                pk=quote.pk,
            ).exclude(
                status=QuoteOfferStatus.PENDING,
            ).update(
                status=QuoteOfferStatus.REJECTED,
                rejected_at=now,
                rejection_reason="Superseded by accepted quote",
                rejection_message="A newer quote for this request was accepted.",
                updated_at=now,
            )

            sibling_requests = list(_broadcast_group_requests(quote_request))
            sibling_request_ids = [item.id for item in sibling_requests if item.id != quote_request.id]
            if sibling_request_ids:
                QuoteRequest.objects.filter(pk__in=sibling_request_ids).update(status=QuoteStatus.CLOSED, updated_at=now)
                Quote.objects.filter(
                    quote_request_id__in=sibling_request_ids,
                ).exclude(
                    pk=quote.pk,
                ).exclude(
                    status=QuoteOfferStatus.PENDING,
                ).update(
                    status=QuoteOfferStatus.REJECTED,
                    rejected_at=now,
                    rejection_reason="Not selected",
                    rejection_message="Another quote was accepted.",
                    updated_at=now,
                )

            create_quote_message(
                quote_request=quote_request,
                quote=quote,
                sender=request.user,
                recipient=counterpart,
                recipient_email=getattr(counterpart, "email", ""),
                sender_role=QuoteRequestMessage.SenderRole.CLIENT,
                recipient_role=counterpart_role,
                message_kind=QuoteRequestMessage.MessageKind.STATUS,
                message_type=QuoteRequestMessage.MessageType.QUOTE_ACCEPTED,
                direction=QuoteRequestMessage.Direction.INBOUND,
                subject="Quote accepted by your client",
                body="Your quote was accepted in Printy.",
                metadata={"quote_status": QuoteOfferStatus.ACCEPTED},
                send_email_copy=bool(getattr(counterpart, "email", "")),
                create_failure_notice=True,
            )
            create_quote_message(
                quote_request=quote_request,
                quote=quote,
                sender=request.user,
                recipient=request.user,
                recipient_email=getattr(request.user, "email", ""),
                sender_role=QuoteRequestMessage.SenderRole.CLIENT,
                recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
                message_kind=QuoteRequestMessage.MessageKind.STATUS,
                message_type=QuoteRequestMessage.MessageType.QUOTE_ACCEPTED,
                direction=QuoteRequestMessage.Direction.OUTBOUND,
                subject="Accepted quote in Printy",
                body="You accepted this quote in Printy.",
                metadata={"quote_status": QuoteOfferStatus.ACCEPTED},
            )
            quote, payment = accept_quote_for_payment(quote=quote, accepted_by=request.user)

        return Response(
            {
                "id": quote.id,
                "request_id": quote_request.id,
                "status": "accepted",
                "accepted_at": quote.accepted_at,
                "payment_id": payment.id,
                "payment_status": payment.status,
                "message": "Quote accepted successfully.",
            }
        )


class ClientResponseRejectView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        quote = get_object_or_404(
            Quote.objects.select_related("quote_request", "shop", "shop__owner").filter(
                Q(quote_request__created_by=request.user) | Q(quote_request__on_behalf_of=request.user)
            ),
            pk=response_id,
        )
        if quote.client_quote_status == "superseded":
            return Response(
                {"detail": "This offer was replaced by a newer revision. Refresh and review the latest offer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = ClientResponseRejectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if quote.status == QuoteOfferStatus.ACCEPTED:
            return Response({"detail": "Accepted quotes cannot be rejected."}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        counterpart, counterpart_role = _client_counterpart(quote)
        quote.status = QuoteOfferStatus.REJECTED
        quote.rejected_at = now
        quote.rejection_reason = serializer.validated_data["reason"]
        quote.rejection_message = serializer.validated_data.get("message", "")
        quote.save(
            update_fields=["status", "rejected_at", "rejection_reason", "rejection_message", "updated_at"]
        )
        open_offers = (
            QuoteOfferStatus.SENT,
            QuoteOfferStatus.REVISED,
            QuoteOfferStatus.MODIFIED,
            QuoteOfferStatus.ACCEPTED,
        )
        if not quote.quote_request.quotes.filter(status__in=open_offers).exists():
            quote.quote_request.status = QuoteStatus.REJECTED
            quote.quote_request.save(update_fields=["status", "updated_at"])
        from quotes.models import QuoteVersionOutcome
        from quotes.snapshots import mark_quote_outcome

        mark_quote_outcome(
            quote_request=quote.quote_request,
            outcome=QuoteVersionOutcome.LOST,
            quote=quote,
            create_if_missing=True,
            user=request.user,
            reason="quote rejected by client",
        )
        create_quote_message(
            quote_request=quote.quote_request,
            quote=quote,
            sender=request.user,
            recipient=counterpart,
            recipient_email=getattr(counterpart, "email", ""),
            sender_role=QuoteRequestMessage.SenderRole.CLIENT,
            recipient_role=counterpart_role,
            message_kind=QuoteRequestMessage.MessageKind.REJECTION,
            message_type=QuoteRequestMessage.MessageType.QUOTE_REJECTED,
            direction=QuoteRequestMessage.Direction.INBOUND,
            subject="Quote rejected by client",
            body=quote.rejection_message or quote.rejection_reason,
            metadata={"reason": quote.rejection_reason},
            send_email_copy=bool(getattr(counterpart, "email", "")),
            create_failure_notice=True,
        )
        from notifications.fanout import emit_event

        emit_event(
            "quote_declined",
            quote_request=quote.quote_request,
            actor=request.user,
            extra={"quote_id": quote.id, "cycle": f"declined:{quote.id}:{now.isoformat()}"},
        )
        return Response(
            {
                "id": quote.id,
                "request_id": quote.quote_request_id,
                "status": "rejected",
                "rejected_at": quote.rejected_at,
                "reason": quote.rejection_reason,
            }
        )


class ClientResponseReplyView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        quote = get_object_or_404(
            Quote.objects.select_related("quote_request", "shop", "shop__owner").filter(
                Q(quote_request__created_by=request.user) | Q(quote_request__on_behalf_of=request.user)
            ),
            pk=response_id,
        )
        if quote.client_quote_status == "superseded":
            return Response(
                {"detail": "This offer was replaced by a newer revision. Refresh and review the latest offer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = ClientResponseReplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        counterpart, counterpart_role = _client_counterpart(quote)
        message_obj = _create_conversation_message(
            quote_request=quote.quote_request,
            quote=quote,
            sender=request.user,
            recipient=counterpart,
            sender_role=QuoteRequestMessage.SenderRole.CLIENT,
            recipient_role=counterpart_role,
            subject=serializer.validated_data.get("subject", ""),
            message=serializer.validated_data["message"],
            conversation_type=serializer.validated_data["message_type"],
            proposed_price=serializer.validated_data.get("proposed_price"),
            proposed_turnaround=serializer.validated_data.get("proposed_turnaround", ""),
            proposed_quantity=serializer.validated_data.get("proposed_quantity"),
            proposed_material=serializer.validated_data.get("proposed_material", ""),
            proposed_gsm=serializer.validated_data.get("proposed_gsm", ""),
            proposed_size=serializer.validated_data.get("proposed_size", ""),
            proposed_finishing=serializer.validated_data.get("proposed_finishing"),
        )
        if counterpart is not None and counterpart.id != request.user.id:
            notify_quote_event(
                recipient=counterpart,
                notification_type=Notification.BUYER_CLARIFICATION_SENT,
                message=f"The client replied on Request #{quote.quote_request_id}.",
                object_type="quote_request",
                object_id=quote.quote_request_id,
                actor=request.user,
            )
        return Response(
            QuoteConversationMessageSerializer(
                message_obj, context={"request": request}
            ).data,
            status=status.HTTP_201_CREATED,
        )


class ShopResponseReplyView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, response_id):
        quote = get_object_or_404(
            Quote.objects.select_related("quote_request", "shop", "quote_request__created_by"),
            pk=response_id,
        )
        quote_request = quote.quote_request
        is_manager = request.user.id in {quote_request.assigned_manager_id, quote_request.created_by_manager_id}
        if not (is_manager or request.user.is_staff or can_manage_quotes(quote.shop, request.user)):
            return Response({"detail": "You cannot reply to this quote response."}, status=status.HTTP_403_FORBIDDEN)
        serializer = ShopResponseReplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # A manager-recorded request is "created by" the manager; the buyer is on_behalf_of.
        buyer = quote_request.on_behalf_of or quote_request.created_by
        message_obj = _create_conversation_message(
            quote_request=quote.quote_request,
            quote=quote,
            sender=request.user,
            recipient=buyer,
            sender_role=(
                QuoteRequestMessage.SenderRole.MANAGER
                if is_manager
                else QuoteRequestMessage.SenderRole.SHOP
            ),
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            subject=serializer.validated_data.get("subject", ""),
            message=serializer.validated_data["message"],
            conversation_type=QuoteRequestMessage.ConversationType.SHOP_REPLY,
            proposed_price=serializer.validated_data.get("proposed_price"),
            proposed_turnaround=serializer.validated_data.get("proposed_turnaround", ""),
            proposed_quantity=serializer.validated_data.get("proposed_quantity"),
            proposed_material=serializer.validated_data.get("proposed_material", ""),
            proposed_gsm=serializer.validated_data.get("proposed_gsm", ""),
            proposed_size=serializer.validated_data.get("proposed_size", ""),
            proposed_finishing=serializer.validated_data.get("proposed_finishing"),
        )
        if buyer and buyer.id != request.user.id:
            if is_manager:
                # Managed jobs never name the print shop to the buyer.
                sender_name = getattr(request.user, "name", "") or "Your print manager"
            else:
                sender_name = project_identity(quote.shop.name, actor=CLIENT_ACTOR)
            notify_quote_event(
                recipient=buyer,
                notification_type=Notification.SHOP_QUESTION_ASKED,
                message=f"{sender_name} replied to your quote follow-up for Request #{quote.quote_request_id}.",
                object_type="quote",
                object_id=quote.id,
                actor=request.user,
            )
        return Response(
            QuoteConversationMessageSerializer(
                message_obj, context={"request": request}
            ).data,
            status=status.HTTP_201_CREATED,
        )


class QuoteRequestDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        quote_request = get_object_or_404(
            QuoteRequest.objects.select_related("shop", "created_by"),
            pk=pk,
        )
        if not can_manage_quotes(quote_request.shop, request.user):
            return Response({"detail": "You cannot access this quote request."}, status=status.HTTP_403_FORBIDDEN)
        response = quote_request.quotes.exclude(status=QuoteOfferStatus.PENDING).order_by("-created_at", "-id").first()
        conversation = []
        if response:
            conversation = QuoteConversationMessageSerializer(
                response.messages.select_related("sender").order_by("created_at", "id"),
                many=True,
                context={"request": request},
            ).data
        payload = QuoteRequestReadSerializer(quote_request, context={"request": request}).data
        payload["response"] = QuoteResponseReadSerializer(response, context={"request": request}).data if response else None
        payload["conversation"] = conversation
        return Response(payload)
