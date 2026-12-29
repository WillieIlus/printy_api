from rest_framework import serializers
from decimal import Decimal
from django.contrib.auth import get_user_model

from catalog.models import Product
from inventory.models import Machine, Paper
from pricing.models import FinishingRate
from api.size_utils import normalize_size_payload, validate_size_selection
from accounts.services.client_visibility import (
    client_user_for_quote_request,
    first_name_from_text,
    manager_can_see_client_identity,
    scrub_client_pii,
)
from api.visibility import (
    BUYER_ANONYMOUS_FORBIDDEN_RESPONSE_KEYS,
    CLIENT_ACTOR,
    OPS_ACTOR,
    PARTNER_ACTOR,
    SHOP_ACTOR,
    project_client_counterparty_name,
    project_client_identity,
    resolve_actor,
    project_identity,
    project_quote_response_snapshot_for_client,
    project_request_snapshot_for_client,
    project_revised_pricing_snapshot_for_client,
    resolve_topology_mode_for_quote_request,
    scrub_forbidden_response_keys,
    strip_forbidden_keys,
)
from quotes.choices import CalculatorDraftContext, CalculatorDraftIntent, CalculatorDraftStatus, QuoteStatus, QuoteOfferStatus
from quotes.guardrails import _money, resolve_partner_markup_amount, validate_partner_markup_amount
from quotes.models import CalculatorDraft, ProductionOption, QuoteItem, QuoteRequest, QuoteRequestMessage, Quote
from quotes.request_brief import build_quote_request_whatsapp_handoff
from quotes.speed_offer import buyer_speed_from_snapshot, buyer_speed_options_from_snapshot
from quotes.status_normalization import (
    denormalize_quote_response_status,
    normalize_calculator_draft_status,
    normalize_quote_request_status,
    normalize_quote_response_status,
    calculator_draft_status_label,
    quote_request_status_label,
    quote_response_status_label,
)
from services.pricing.mvp_rate_card import FINISHING_DEFINITION_BY_KEY, PAPER_DEFINITION_BY_KEY
from api.spec_choice_fields import ColorModeField, PrintSidesField


def _as_dict(value):
    return value if isinstance(value, dict) else {}


CLIENT_ROUTING_GUARD_FIELDS = {
    "shops",
    "shop",
    "shop_id",
    "selected_shop",
    "selected_shop_id",
    "selected_shop_ids",
    "production_option",
    "production_cost",
    "production_base_price",
    "broker_markup",
    "broker_payout",
    "broker_margin",
    "broker_margin_amount",
    "broker_margin_percent",
    "gross_margin",
    "printy_fee",
    "platform_service_amount",
    "platform_service_percent",
    "shop_payout",
    "internal_pricing_snapshot",
    "internal_sourcing_snapshot",
}


def _find_forbidden_payload_keys(value, forbidden_keys=CLIENT_ROUTING_GUARD_FIELDS, prefix=""):
    matches = []
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if key in forbidden_keys:
                matches.append(path)
            matches.extend(_find_forbidden_payload_keys(child, forbidden_keys, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            path = f"{prefix}[{index}]" if prefix else f"[{index}]"
            matches.extend(_find_forbidden_payload_keys(child, forbidden_keys, path))
    return matches


def validate_client_calculator_payload(data):
    matches = sorted(set(_find_forbidden_payload_keys(data)))
    if matches:
        raise serializers.ValidationError(
            {
                "detail": "Client/public calculator flows cannot route to shops or submit internal pricing fields.",
                "forbidden_fields": matches,
            }
        )


def _client_visible_quote_total(raw_total, raw_snapshot, *, client_total=None):
    customer_pricing = _as_dict(_as_dict(raw_snapshot).get("customer_pricing"))
    return (
        client_total
        or customer_pricing.get("final_client_price")
        or customer_pricing.get("estimated_total")
        or raw_total
    )


def _quote_financial_split_client_total(quote):
    if quote is None:
        return None
    try:
        split = getattr(quote, "financial_split", None)
    except Exception:
        return None
    return getattr(split, "client_total", None) if split is not None else None


from quotes.turnaround import estimate_turnaround, legacy_days_from_hours
from shops.models import Shop
from accounts.services.system_accounts import is_system_account
from .serializers import QuoteItemReadSerializer
from .quote_serializers import QuoteItemCustomerSerializer, QuoteRequestAttachmentSerializer


def build_request_artwork_payload(quote_request, request=None):
    """Unified artwork state for a quote request.

    The buyer either uploaded real files (stored as request attachments) or
    declared that the manager/printer already holds the artwork. Both are real
    states the manager must see before quoting; neither is a placeholder.
    """
    attachments = list(quote_request.attachments.order_by("-id", "-created_at"))
    files = [
        QuoteRequestAttachmentSerializer(attachment, context={"request": request}).data
        for attachment in attachments
    ]
    snapshot = quote_request.request_snapshot if isinstance(quote_request.request_snapshot, dict) else {}
    claim = snapshot.get("artwork_claim") if isinstance(snapshot.get("artwork_claim"), dict) else {}
    declared_state = str(claim.get("state") or "").strip()
    if files:
        state = "uploaded"
        reference = files[0].get("name") or "Artwork uploaded"
    elif declared_state in {"with_manager", "accepted"}:
        state = "with_manager"
        reference = "Client says the manager already has the artwork"
    else:
        state = "missing"
        reference = ""
    from quotes.artwork_review import get_review, is_approved, payment_block_reason

    review = get_review(quote_request)
    return {
        "state": state,
        "reference": reference,
        "files": files,
        "declared_at": claim.get("declared_at") or None,
        "message": str(claim.get("message") or ""),
        "review": review,
        "approved": is_approved(quote_request),
        "payment_block_reason": payment_block_reason(quote_request),
    }


def _public_manager_name(manager):
    """The name a buyer already saw on the public recommendation card.

    A manager publishes a ``public_display_name``; that is the identity the
    buyer selected, so the request must keep showing it instead of the private
    account name. Fall back to the account name only when no public name exists
    (for example a Printy-managed system account).
    """
    profile = getattr(manager, "profile", None)
    if profile is not None:
        public_name = str(getattr(profile, "public_display_name", "") or "").strip()
        if public_name:
            return public_name
    return getattr(manager, "name", "") or getattr(manager, "email", "") or "Print Manager"


def _effective_assigned_manager(quote_request):
    """Resolve the manager to show for a quote request.

    Prefer the explicit assigned_manager link. For manager-created requests
    (e.g. calculator / "send quote") older records may have created_by_manager
    set but assigned_manager null; fall back to created_by_manager so the
    buyer account and share link show the same manager name. Printy-sourced
    requests with no manager yet have neither link and return None.
    """
    manager = getattr(quote_request, "assigned_manager", None)
    if manager is not None:
        return manager
    return getattr(quote_request, "created_by_manager", None)


def _assigned_manager_payload(manager):
    if manager is None:
        return None
    from accounts.services.manager_trust import manager_trust_fields

    is_printy_managed = is_system_account(manager)
    payload = {
        "id": manager.id,
        "display_name": "Printy" if is_printy_managed else _public_manager_name(manager),
        "short_title": "Managed by Printy" if is_printy_managed else "Print Manager",
    }
    if is_printy_managed:
        payload["is_printy_fallback"] = True
        payload["support_email"] = "support@printy.ke"
        payload.update({
            "verified": False,
            "trust_signal": None,
            "verification_detail": None,
            "trust_extras": [],
        })
    else:
        profile = getattr(manager, "profile", None)
        payload["verified"] = bool(getattr(profile, "manager_verified", False))
        payload.update(manager_trust_fields(profile, user=manager))
    return payload


# Law 1.3: the buyer result is exactly total, per-piece, spec summary, ready
# date, delivery and status/who-holds. These helpers derive those fields from
# the stored quote request using only buyer-safe inputs (never snapshots).
def _buyer_spec_summary(quote_request):
    rows = []
    for item in quote_request.items.all():
        product_name = (
            item.product.name
            if item.item_type == "PRODUCT" and item.product_id
            else (item.title or "")
        )
        rows.append(
            {
                "title": item.title or "",
                "product_name": product_name,
                "spec_text": item.spec_text or "",
                "quantity": item.quantity,
                "sides": item.sides or "",
                "color_mode": item.color_mode or "",
            }
        )
    return rows


def _buyer_per_piece(quote_request, total):
    items = list(quote_request.items.all())
    for item in items:
        unit = getattr(item, "unit_price", None)
        if unit:
            return unit
    quantity = sum((item.quantity or 0) for item in items)
    if total and quantity > 0:
        return (Decimal(str(total)) / Decimal(quantity)).quantize(Decimal("0.01"))
    return None


def _buyer_delivery(quote_request):
    location = getattr(getattr(quote_request, "delivery_location", None), "name", "") or ""
    return {
        "preference": getattr(quote_request, "delivery_preference", "") or "",
        "address": getattr(quote_request, "delivery_address", "") or "",
        "location": location,
    }


def _buyer_holder(quote_request):
    payload = _assigned_manager_payload(getattr(quote_request, "assigned_manager", None))
    if not payload:
        return ""
    return payload.get("display_name", "")


class FinishingSelectionSerializer(serializers.Serializer):
    finishing_rate = serializers.PrimaryKeyRelatedField(queryset=FinishingRate.objects.filter(is_active=True))
    selected_side = serializers.ChoiceField(choices=["front", "back", "both"], default="both")

    def to_internal_value(self, data):
        if isinstance(data, dict) and "finishing_rate" not in data and "finishing_rate_id" in data:
            data = {**data, "finishing_rate": data["finishing_rate_id"]}
        return super().to_internal_value(data)

class CalculatorConfigOptionSerializer(serializers.Serializer):
    value = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)


class CalculatorConfigFinishingSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField(required=False, allow_blank=True)
    slug = serializers.CharField(required=False, allow_blank=True)
    category = serializers.CharField(required=False, allow_blank=True)
    help_text = serializers.CharField(required=False, allow_blank=True)


class CalculatorConfigProductSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    required_fields = serializers.ListField(child=serializers.CharField(), required=False)
    optional_fields = serializers.ListField(child=serializers.CharField(), required=False)
    defaults = serializers.JSONField(required=False)
    allowed_paper_categories = serializers.ListField(child=serializers.CharField(), required=False)
    allowed_cover_categories = serializers.ListField(child=serializers.CharField(), required=False)
    allowed_insert_categories = serializers.ListField(child=serializers.CharField(), required=False)
    allowed_finishings = serializers.ListField(child=serializers.CharField(), required=False)
    allowed_print_sides = serializers.ListField(child=serializers.CharField(), required=False)
    sizes = serializers.JSONField(required=False)
    fields = serializers.JSONField(required=False)
    size_options = serializers.JSONField(required=False)
    allow_custom_size = serializers.BooleanField(required=False)
    allow_custom_paper_request = serializers.BooleanField(required=False)
    color_mode_options = serializers.JSONField(required=False)
    available = serializers.BooleanField(required=False, default=True)
    muted = serializers.BooleanField(required=False, default=False)
    unavailable_reason = serializers.CharField(required=False, allow_blank=True)


class CalculatorConfigSerializer(serializers.Serializer):
    products = CalculatorConfigProductSerializer(many=True)
    paper_categories = CalculatorConfigOptionSerializer(many=True)
    finishings = CalculatorConfigFinishingSerializer(many=True)
    sizes = serializers.JSONField()
    print_sides = CalculatorConfigOptionSerializer(many=True)
    color_modes = CalculatorConfigOptionSerializer(many=True)
    speed_tiers = serializers.JSONField()
    preview_endpoint = serializers.CharField()

class CalculatorConfigPreviewSerializer(serializers.Serializer):
    product_type = serializers.ChoiceField(
        choices=["business_card", "flyer", "label_sticker", "letterhead", "booklet", "large_format"],
        help_text="Homepage calculator product preset to preview.",
    )
    quantity = serializers.IntegerField(required=False, allow_null=True, min_value=1, default=100, help_text="Requested quantity.")
    finished_size = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Use values from /api/calculator/config/, e.g. 85x55mm, A5, A4. Dimension strings such as '106.9x148.9mm' are read as custom dimensions.")
    size_mode = serializers.ChoiceField(choices=["standard", "custom"], required=False, default="standard")
    input_unit = serializers.ChoiceField(choices=["mm", "cm", "m", "in"], required=False, default="mm")
    width_input = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    height_input = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    # Decimal, not Integer: millimetres are physical measurements and truncating
    # 106.9 to 106 shrinks the piece, which can make an impossible fit look
    # possible. Precision is preserved to the imposition maths.
    width_mm = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    height_mm = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    print_sides = PrintSidesField(required=False, allow_null=True, default="SIMPLEX", help_text="Flat-job print sides.")
    color_mode = ColorModeField(required=False, allow_null=True, default="COLOR", help_text="Flat-job colour mode.")
    paper_stock = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Legacy paper stock key; prefer requested_paper_category + requested_gsm.")
    material_type = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Large-format material label from /api/calculator/config/.")
    product_subtype = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Large-format subtype such as banner or poster.")
    requested_paper_category = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Fallback paper category when the buyer wants the shop to advise.")
    requested_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1, help_text="Preferred paper gsm.")
    lamination = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Finishing slug such as gloss-lamination or matt-lamination.")
    # Pin matching to one shop. Previously this key was sent by the manager UI
    # but never declared, so it was silently dropped by the serializer and every
    # shop was returned regardless.
    fixed_shop_slug = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=180, help_text="Restrict matching to a single shop slug.")
    corner_rounding = serializers.BooleanField(required=False, allow_null=True, help_text="Business-card corner rounding request.")
    folding = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Optional folding preference for flyers.")
    shape = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Sticker shape.")
    cut_type = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Sticker cut type.")
    total_pages = serializers.IntegerField(required=False, allow_null=True, min_value=1, help_text="Booklet page count before normalization.")
    cover_stock = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Booklet cover stock key from /api/calculator/config/.")
    insert_stock = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Booklet insert stock key from /api/calculator/config/.")
    requested_cover_paper_category = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Fallback cover paper category.")
    requested_cover_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1, help_text="Fallback cover paper gsm.")
    requested_insert_paper_category = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Fallback insert paper category.")
    requested_insert_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1, help_text="Fallback insert paper gsm.")
    cover_lamination = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Booklet cover lamination mode.")
    binding_type = serializers.CharField(required=False, allow_blank=True, allow_null=True, help_text="Booklet binding type, e.g. saddle_stitch.")
    cutting = serializers.BooleanField(required=False, allow_null=True, help_text="Whether booklet cutting is requested.")
    turnaround_hours = serializers.IntegerField(required=False, allow_null=True, min_value=1, help_text="Optional turnaround target in working hours.")
    urgency_type = serializers.ChoiceField(
        choices=["standard", "same_day", "express", "after_hours", "emergency"],
        required=False,
        default="standard",
    )
    speed_tier = serializers.ChoiceField(
        choices=["standard", "faster", "fastest"],
        required=False,
        allow_null=True,
        help_text="Design buyer speed tier: standard (x1), faster (x1.75), fastest (x2.625). Omit to use urgency_type.",
    )
    requested_deadline = serializers.DateTimeField(required=False, allow_null=True)
    requested_delivery_time = serializers.DateTimeField(required=False, allow_null=True)

    def to_internal_value(self, data):
        normalized = normalize_size_payload(
            data,
            legacy_width_keys=("custom_width_mm",),
            legacy_height_keys=("custom_height_mm",),
        )
        return super().to_internal_value(normalized)

    def validate(self, attrs):
        if attrs.get("product_type") == "large_format":
            attrs = validate_size_selection(attrs)
        return attrs


class PartnerProductionMatchResultSerializer(serializers.Serializer):
    shop_id = serializers.IntegerField()
    # Law 7.4a: the manager's printer option must carry the shop's own name.
    name = serializers.CharField(required=False, allow_blank=True)
    shop_name = serializers.CharField(required=False, allow_blank=True)
    shop_display_name = serializers.CharField()
    shop_slug = serializers.CharField(required=False, allow_blank=True)
    shop_location = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    shop_location_area = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    shop_contact = serializers.CharField(required=False, allow_blank=True)
    shop_contact_label = serializers.CharField(required=False, allow_blank=True)
    can_produce = serializers.BooleanField()
    production_cost = serializers.CharField(required=False, allow_null=True)
    printer_quoted_price = serializers.CharField(required=False, allow_null=True)
    printer_quoted_price_per_piece = serializers.CharField(required=False, allow_null=True)
    currency = serializers.CharField(required=False, allow_blank=True)
    price_available = serializers.BooleanField()
    price_status = serializers.CharField()
    pricing_source = serializers.CharField(required=False, allow_blank=True)

    eligible = serializers.SerializerMethodField()
    ineligible_reason = serializers.SerializerMethodField()
    missing_requirements = serializers.ListField(child=serializers.CharField(), default=list)
    missing_spec_warnings = serializers.ListField(child=serializers.CharField(), default=list)
    available_reasons = serializers.ListField(child=serializers.CharField(), default=list)
    capability_notes = serializers.ListField(child=serializers.CharField(), default=list)
    estimated_turnaround = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    turnaround_hours = serializers.IntegerField(required=False, allow_null=True)
    turnaround_days = serializers.IntegerField(required=False, allow_null=True)
    turnaround_label = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    location_summary = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    location_area = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    match_type = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    match_score = serializers.FloatField(required=False, allow_null=True)
    score = serializers.FloatField(required=False, allow_null=True)
    is_recommended = serializers.BooleanField(required=False, default=False)
    recommendation_rank = serializers.IntegerField(required=False, allow_null=True)
    recommendation_label = serializers.CharField(required=False, allow_blank=True)
    explanation = serializers.CharField(required=False, allow_blank=True)
    reason = serializers.CharField(required=False, allow_blank=True)
    product_type = serializers.CharField()
    preview_snapshot = serializers.JSONField(required=False, allow_null=True)
    # Prompt (imposition below the pricing results): the canonical sheet
    # projection of preview_snapshot -- outline, cols x rows grid, margins,
    # sheet counts -- rendered by the manager right under the printer's quote.
    production_preview = serializers.JSONField(required=False, allow_null=True)
    production_breakdown = serializers.JSONField(required=False, allow_null=True)
    # Law 7.4a: itemized cost lines for the manager's printer option, only.
    cost_lines = serializers.JSONField(required=False, allow_null=True)
    selection = serializers.JSONField(required=False, allow_null=True)

    def get_eligible(self, obj) -> bool:
        return bool(obj.get("can_produce"))

    def get_ineligible_reason(self, obj) -> str:
        return obj.get("explanation") or obj.get("reason") or ""


class PartnerProductionMatchResponseSerializer(serializers.Serializer):
    product_type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    summary = serializers.CharField()
    missing_fields = serializers.ListField(child=serializers.CharField(), default=list)
    results = PartnerProductionMatchResultSerializer(many=True, default=list)
    matched_count = serializers.IntegerField(default=0)
    results_count = serializers.IntegerField(default=0)
    pricing_snapshot = serializers.JSONField(required=False, allow_null=True)
    spec_snapshot = serializers.JSONField(required=False, allow_null=True)
    visibility = serializers.JSONField(required=False, allow_null=True)


class CalculatorPreviewSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(queryset=Shop.objects.all())
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all(), required=False, allow_null=True)
    quantity = serializers.IntegerField(min_value=1)
    paper = serializers.PrimaryKeyRelatedField(queryset=Paper.objects.filter(is_active=True))
    machine = serializers.PrimaryKeyRelatedField(queryset=Machine.objects.filter(is_active=True))
    color_mode = ColorModeField(default="COLOR")
    sides = PrintSidesField(default="SIMPLEX")
    apply_duplex_surcharge = serializers.BooleanField(required=False, allow_null=True, default=None)
    size_mode = serializers.ChoiceField(choices=["standard", "custom"], required=False, default="custom")
    size_label = serializers.CharField(required=False, allow_blank=True, default="")
    input_unit = serializers.ChoiceField(choices=["mm", "cm", "m", "in"], required=False, default="mm")
    width_input = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    height_input = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    width_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    height_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    finishings = FinishingSelectionSerializer(many=True, required=False)
    urgency_type = serializers.ChoiceField(
        choices=["standard", "same_day", "express", "after_hours", "emergency"],
        required=False,
        default="standard",
    )
    requested_deadline = serializers.DateTimeField(required=False, allow_null=True)
    requested_delivery_time = serializers.DateTimeField(required=False, allow_null=True)

    def to_internal_value(self, data):
        normalized = normalize_size_payload(
            data,
            legacy_width_keys=("chosen_width_mm",),
            legacy_height_keys=("chosen_height_mm",),
        )
        return super().to_internal_value(normalized)

    def validate(self, attrs):
        attrs = validate_size_selection(attrs)
        shop = attrs["shop"]
        product = attrs.get("product")
        errors = {}

        if product and product.shop_id != shop.id:
            errors["product"] = ["Product must belong to the selected shop."]
        if not product and (not attrs.get("width_mm") or not attrs.get("height_mm")):
            errors["non_field_errors"] = ["width_mm and height_mm are required for custom previews."]

        if attrs["paper"].shop_id != shop.id:
            errors["paper"] = ["Paper must belong to the selected shop."]
        if attrs["machine"].shop_id != shop.id:
            errors["machine"] = ["Machine must belong to the selected shop."]

        finishing_errors = []
        for selection in attrs.get("finishings") or []:
            if selection["finishing_rate"].shop_id != shop.id:
                finishing_errors.append(
                    {"finishing_rate": ["Finishing rate must belong to the selected shop."]}
                )
            else:
                finishing_errors.append({})
        if any(item for item in finishing_errors):
            errors["finishings"] = finishing_errors

        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class BookletCalculatorPreviewSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(queryset=Shop.objects.all())
    quantity = serializers.IntegerField(min_value=1)
    total_pages = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    binding_type = serializers.ChoiceField(choices=["saddle_stitch", "perfect_bind", "wire_o"], default="saddle_stitch")
    cover_paper = serializers.PrimaryKeyRelatedField(queryset=Paper.objects.filter(is_active=True), required=False, allow_null=True)
    insert_paper = serializers.PrimaryKeyRelatedField(queryset=Paper.objects.filter(is_active=True), required=False, allow_null=True)
    cover_sides = PrintSidesField(default="DUPLEX")
    insert_sides = PrintSidesField(default="DUPLEX")
    cover_color_mode = ColorModeField(default="COLOR")
    insert_color_mode = ColorModeField(default="COLOR")
    cover_lamination_mode = serializers.ChoiceField(choices=["none", "front", "both"], default="none")
    cover_lamination_finishing_rate = serializers.PrimaryKeyRelatedField(
        queryset=FinishingRate.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )
    finishings = FinishingSelectionSerializer(many=True, required=False)
    binding_finishing_rate = serializers.PrimaryKeyRelatedField(
        queryset=FinishingRate.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )
    turnaround_hours = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    urgency_type = serializers.ChoiceField(
        choices=["standard", "same_day", "express", "after_hours", "emergency"],
        required=False,
        default="standard",
    )
    requested_deadline = serializers.DateTimeField(required=False, allow_null=True)
    requested_delivery_time = serializers.DateTimeField(required=False, allow_null=True)
    size_mode = serializers.ChoiceField(choices=["standard", "custom"], required=False, default="custom")
    size_label = serializers.CharField(required=False, allow_blank=True, default="")
    input_unit = serializers.ChoiceField(choices=["mm", "cm", "m", "in"], required=False, default="mm")
    width_input = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    height_input = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    width_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    height_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)

    def to_internal_value(self, data):
        normalized = normalize_size_payload(
            data,
            legacy_width_keys=("chosen_width_mm",),
            legacy_height_keys=("chosen_height_mm",),
        )
        return super().to_internal_value(normalized)

    def validate(self, attrs):
        attrs = validate_size_selection(attrs)
        shop = attrs["shop"]
        errors = {}
        cover_paper = attrs.get("cover_paper")
        insert_paper = attrs.get("insert_paper")
        if cover_paper and cover_paper.shop_id != shop.id:
            errors["cover_paper"] = ["Cover paper must belong to the selected shop."]
        if insert_paper and insert_paper.shop_id != shop.id:
            errors["insert_paper"] = ["Insert paper must belong to the selected shop."]
        if attrs.get("cover_lamination_finishing_rate") and attrs["cover_lamination_finishing_rate"].shop_id != shop.id:
            errors["cover_lamination_finishing_rate"] = ["Lamination rate must belong to the selected shop."]
        if attrs.get("binding_finishing_rate") and attrs["binding_finishing_rate"].shop_id != shop.id:
            errors["binding_finishing_rate"] = ["Binding rate must belong to the selected shop."]
        finishing_errors = []
        for selection in attrs.get("finishings") or []:
            if selection["finishing_rate"].shop_id != shop.id:
                finishing_errors.append(
                    {"finishing_rate": ["Finishing rate must belong to the selected shop."]}
                )
            else:
                finishing_errors.append({})
        if any(item for item in finishing_errors):
            errors["finishings"] = finishing_errors
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class LargeFormatCalculatorPreviewSerializer(serializers.Serializer):
    def validate(self, attrs):
        raise serializers.ValidationError("Large-format material pricing is postponed for MVP.")


class DashboardFinishingSelectionSerializer(serializers.Serializer):
    finishing_id = serializers.PrimaryKeyRelatedField(
        queryset=FinishingRate.objects.filter(is_active=True),
        source="rule"
    )
    selected_side = serializers.ChoiceField(choices=["front", "back", "both"], default="both")

    def to_internal_value(self, data):
        if isinstance(data, dict) and "finishing_id" not in data and "id" in data:
            data = {**data, "finishing_id": data["id"]}
        return super().to_internal_value(data)


class DashboardCalculatorPayloadSerializer(serializers.Serializer):
    job_type = serializers.CharField(required=False, allow_blank=True)
    quantity = serializers.IntegerField(min_value=1)
    width_mm = serializers.IntegerField(required=False, min_value=1)
    height_mm = serializers.IntegerField(required=False, min_value=1)
    paper_id = serializers.PrimaryKeyRelatedField(queryset=Paper.objects.filter(is_active=True))
    sides = PrintSidesField(default="SIMPLEX")
    color_mode = ColorModeField(default="COLOR")
    orientation = serializers.CharField(required=False, allow_blank=True)
    bleed_mm = serializers.IntegerField(required=False, default=3)
    finishings = DashboardFinishingSelectionSerializer(many=True, required=False)
    urgency_type = serializers.ChoiceField(
        choices=["standard", "same_day", "express", "after_hours", "emergency"],
        required=False,
        default="standard",
    )
    requested_deadline = serializers.DateTimeField(required=False, allow_null=True)
    requested_delivery_time = serializers.DateTimeField(required=False, allow_null=True)

    def to_internal_value(self, data):
        normalized = normalize_size_payload(
            data,
            legacy_width_keys=("chosen_width_mm",),
            legacy_height_keys=("chosen_height_mm",),
        )
        return super().to_internal_value(normalized)


class CalculatorDraftCreateSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True)
    session_key = serializers.CharField(required=False, allow_blank=True, max_length=64)
    selected_product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all(), required=False, allow_null=True)
    calculator_inputs_snapshot = serializers.JSONField()
    pricing_snapshot = serializers.JSONField(required=False)
    custom_product_snapshot = serializers.JSONField(required=False)
    request_details_snapshot = serializers.JSONField(required=False)
    artwork_token = serializers.CharField(required=False, allow_blank=True, max_length=64)
    artwork_filename = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, attrs):
        validate_client_calculator_payload(self.initial_data)
        return attrs


class CalculatorDraftUpdateSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True)
    session_key = serializers.CharField(required=False, allow_blank=True, max_length=64)
    selected_product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all(), required=False, allow_null=True)
    calculator_inputs_snapshot = serializers.JSONField(required=False)
    pricing_snapshot = serializers.JSONField(required=False)
    custom_product_snapshot = serializers.JSONField(required=False)
    request_details_snapshot = serializers.JSONField(required=False)
    artwork_token = serializers.CharField(required=False, allow_blank=True, max_length=64)
    artwork_filename = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, attrs):
        validate_client_calculator_payload(self.initial_data)
        return attrs


class GuestCalculatorDraftSerializer(serializers.Serializer):
    session_key = serializers.CharField(max_length=64)
    title = serializers.CharField(required=False, allow_blank=True)
    calculator_inputs_snapshot = serializers.JSONField()
    pricing_snapshot = serializers.JSONField(required=False)
    request_details_snapshot = serializers.JSONField(required=False)
    artwork_token = serializers.CharField(required=False, allow_blank=True, max_length=64)
    artwork_filename = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, attrs):
        validate_client_calculator_payload(self.initial_data)
        return attrs


class GuestDraftClaimSerializer(serializers.Serializer):
    session_key = serializers.CharField(max_length=64)


class GuestArtworkUploadSerializer(serializers.Serializer):
    session_key = serializers.CharField(max_length=64)
    file = serializers.FileField()


class PartnerQuotePreviewSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(queryset=Shop.objects.all())
    pricing_snapshot = serializers.JSONField()
    partner_markup = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.00"), required=False
    )
    # Percentage form of partner_markup, so a manager's stored
    # UserProfile.default_markup_rate (a fraction, e.g. 0.75) can be submitted
    # directly. Accepts a fraction (0.75) or a percent (75).
    partner_markup_rate = serializers.DecimalField(
        max_digits=8, decimal_places=4, min_value=Decimal("0.00"), required=False
    )

    def validate(self, attrs):
        pricing_snapshot = attrs.get("pricing_snapshot")
        if not isinstance(pricing_snapshot, dict):
            raise serializers.ValidationError({"pricing_snapshot": ["Production pricing snapshot is required."]})

        selected_shops = pricing_snapshot.get("selected_shops")
        if not isinstance(selected_shops, list) or not selected_shops:
            raise serializers.ValidationError({"pricing_snapshot": ["Choose a priced production shop before sending this quote."]})

        shop_entry = next(
            (
                entry for entry in selected_shops
                if isinstance(entry, dict) and (entry.get("id") == attrs["shop"].id or entry.get("slug") == attrs["shop"].slug)
            ),
            None,
        )
        if not shop_entry:
            raise serializers.ValidationError({"shop": ["Selected shop must be one of the priced production options."]})

        preview = _as_dict(shop_entry.get("preview")) or shop_entry
        totals = _as_dict(preview.get("totals"))
        base_price = totals.get("shop_total") or totals.get("subtotal") or totals.get("grand_total")
        if base_price in (None, ""):
            raise serializers.ValidationError({"pricing_snapshot": ["Production price is not available yet for the selected shop."]})

        try:
            markup_amount = resolve_partner_markup_amount(
                base_price=base_price,
                partner_markup=attrs.get("partner_markup"),
                partner_markup_rate=attrs.get("partner_markup_rate"),
            )
        except ValueError as exc:
            raise serializers.ValidationError({"partner_markup": [str(exc)]})
        # Normalise to the amount so downstream pricing is unchanged.
        attrs["partner_markup"] = markup_amount
        try:
            validate_partner_markup_amount(base_price=base_price, markup_amount=markup_amount)
        except ValueError as exc:
            raise serializers.ValidationError({"partner_markup": [str(exc)]})
        return attrs


class PartnerAssignedQuoteCreateSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(queryset=Shop.objects.all())
    pricing_snapshot = serializers.JSONField()
    markup_pct = serializers.DecimalField(max_digits=7, decimal_places=2, min_value=Decimal("0.00"))

    # Given when the manager priced another quantity than the client first asked for.
    quantity = serializers.IntegerField(required=False, allow_null=True, min_value=1)

    def validate(self, attrs):
        pricing_snapshot = attrs.get("pricing_snapshot")
        if not isinstance(pricing_snapshot, dict):
            raise serializers.ValidationError({"pricing_snapshot": ["Production pricing snapshot is required."]})

        selected_shops = pricing_snapshot.get("selected_shops")
        if not isinstance(selected_shops, list) or not selected_shops:
            raise serializers.ValidationError({"pricing_snapshot": ["Choose a priced production shop before sending this quote."]})

        shop_entry = next(
            (
                entry for entry in selected_shops
                if isinstance(entry, dict) and (entry.get("id") == attrs["shop"].id or entry.get("slug") == attrs["shop"].slug)
            ),
            None,
        )
        if not shop_entry:
            raise serializers.ValidationError({"shop": ["Selected shop must be one of the priced production options."]})

        preview = _as_dict(shop_entry.get("preview")) or shop_entry
        totals = _as_dict(preview.get("totals"))
        base_price = totals.get("shop_total") or totals.get("subtotal") or totals.get("grand_total")
        if base_price in (None, ""):
            raise serializers.ValidationError({"pricing_snapshot": ["Production price is not available yet for the selected shop."]})

        production_amount = _money(base_price)
        markup_pct = attrs["markup_pct"]
        markup_amount = (production_amount * markup_pct / Decimal("100")).quantize(Decimal("0.01"))
        try:
            validate_partner_markup_amount(base_price=production_amount, markup_amount=markup_amount)
        except ValueError as exc:
            raise serializers.ValidationError({"markup_pct": [str(exc)]})
        priced_quantity = _as_dict(preview).get("quantity")
        if attrs.get("quantity") and priced_quantity and str(priced_quantity) != str(attrs["quantity"]):
            raise serializers.ValidationError({"quantity": ["This price is for another quantity. Refresh the prices."]})
        attrs["partner_markup"] = markup_amount
        return attrs


class PartnerAssignedRequestShopOptionsSerializer(serializers.Serializer):
    finished_size = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    quantity = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    paper_stock = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    print_sides = PrintSidesField(required=False, allow_null=True)
    color_mode = ColorModeField(required=False, allow_null=True)
    lamination = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    corner_rounding = serializers.BooleanField(required=False, allow_null=True)
    finishings = serializers.JSONField(required=False, allow_null=True)
    urgency_type = serializers.ChoiceField(
        choices=["standard", "same_day", "express", "after_hours", "emergency"],
        required=False,
        allow_null=True,
    )
    requested_paper_category = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    requested_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    total_pages = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    cover_stock = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    insert_stock = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    requested_cover_paper_category = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    requested_cover_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    requested_insert_paper_category = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    requested_insert_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    cover_lamination = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    binding_type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    material_type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    product_subtype = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    width_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    height_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)


class PartnerQuoteCreateSerializer(serializers.Serializer):
    shop = serializers.PrimaryKeyRelatedField(queryset=Shop.objects.all())
    title = serializers.CharField(required=False, allow_blank=True, max_length=255)
    client_id = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.all(),
        required=False,
        allow_null=True,
        source="client_user",
    )
    client_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    client_email = serializers.EmailField(required=False, allow_blank=True)
    client_phone = serializers.CharField(required=False, allow_blank=True, max_length=50)
    client_company = serializers.CharField(required=False, allow_blank=True, max_length=255)
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    calculator_inputs_snapshot = serializers.JSONField()
    pricing_snapshot = serializers.JSONField()
    partner_markup = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.00"), required=False
    )
    # Percentage form of partner_markup so a manager's stored
    # default_markup_rate can be submitted without hand-conversion.
    partner_markup_rate = serializers.DecimalField(
        max_digits=8, decimal_places=4, min_value=Decimal("0.00"), required=False
    )
    save_as_draft = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        selected_shops = attrs.get("pricing_snapshot", {}).get("selected_shops") or []
        shop_entry = next(
            (
                entry for entry in selected_shops
                if isinstance(entry, dict) and (entry.get("id") == attrs["shop"].id or entry.get("slug") == attrs["shop"].slug)
            ),
            {},
        )
        preview = _as_dict(shop_entry.get("preview")) or shop_entry
        totals = _as_dict(preview.get("totals"))
        base_price = totals.get("shop_total") or totals.get("subtotal") or totals.get("grand_total")
        try:
            markup_amount = resolve_partner_markup_amount(
                base_price=base_price,
                partner_markup=attrs.get("partner_markup"),
                partner_markup_rate=attrs.get("partner_markup_rate"),
            )
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        attrs["partner_markup"] = markup_amount
        try:
            validate_partner_markup_amount(base_price=base_price, markup_amount=markup_amount)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        if attrs.get("save_as_draft"):
            return attrs
        if not (attrs.get("client_user") or attrs.get("client_email") or attrs.get("client_phone") or attrs.get("client_name")):
            raise serializers.ValidationError("Client email or an existing client is required.")
        return attrs


class ProductionOptionCreateSerializer(serializers.Serializer):
    quote_request_id = serializers.PrimaryKeyRelatedField(
        queryset=QuoteRequest.objects.all(),
        source="quote_request",
    )
    shop_id = serializers.PrimaryKeyRelatedField(
        queryset=Shop.objects.filter(is_active=True),
        source="shop",
    )
    calculator_context = serializers.ChoiceField(choices=CalculatorDraftContext.choices)
    intent = serializers.ChoiceField(choices=CalculatorDraftIntent.choices)
    production_cost = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    estimated_turnaround_hours = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    capacity_status = serializers.CharField(required=False, allow_blank=True, max_length=40)
    score = serializers.DecimalField(required=False, allow_null=True, max_digits=8, decimal_places=4)
    pricing_snapshot = serializers.JSONField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        context = attrs.get("calculator_context")
        intent = attrs.get("intent")
        if context not in {
            CalculatorDraftContext.MANAGER_DASHBOARD,
            CalculatorDraftContext.BROKER_DASHBOARD,
            CalculatorDraftContext.ADMIN_DASHBOARD,
        }:
            raise serializers.ValidationError({"calculator_context": "Production sourcing is only available to manager, broker, or admin calculators."})
        if intent != CalculatorDraftIntent.SOURCE_PRODUCTION:
            raise serializers.ValidationError({"intent": "Production sourcing requires source_production intent."})
        quote_request = attrs.get("quote_request")
        if quote_request and quote_request.shop_id is not None:
            raise serializers.ValidationError({"quote_request_id": "Production options can only be attached to manager-led requests with shop=None."})
        return attrs


class ProductionOptionReadSerializer(serializers.ModelSerializer):
    shop_id = serializers.IntegerField(source="shop.id", read_only=True)
    shop_name = serializers.CharField(source="shop.name", read_only=True)
    printer_is_vat_enabled = serializers.BooleanField(source="shop.is_vat_enabled", read_only=True)
    printer_vat_rate = serializers.DecimalField(max_digits=8, decimal_places=2, source="shop.vat_rate", read_only=True)
    printer_vat_mode = serializers.CharField(source="shop.vat_mode", read_only=True)

    class Meta:
        model = ProductionOption
        fields = [
            "id",
            "quote_request",
            "shop_id",
            "shop_name",
            "production_cost",
            "estimated_turnaround_hours",
            "capacity_status",
            "score",
            "status",
            "pricing_snapshot",
            "notes",
            "created_at",
            "updated_at",
            "printer_is_vat_enabled",
            "printer_vat_rate",
            "printer_vat_mode",
        ]


class PartnerQuoteAttachClientSerializer(serializers.Serializer):
    client_id = serializers.PrimaryKeyRelatedField(
        queryset=get_user_model().objects.all(),
        required=False,
        allow_null=True,
        source="client_user",
    )
    client_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    client_email = serializers.EmailField(required=False, allow_blank=True)
    client_phone = serializers.CharField(required=False, allow_blank=True, max_length=50)
    client_company = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, attrs):
        if attrs.get("client_user") is not None:
            return attrs
        if not (attrs.get("client_email") or attrs.get("client_phone") or attrs.get("client_name")):
            raise serializers.ValidationError("Client email, phone, or name is required when no existing client is selected.")
        return attrs


# DEPRECATED (Stage 1C): legacy draft shape. New clients use the one Quote
# envelope at quote-cards/<legacy_type>/<pk>/.
class CalculatorDraftReadSerializer(serializers.ModelSerializer):
    generated_request_ids = serializers.SerializerMethodField()
    shop_name = serializers.SerializerMethodField()
    source_job_id = serializers.IntegerField(read_only=True)
    direct_intake_shop_id = serializers.IntegerField(read_only=True)
    raw_status = serializers.CharField(source="status", read_only=True)
    status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()

    class Meta:
        model = CalculatorDraft
        fields = [
            "id",
            "draft_reference",
            "title",
            "status",
            "raw_status",
            "status_label",
            "calculator_context",
            "intent",
            "shop_name",
            "selected_product",
            "source_job_id",
            "direct_intake_shop_id",
            "intake_mode",
            "calculator_inputs_snapshot",
            "pricing_snapshot",
            "custom_product_snapshot",
            "request_details_snapshot",
            "artwork_token",
            "artwork_filename",
            "generated_request_ids",
            "created_at",
            "updated_at",
        ]

    def to_representation(self, instance):
        # Law 1.3: this serializer is the buyer/guest draft read shape. The raw
        # pricing_snapshot / request_details_snapshot can carry imposition, sheet
        # and margin keys; scrub them with the single buyer allowlist.
        data = super().to_representation(instance)
        return scrub_forbidden_response_keys(data, BUYER_ANONYMOUS_FORBIDDEN_RESPONSE_KEYS)

    def get_shop_name(self, obj):
        return None

    def get_generated_request_ids(self, obj):
        return list(obj.generated_requests.values_list("id", flat=True))

    def get_status(self, obj):
        return normalize_calculator_draft_status(
            obj.status,
            has_shop=False,
            has_request_details=bool(obj.request_details_snapshot),
            has_pricing=bool(getattr(obj, "pricing_snapshot", None)),
        )

    def get_status_label(self, obj):
        return calculator_draft_status_label(self.get_status(obj))


class CalculatorDraftSendSerializer(serializers.Serializer):
    selected_manager_id = serializers.IntegerField(required=False, allow_null=True)
    # The signed-in dashboard only knows the manager's public UUID, so the
    # send endpoint has to accept it exactly like the signed-out intake
    # endpoint does. Without this the browser sent a valid selection that the
    # serializer dropped, and every dashboard send failed validation.
    selected_manager_public_id = serializers.UUIDField(required=False, allow_null=True)
    manager_selection_mode = serializers.ChoiceField(
        choices=["client_selected", "printy_auto"],
        required=False,
    )
    request_details_snapshot = serializers.JSONField(required=False)

    def validate_selected_manager_id(self, value):
        from quotes.services_workflow import resolve_assigned_manager

        if value in (None, ""):
            return None
        try:
            manager = resolve_assigned_manager(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        return manager.id if manager is not None else None

    def validate_selected_manager_public_id(self, value):
        """Resolve the public manager UUID the dashboard picked."""
        from accounts.models import UserProfile
        from quotes.services_workflow import resolve_assigned_manager

        if value in (None, ""):
            return None
        profile = (
            UserProfile.objects.select_related("user")
            .filter(public_id=value)
            .only("user_id")
            .first()
        )
        if profile is None:
            raise serializers.ValidationError("Selected manager is invalid or inactive.")
        try:
            manager = resolve_assigned_manager(profile.user_id)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        return manager.id if manager is not None else None

    def validate(self, attrs):
        validate_client_calculator_payload(self.initial_data)
        public_manager_id = attrs.pop("selected_manager_public_id", None)
        if public_manager_id is not None:
            explicit_id = attrs.get("selected_manager_id")
            if explicit_id is not None and explicit_id != public_manager_id:
                raise serializers.ValidationError(
                    {"selected_manager_id": "Manager selection does not match the public manager id."}
                )
            attrs["selected_manager_id"] = public_manager_id
        mode = attrs.get("manager_selection_mode")
        if mode == "client_selected" and attrs.get("selected_manager_id") is None:
            raise serializers.ValidationError(
                {"selected_manager_id": "Choose a print manager, or let Printy assign one."}
            )
        if not mode:
            attrs["manager_selection_mode"] = "client_selected" if attrs.get("selected_manager_id") is not None else "printy_auto"
        return attrs


class RecommendedPrintManagerSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    display_name = serializers.CharField()
    brand_name = serializers.CharField(allow_blank=True)
    specializations = serializers.ListField(child=serializers.CharField(), required=False)
    avg_response_hours = serializers.FloatField(required=False, allow_null=True)
    completed_jobs = serializers.IntegerField()
    satisfaction_rating = serializers.FloatField(required=False, allow_null=True)
    on_time_rate = serializers.FloatField(required=False, allow_null=True)
    distance_km = serializers.FloatField(required=False, allow_null=True)
    is_previous_manager = serializers.BooleanField(default=False)
    # B1.3: the client's own manager (pinned first) and the separate, manually
    # granted Verified flag. Both are booleans only - never any fee or margin.
    is_client_manager = serializers.BooleanField(default=False)
    is_verified = serializers.BooleanField(default=False)
    badge = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    recommendation_reason = serializers.CharField()
    trust_signal = serializers.DictField(required=False, allow_null=True)
    verification_detail = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    trust_extras = serializers.ListField(child=serializers.CharField(), required=False, default=list)


class IntakeRecommendedManagerQuerySerializer(serializers.Serializer):
    product_type = serializers.CharField()
    quantity = serializers.IntegerField(min_value=1)
    paper_gsm = serializers.IntegerField(required=False, allow_null=True)
    size = serializers.CharField(required=False, allow_blank=True)
    client_id = serializers.IntegerField(required=False, allow_null=True)


class IntakeSubmitSerializer(serializers.Serializer):
    draft_id = serializers.IntegerField(required=False, allow_null=True)
    # Stable client-side draft key (guest calculator session). Lets a retried
    # submit find its already-sent draft instead of creating a duplicate
    # quote request (guest-quote persistence audit).
    session_key = serializers.CharField(required=False, allow_blank=True, max_length=64)
    selected_manager_id = serializers.IntegerField(required=False, allow_null=True)
    selected_manager_public_id = serializers.UUIDField(required=False, allow_null=True)
    manager_selection_mode = serializers.ChoiceField(
        choices=["client_selected", "printy_auto"],
        required=False,
    )
    artwork_reference = serializers.CharField(required=False, allow_blank=True)
    artwork_token = serializers.CharField(required=False, allow_blank=True, max_length=64)
    artwork_filename = serializers.CharField(required=False, allow_blank=True, max_length=255)
    title = serializers.CharField(required=False, allow_blank=True)
    calculator_inputs_snapshot = serializers.JSONField(required=False)
    pricing_snapshot = serializers.JSONField(required=False)
    request_details_snapshot = serializers.JSONField(required=False)

    def validate_selected_manager_id(self, value):
        from quotes.services_workflow import resolve_assigned_manager

        if value in (None, ""):
            return None
        try:
            manager = resolve_assigned_manager(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        return manager.id if manager is not None else None

    def validate_selected_manager_public_id(self, value):
        """Resolve the public manager UUID a signed-out buyer picked.

        The browser only ever holds ``UserProfile.public_id``; the numeric
        account primary key stays server-side.
        """
        from accounts.models import UserProfile
        from quotes.services_workflow import resolve_assigned_manager

        if value in (None, ""):
            return None
        profile = (
            UserProfile.objects.select_related("user")
            .filter(public_id=value)
            .only("user_id")
            .first()
        )
        if profile is None:
            raise serializers.ValidationError("Selected manager is invalid or inactive.")
        try:
            manager = resolve_assigned_manager(profile.user_id)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))
        return manager.id if manager is not None else None

    def validate(self, attrs):
        if attrs.get("draft_id"):
            has_source = True
        elif attrs.get("calculator_inputs_snapshot"):
            has_source = True
        else:
            has_source = False
        if not has_source:
            raise serializers.ValidationError("draft_id or calculator_inputs_snapshot is required.")
        public_manager_id = attrs.pop("selected_manager_public_id", None)
        if public_manager_id is not None:
            explicit_id = attrs.get("selected_manager_id")
            if explicit_id is not None and explicit_id != public_manager_id:
                raise serializers.ValidationError(
                    {"selected_manager_id": "Manager selection does not match the public manager id."}
                )
            attrs["selected_manager_id"] = public_manager_id
        mode = attrs.get("manager_selection_mode")
        if mode == "client_selected" and attrs.get("selected_manager_id") is None:
            raise serializers.ValidationError(
                {"selected_manager_id": "Choose a print manager, or let Printy assign one."}
            )
        if not mode:
            attrs["manager_selection_mode"] = "client_selected" if attrs.get("selected_manager_id") is not None else "printy_auto"
        return attrs


# DEPRECATED (Stage 1C): legacy request shape. New clients use the one Quote
# envelope at quote-cards/<legacy_type>/<pk>/.
class QuoteRequestReadSerializer(serializers.ModelSerializer):
    source_draft_reference = serializers.CharField(source="source_draft.draft_reference", read_only=True)
    latest_response = serializers.SerializerMethodField()
    responses_count = serializers.SerializerMethodField()
    attachments = QuoteRequestAttachmentSerializer(many=True, read_only=True)
    artwork = serializers.SerializerMethodField()
    assigned_manager = serializers.SerializerMethodField()
    manager_selection_mode = serializers.CharField(read_only=True)
    raw_status = serializers.CharField(source="status", read_only=True)
    status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()
    holder = serializers.SerializerMethodField()
    spec_summary = serializers.SerializerMethodField()
    delivery = serializers.SerializerMethodField()

    class Meta:
        model = QuoteRequest
        fields = [
            "id",
            "request_reference",
            "shop",
            "created_by",
            "assigned_manager",
            "manager_selection_mode",
            "status",
            "raw_status",
            "status_label",
            "customer_name",
            "customer_email",
            "customer_phone",
            "source_draft",
            "source_draft_reference",
            "request_snapshot",
            "holder",
            "spec_summary",
            "delivery",
            "latest_response",
            "responses_count",
            "attachments",
            "artwork",
            "created_at",
            "updated_at",
        ]

    def get_artwork(self, obj):
        return build_request_artwork_payload(obj, self.context.get("request"))

    def get_holder(self, obj):
        return _buyer_holder(obj)

    def get_spec_summary(self, obj):
        return _buyer_spec_summary(obj)

    def get_delivery(self, obj):
        return _buyer_delivery(obj)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor != OPS_ACTOR:
            data.pop("request_snapshot", None)
        if actor == CLIENT_ACTOR:
            for key in ("shop", "created_by", "source_draft"):
                data.pop(key, None)
        # LAW 37-41: default deny. Only ops, the owning client, or a manager
        # entitled under escrow/origin (law 38-39) sees full client contact.
        if actor != OPS_ACTOR:
            user = getattr(request, "user", None)
            is_owning_client = actor == CLIENT_ACTOR and getattr(user, "id", None) in {
                getattr(instance, "created_by_id", None),
                getattr(instance, "on_behalf_of_id", None),
            }
            visible = is_owning_client or (
                actor == PARTNER_ACTOR
                and manager_can_see_client_identity(
                    user,
                    client_user=client_user_for_quote_request(instance),
                    quote_request=instance,
                )
            )
            if not visible:
                if "customer_name" in data:
                    data["customer_name"] = first_name_from_text(data.get("customer_name"))
                data["customer_email"] = ""
                data["customer_phone"] = ""
                if isinstance(data.get("request_snapshot"), dict):
                    data["request_snapshot"] = scrub_client_pii(data["request_snapshot"], visible=False)
        return data

    def get_latest_response(self, obj):
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))

        latest = obj.get_latest_response()
        if not latest:
            return None
            
        normalized_status = normalize_quote_response_status(latest.status)
        client_total = _client_visible_quote_total(
            latest.total,
            latest.response_snapshot,
            client_total=_quote_financial_split_client_total(latest),
        )
        data = {
            "id": latest.id,
            "quote_reference": latest.quote_reference,
            "status": normalized_status,
            "raw_status": latest.status,
            "status_label": quote_response_status_label(normalized_status),
            "total": client_total,
            "turnaround_days": latest.turnaround_days,
            "turnaround_hours": latest.turnaround_hours,
            "per_piece": _buyer_per_piece(obj, client_total),
            "estimated_ready_at": latest.estimated_ready_at,
            # Due date before payment: the selected speed's frozen ready_by
            # (computed at quote creation) when no stored estimate exists.
            "ready_by": (
                (buyer_speed_from_snapshot(latest.response_snapshot) or {}).get("ready_by")
                or next(
                    (
                        o.get("ready_by")
                        for o in buyer_speed_options_from_snapshot(latest.response_snapshot)
                        if o.get("ready_by")
                    ),
                    None,
                )
                or (latest.estimated_ready_at.isoformat() if latest.estimated_ready_at else None)
            ),
            "human_ready_text": latest.human_ready_text,
            "turnaround_label": latest.turnaround_label,
            "speed": buyer_speed_from_snapshot(latest.response_snapshot),
            "speed_options": buyer_speed_options_from_snapshot(latest.response_snapshot),
            "created_at": latest.created_at,
            "sent_at": latest.sent_at,
        }
        
        if actor == OPS_ACTOR:
            data["response_snapshot"] = latest.response_snapshot
            data["revised_pricing_snapshot"] = latest.revised_pricing_snapshot
            
        return data

    def get_responses_count(self, obj):
        return obj.quotes.count()

    def get_assigned_manager(self, obj):
        return _assigned_manager_payload(getattr(obj, "assigned_manager", None))

    def get_status(self, obj):
        return normalize_quote_request_status(obj.status)

    def get_status_label(self, obj):
        return quote_request_status_label(self.get_status(obj))


class DashboardQuoteRequestSummarySerializer(serializers.ModelSerializer):
    source_draft_reference = serializers.CharField(source="source_draft.draft_reference", read_only=True)
    latest_response = serializers.SerializerMethodField()
    raw_status = serializers.CharField(source="status", read_only=True)
    status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()

    class Meta:
        model = QuoteRequest
        fields = [
            "id",
            "request_reference",
            "shop",
            "status",
            "raw_status",
            "status_label",
            "customer_name",
            "customer_email",
            "customer_phone",
            "source_draft_reference",
            "request_snapshot",
            "latest_response",
            "created_at",
            "updated_at",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor != OPS_ACTOR:
            data.pop("request_snapshot", None)
        if actor == CLIENT_ACTOR:
            data.pop("shop", None)
        if actor == SHOP_ACTOR:
            # Law 31/printer: never client identity (keys removed entirely).
            data = strip_forbidden_keys(data, SHOP_ACTOR)
            return data
        # LAW 37-41: default deny for partner/public viewers.
        if actor != OPS_ACTOR:
            user = getattr(request, "user", None)
            is_owning_client = actor == CLIENT_ACTOR and getattr(user, "id", None) in {
                getattr(instance, "created_by_id", None),
                getattr(instance, "on_behalf_of_id", None),
            }
            visible = is_owning_client or (
                actor == PARTNER_ACTOR
                and manager_can_see_client_identity(
                    user,
                    client_user=client_user_for_quote_request(instance),
                    quote_request=instance,
                )
            )
            if not visible:
                if "customer_name" in data:
                    data["customer_name"] = first_name_from_text(data.get("customer_name"))
                data["customer_email"] = ""
                data["customer_phone"] = ""
                if isinstance(data.get("request_snapshot"), dict):
                    data["request_snapshot"] = scrub_client_pii(data["request_snapshot"], visible=False)
        return data

    def get_latest_response(self, obj):
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        
        latest_response_id = getattr(obj, "latest_response_id", None)
        if not latest_response_id:
            return None
            
        raw_status = getattr(obj, "latest_response_status", "")
        normalized_status = normalize_quote_response_status(raw_status)
        
        raw_snapshot = getattr(obj, "latest_response_snapshot", None)
        raw_revised = getattr(obj, "latest_revised_pricing_snapshot", None)
        
        data = {
            "id": latest_response_id,
            "quote_reference": getattr(obj, "latest_response_reference", ""),
            "status": normalized_status,
            "raw_status": raw_status,
            "status_label": quote_response_status_label(normalized_status),
            "total": _client_visible_quote_total(getattr(obj, "latest_response_total", None), raw_snapshot),
            "speed": buyer_speed_from_snapshot(raw_snapshot),
            "speed_options": buyer_speed_options_from_snapshot(raw_snapshot),
            # Due date before payment: selected speed's frozen ready_by.
            "ready_by": (
                (buyer_speed_from_snapshot(raw_snapshot) or {}).get("ready_by")
                or next(
                    (o.get("ready_by") for o in buyer_speed_options_from_snapshot(raw_snapshot) if o.get("ready_by")),
                    None,
                )
            ),
            "created_at": getattr(obj, "latest_response_created_at", None),
            "sent_at": getattr(obj, "latest_response_sent_at", None),
        }
        
        if actor == OPS_ACTOR:
            data["response_snapshot"] = raw_snapshot
            data["revised_pricing_snapshot"] = raw_revised
            
        return data

    def get_status(self, obj):
        return normalize_quote_request_status(obj.status)

    def get_status_label(self, obj):
        return quote_request_status_label(self.get_status(obj))


class QuoteResponseCreateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["draft", "sent", "modified", "accepted", "rejected", "expired"])
    response_snapshot = serializers.JSONField()
    revised_pricing_snapshot = serializers.JSONField(required=False)
    total = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    note = serializers.CharField(required=False, allow_blank=True)
    turnaround_days = serializers.IntegerField(required=False, min_value=0)
    turnaround_hours = serializers.IntegerField(required=False, min_value=1)

    def validate_status(self, value):
        normalized = denormalize_quote_response_status(value)
        if normalized not in {
            QuoteOfferStatus.PENDING,
            QuoteOfferStatus.SENT,
            QuoteOfferStatus.MODIFIED,
            QuoteOfferStatus.ACCEPTED,
            QuoteOfferStatus.REJECTED,
            QuoteOfferStatus.EXPIRED,
        }:
            raise serializers.ValidationError("Unsupported quote response status.")
        return normalized


class QuoteResponseUpdateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["draft", "sent", "modified", "accepted", "rejected", "expired"])
    response_snapshot = serializers.JSONField(required=False)
    revised_pricing_snapshot = serializers.JSONField(required=False)
    total = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    note = serializers.CharField(required=False, allow_blank=True)
    turnaround_days = serializers.IntegerField(required=False, min_value=0)
    turnaround_hours = serializers.IntegerField(required=False, min_value=1)

    def validate_status(self, value):
        normalized = denormalize_quote_response_status(value)
        if normalized not in {
            QuoteOfferStatus.PENDING,
            QuoteOfferStatus.SENT,
            QuoteOfferStatus.MODIFIED,
            QuoteOfferStatus.ACCEPTED,
            QuoteOfferStatus.REJECTED,
            QuoteOfferStatus.EXPIRED,
        }:
            raise serializers.ValidationError("Unsupported quote response status.")
        return normalized


# DEPRECATED (Stage 1C): legacy quote response shape. New clients use the one
# Quote envelope at quote-cards/<legacy_type>/<pk>/.
class QuoteResponseReadSerializer(serializers.ModelSerializer):
    request_reference = serializers.CharField(source="quote_request.request_reference", read_only=True)
    shop_name = serializers.SerializerMethodField()
    shop_slug = serializers.SerializerMethodField()
    raw_status = serializers.CharField(source="status", read_only=True)
    created_by_name = serializers.CharField(source="created_by.get_full_name", read_only=True)
    status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()
    share_token = serializers.SerializerMethodField()
    whatsapp_available = serializers.SerializerMethodField()
    whatsapp_url = serializers.SerializerMethodField()
    whatsapp_label = serializers.SerializerMethodField()
    conversation = serializers.SerializerMethodField()
    response_snapshot = serializers.SerializerMethodField()
    revised_pricing_snapshot = serializers.SerializerMethodField()
    total = serializers.SerializerMethodField()
    expires_at = serializers.DateTimeField(read_only=True)
    is_expired = serializers.SerializerMethodField()
    speed = serializers.SerializerMethodField()
    speed_options = serializers.SerializerMethodField()
    ready_by = serializers.SerializerMethodField()

    class Meta:
        model = Quote
        fields = [
            "id",
            "quote_reference",
            "quote_request",
            "request_reference",
            "shop",
            "shop_name",
            "shop_slug",
            "status",
            "raw_status",
            "status_label",
            "total",
            "expires_at",
            "is_expired",
            "note",
            "turnaround_days",
            "turnaround_hours",
            "estimated_ready_at",
            "human_ready_text",
            "turnaround_label",
            "speed",
            "speed_options",
            "ready_by",
            "response_snapshot",
            "revised_pricing_snapshot",
            "accepted_at",
            "rejected_at",
            "rejection_reason",
            "rejection_message",
            "revision_number",
            "pricing_locked_at",
            "created_at",
            "sent_at",
            "conversation",
            "whatsapp_available",
            "whatsapp_url",
            "whatsapp_label",
            "share_token",
            "created_by_name",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        actor = self._visibility_actor(instance)
        if actor != OPS_ACTOR:
            data.pop("response_snapshot", None)
            data.pop("revised_pricing_snapshot", None)
        if actor == CLIENT_ACTOR:
            for key in ("shop", "shop_name", "shop_slug"):
                data.pop(key, None)
        return data

    def get_status(self, obj):
        if obj.is_expired and obj.status in {QuoteOfferStatus.SENT, QuoteOfferStatus.REVISED, QuoteOfferStatus.MODIFIED}:
            return QuoteOfferStatus.EXPIRED
        return normalize_quote_response_status(obj.status)

    def get_is_expired(self, obj):
        return obj.is_expired and obj.status != QuoteOfferStatus.ACCEPTED

    def get_total(self, obj):
        actor = self._visibility_actor(obj)
        if actor in {SHOP_ACTOR, OPS_ACTOR, PARTNER_ACTOR}:
            return obj.total
        response_snapshot = _as_dict(obj.response_snapshot)
        customer_pricing = _as_dict(response_snapshot.get("customer_pricing"))
        return (
            _quote_financial_split_client_total(obj)
            or customer_pricing.get("final_client_price")
            or customer_pricing.get("estimated_total")
            or obj.total
        )

    def get_speed(self, obj):
        return buyer_speed_from_snapshot(obj.response_snapshot)

    def get_speed_options(self, obj):
        return buyer_speed_options_from_snapshot(obj.response_snapshot)

    def get_ready_by(self, obj):
        if obj.estimated_ready_at:
            return obj.estimated_ready_at.isoformat()
        speed = buyer_speed_from_snapshot(obj.response_snapshot) or {}
        if speed.get("ready_by"):
            return speed["ready_by"]
        for option in buyer_speed_options_from_snapshot(obj.response_snapshot):
            if option.get("ready_by"):
                return option["ready_by"]
        return None

    def get_shop_name(self, obj):
        actor = self._visibility_actor(obj)
        topology_mode = resolve_topology_mode_for_quote_request(obj.quote_request)
        if actor == CLIENT_ACTOR:
            return project_client_counterparty_name(
                fallback_name=obj.shop.name if obj.shop_id else None,
                topology_mode=topology_mode,
                request_snapshot=getattr(obj.quote_request, "request_snapshot", None),
                response_snapshot=obj.response_snapshot,
            )
        return project_identity(obj.shop.name if obj.shop_id else None, actor=actor, topology_mode=topology_mode)

    def get_shop_slug(self, obj):
        actor = self._visibility_actor(obj)
        topology_mode = resolve_topology_mode_for_quote_request(obj.quote_request)
        if actor in {SHOP_ACTOR, OPS_ACTOR, PARTNER_ACTOR} or topology_mode == "marketplace_legacy":
            return obj.shop.slug if obj.shop_id else ""
        return "partner"

    def _visibility_actor(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            if getattr(user, "is_staff", False):
                return OPS_ACTOR
            if getattr(user, "id", None) == obj.shop.owner_id:
                return SHOP_ACTOR
            if getattr(user, "role", None) == "broker":
                return PARTNER_ACTOR
        return CLIENT_ACTOR

    def get_share_token(self, obj):
        link = obj.share_links.first()
        return link.token if link else None

    def get_status_label(self, obj):
        return quote_response_status_label(self.get_status(obj))

    def get_response_snapshot(self, obj):
        actor = self._visibility_actor(obj)
        if actor == OPS_ACTOR:
            return obj.response_snapshot
        return None

    def get_revised_pricing_snapshot(self, obj):
        actor = self._visibility_actor(obj)
        if actor == OPS_ACTOR:
            return obj.revised_pricing_snapshot
        return None

    def _whatsapp_handoff(self, obj):
        request = self.context.get("request")
        viewer_role = "buyer"
        request_user = getattr(request, "user", None) if request else None
        if request_user and getattr(request_user, "id", None) == obj.shop.owner_id:
            viewer_role = "shop"
        return build_quote_request_whatsapp_handoff(obj.quote_request, viewer_role=viewer_role)

    def get_whatsapp_available(self, obj):
        return self._whatsapp_handoff(obj).get("available", False)

    def get_whatsapp_url(self, obj):
        return self._whatsapp_handoff(obj).get("url", "")

    def get_whatsapp_label(self, obj):
        return self._whatsapp_handoff(obj).get("label", "")

    def get_conversation(self, obj):
        messages = obj.messages.all()
        quote_request = obj.quote_request
        user_id = getattr(getattr(self.context.get("request"), "user", None), "id", None)
        if quote_request.assigned_manager_id and user_id in {
            quote_request.created_by_id,
            quote_request.on_behalf_of_id,
            quote_request.assigned_manager_id,
        }:
            # A client and their manager have one conversation. Every new price is a
            # new quote, and the messages about the earlier ones must not disappear.
            # A quote that is still being prepared stays the manager's own business.
            messages = QuoteRequestMessage.objects.filter(quote_request=quote_request, quote__isnull=False).exclude(
                quote__status=QuoteOfferStatus.PENDING
            )
        messages = messages.select_related("sender").order_by("created_at", "id")
        return QuoteConversationMessageSerializer(
            messages, many=True, context=self.context
        ).data


class QuoteConversationMessageSerializer(serializers.ModelSerializer):
    request_id = serializers.IntegerField(source="quote_request_id", read_only=True)
    response_id = serializers.IntegerField(source="quote_id", read_only=True)
    sender_name = serializers.SerializerMethodField()
    sender_role = serializers.SerializerMethodField()
    message = serializers.CharField(source="body", read_only=True)
    message_type = serializers.SerializerMethodField()
    recipient_user_id = serializers.IntegerField(source="recipient_id", read_only=True)
    recipient_shop_id = serializers.IntegerField(source="shop_id", read_only=True)
    is_read = serializers.SerializerMethodField()

    class Meta:
        model = QuoteRequestMessage
        fields = [
            "id",
            "request_id",
            "response_id",
            "sender_name",
            "sender_role",
            "recipient_user_id",
            "recipient_shop_id",
            "message_type",
            "subject",
            "message",
            "proposed_price",
            "proposed_turnaround",
            "proposed_quantity",
            "proposed_material",
            "proposed_gsm",
            "proposed_size",
            "proposed_finishing",
            "is_read",
            "read_at",
            "created_at",
            "updated_at",
        ]

    def get_sender_name(self, obj):
        sender = obj.sender
        if not sender:
            return "System"
        full_name = getattr(sender, "name", "") or getattr(sender, "email", "") or "User"
        # LAW 37-41: a client sender's name is masked on manager/shop/unknown
        # projections until escrow/origin. The client's own view and staff keep
        # the full name.
        if obj.sender_role == QuoteRequestMessage.SenderRole.CLIENT:
            request = self.context.get("request")
            user = getattr(request, "user", None)
            actor = resolve_actor(user)
            if actor == OPS_ACTOR:
                return full_name
            if actor == CLIENT_ACTOR:
                owner_ids = {
                    getattr(getattr(obj, "quote_request", None), "created_by_id", None),
                    getattr(getattr(obj, "quote_request", None), "on_behalf_of_id", None),
                }
                if getattr(user, "id", None) == sender.id or getattr(user, "id", None) in owner_ids:
                    return full_name
            if actor == SHOP_ACTOR:
                return "Client"
            if actor == PARTNER_ACTOR and manager_can_see_client_identity(
                user,
                client_user=sender,
                job=getattr(obj, "managed_job", None),
                quote_request=getattr(obj, "quote_request", None),
            ):
                return full_name
            return first_name_from_text(full_name, fallback="Client")
        return full_name

    def get_sender_role(self, obj):
        if obj.sender_role == QuoteRequestMessage.SenderRole.SHOP:
            return "shop_owner"
        return obj.sender_role

    def get_message_type(self, obj):
        return obj.conversation_type or obj.message_type

    def get_is_read(self, obj):
        return obj.read_at is not None


class ClientResponseRejectSerializer(serializers.Serializer):
    reason = serializers.CharField(required=True, allow_blank=False, max_length=255)
    message = serializers.CharField(required=False, allow_blank=True)


class ClientResponseReplySerializer(serializers.Serializer):
    message_type = serializers.ChoiceField(
        choices=QuoteRequestMessage.ConversationType.choices,
    )
    subject = serializers.CharField(required=False, allow_blank=True)
    message = serializers.CharField(required=True, allow_blank=False)
    proposed_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    proposed_turnaround = serializers.CharField(required=False, allow_blank=True)
    proposed_quantity = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    proposed_material = serializers.CharField(required=False, allow_blank=True)
    proposed_gsm = serializers.CharField(required=False, allow_blank=True)
    proposed_size = serializers.CharField(required=False, allow_blank=True)
    proposed_finishing = serializers.JSONField(required=False)

    def validate_message_type(self, value):
        allowed = {
            QuoteRequestMessage.ConversationType.CLIENT_QUESTION,
            QuoteRequestMessage.ConversationType.CLIENT_COUNTER_OFFER,
            QuoteRequestMessage.ConversationType.CLIENT_CHANGE_REQUEST,
            QuoteRequestMessage.ConversationType.CLIENT_FILE_UPDATE,
        }
        if value not in allowed:
            raise serializers.ValidationError("Unsupported client conversation type.")
        return value


class ShopResponseReplySerializer(serializers.Serializer):
    subject = serializers.CharField(required=False, allow_blank=True)
    message = serializers.CharField(required=True, allow_blank=False)
    proposed_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    proposed_turnaround = serializers.CharField(required=False, allow_blank=True)
    proposed_quantity = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    proposed_material = serializers.CharField(required=False, allow_blank=True)
    proposed_gsm = serializers.CharField(required=False, allow_blank=True)
    proposed_size = serializers.CharField(required=False, allow_blank=True)
    proposed_finishing = serializers.JSONField(required=False)


class ClientResponseListItemSerializer(serializers.ModelSerializer):
    request_id = serializers.IntegerField(source="quote_request_id", read_only=True)
    currency = serializers.CharField(source="shop.currency", read_only=True)
    price = serializers.DecimalField(source="total", max_digits=12, decimal_places=2, read_only=True)
    status = serializers.SerializerMethodField()
    latest_message = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    payment = serializers.SerializerMethodField()
    per_piece = serializers.SerializerMethodField()
    spec_summary = serializers.SerializerMethodField()
    delivery = serializers.SerializerMethodField()
    ready_text = serializers.SerializerMethodField()
    holder = serializers.SerializerMethodField()
    price_updated = serializers.SerializerMethodField()
    price_updated_old_total = serializers.SerializerMethodField()
    price_updated_new_total = serializers.SerializerMethodField()
    price_acknowledged_at = serializers.SerializerMethodField()
    date_updated = serializers.SerializerMethodField()
    date_updated_old = serializers.SerializerMethodField()
    date_updated_new = serializers.SerializerMethodField()
    date_acknowledged_at = serializers.SerializerMethodField()
    due_date = serializers.SerializerMethodField()
    speed = serializers.SerializerMethodField()
    speed_options = serializers.SerializerMethodField()

    class Meta:
        model = Quote
        fields = [
            "id",
            "request_id",
            "price",
            "currency",
            "turnaround_days",
            "turnaround_hours",
            "status",
            "latest_message",
            "unread_count",
            "payment",
            "per_piece",
            "spec_summary",
            "delivery",
            "ready_text",
            "holder",
            "price_updated",
            "price_updated_old_total",
            "price_updated_new_total",
            "price_acknowledged_at",
            "date_updated",
            "date_updated_old",
            "date_updated_new",
            "date_acknowledged_at",
            "due_date",
            "speed",
            "speed_options",
            "created_at",
            "updated_at",
        ]

    def _request(self, obj):
        return obj.quote_request

    def get_per_piece(self, obj):
        return _buyer_per_piece(obj.quote_request, obj.total)

    def get_spec_summary(self, obj):
        return _buyer_spec_summary(obj.quote_request)

    def get_delivery(self, obj):
        return _buyer_delivery(obj.quote_request)

    def get_ready_text(self, obj):
        return (
            getattr(obj, "human_ready_text", "")
            or getattr(obj, "turnaround_label", "")
            or ""
        )

    def get_holder(self, obj):
        return _buyer_holder(obj.quote_request)

    def get_price_updated(self, obj):
        return bool(getattr(obj.quote_request, "price_updated", False))

    def get_price_updated_old_total(self, obj):
        return getattr(obj.quote_request, "price_updated_old_total", None)

    def get_price_updated_new_total(self, obj):
        return getattr(obj.quote_request, "price_updated_new_total", None)

    def get_price_acknowledged_at(self, obj):
        return getattr(obj.quote_request, "price_acknowledged_at", None)

    def get_date_updated(self, obj):
        return bool(getattr(obj.quote_request, "date_updated", False))

    def get_date_updated_old(self, obj):
        return getattr(obj.quote_request, "date_updated_old", None)

    def get_date_updated_new(self, obj):
        return getattr(obj.quote_request, "date_updated_new", None)

    def get_date_acknowledged_at(self, obj):
        return getattr(obj.quote_request, "date_acknowledged_at", None)

    def get_due_date(self, obj):
        return getattr(obj.quote_request, "due_date", None)

    def get_speed(self, obj):
        return buyer_speed_from_snapshot(obj.response_snapshot)

    def get_speed_options(self, obj):
        return buyer_speed_options_from_snapshot(obj.response_snapshot)

    def get_payment(self, obj):
        payment = obj.payments.order_by("-created_at", "-id").first()
        if payment is None:
            return None
        from payments.outcomes import payment_outcome

        return {
            "id": payment.id,
            "status": payment.status,
            "payer_phone": payment.payer_phone,
            # Buyer-visible outcome so the payment section can render the last
            # attempt's result (and block re-payment) on first paint.
            "outcome": payment_outcome(payment),
        }

    def get_latest_message(self, obj):
        latest = obj.messages.order_by("-created_at", "-id").first()
        if not latest:
            return ""
        return latest.body

    def get_status(self, obj):
        return normalize_quote_response_status(obj.status)

    def get_unread_count(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            return 0
        return obj.messages.filter(
            recipient=user,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            read_at__isnull=True,
        ).count()


class ClientQuoteItemDetailSerializer(serializers.ModelSerializer):
    """Nested item serializer for client-facing detail with production readout."""
    product_name = serializers.SerializerMethodField()
    finishings = serializers.SerializerMethodField()
    finishing_summary = serializers.SerializerMethodField()

    class Meta:
        model = QuoteItem
        fields = [
            "id",
            "item_type",
            "product_name",
            "title",
            "spec_text",
            "quantity",
            "chosen_width_mm",
            "chosen_height_mm",
            "sides",
            "color_mode",
            "special_instructions",
            "finishings",
            "finishing_summary",
        ]

    def get_product_name(self, obj):
        if obj.item_type == "PRODUCT" and obj.product_id:
            return obj.product.name
        return obj.title or ""

    def get_finishings(self, obj):
        finishings = []
        for finishing in obj.finishings.all().select_related("finishing_rate"):
            rate = getattr(finishing, "finishing_rate", None)
            label = getattr(rate, "name", "") or ""
            if rate is not None and hasattr(rate, "get_code_display"):
                try:
                    label = rate.get_code_display() or label
                except Exception:
                    label = label or ""
            finishings.append(
                {
                    "id": finishing.id,
                    "finishing_rate_name": label,
                    "selected_side": finishing.selected_side,
                }
            )
        return finishings

    def get_finishing_summary(self, obj):
        names = []
        for finishing in obj.finishings.all().select_related("finishing_rate"):
            rate = getattr(finishing, "finishing_rate", None)
            if rate is None:
                continue
            try:
                label = rate.get_code_display() if hasattr(rate, "get_code_display") else getattr(rate, "name", "")
            except Exception:
                label = getattr(rate, "name", "")
            if label:
                names.append(label)
        return ", ".join(names) if names else "None"


class ClientQuoteRequestDetailSerializer(serializers.ModelSerializer):
    """
    Comprehensive serializer for client-facing request detail page.
    Aggregates responses from all sibling requests (broadcast group).
    """

    shop_name = serializers.SerializerMethodField()
    shop_slug = serializers.SerializerMethodField()
    shop_currency = serializers.CharField(source="shop.currency", read_only=True)
    items = ClientQuoteItemDetailSerializer(many=True, read_only=True)
    attachments = QuoteRequestAttachmentSerializer(many=True, read_only=True)
    artwork = serializers.SerializerMethodField()
    sibling_responses = serializers.SerializerMethodField()
    responses = serializers.SerializerMethodField()
    managed_job = serializers.SerializerMethodField()
    tracking_token = serializers.SerializerMethodField()
    public_token = serializers.SerializerMethodField()
    code = serializers.SerializerMethodField()
    tracking_url = serializers.SerializerMethodField()
    assigned_manager = serializers.SerializerMethodField()
    # Who-has-it / what-next state for the buyer: a response deadline is only
    # exposed when a real manager was actually assigned one (enforced by the
    # overdue sweep), never for the Printy matching queue.
    expected_manager_response_by = serializers.SerializerMethodField()
    manager_response_overdue = serializers.SerializerMethodField()
    awaiting_manager_match = serializers.SerializerMethodField()
    manager_declined = serializers.SerializerMethodField()
    manager_selection_mode = serializers.CharField(read_only=True)
    delivery_location = serializers.SerializerMethodField()
    latest_response = serializers.SerializerMethodField()
    spec_summary = serializers.SerializerMethodField()
    delivery = serializers.SerializerMethodField()
    raw_status = serializers.CharField(source="status", read_only=True)
    status = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()

    class Meta:
        model = QuoteRequest
        fields = [
            "id",
            "request_reference",
            "shop",
            "shop_name",
            "shop_slug",
            "shop_currency",
            "status",
            "raw_status",
            "status_label",
            "customer_name",
            "customer_email",
            "customer_phone",
            "assigned_manager",
            "expected_manager_response_by",
            "manager_response_overdue",
            "awaiting_manager_match",
            "manager_declined",
            "manager_selection_mode",
            "notes",
            "delivery_preference",
            "delivery_address",
            "delivery_location",
            "latest_response",
            "spec_summary",
            "delivery",
            "request_snapshot",
            "items",
            "attachments",
            "artwork",
            "responses",
            "sibling_responses",
            "managed_job",
            "tracking_token",
            "public_token",
            "code",
            "tracking_url",
            "created_at",
            "updated_at",
        ]

    def get_code(self, obj):
        from jobs.job_codes import quote_request_code

        return quote_request_code(obj)

    def get_tracking_url(self, obj):
        from jobs.job_codes import quote_request_code, tracking_url

        return tracking_url(quote_request_code(obj))

    def get_status(self, obj):
        return normalize_quote_request_status(obj.status)

    def get_assigned_manager(self, obj):
        return _assigned_manager_payload(_effective_assigned_manager(obj))

    def get_expected_manager_response_by(self, obj):
        from quotes.manager_response import expected_response_by_for_manager

        manager = _effective_assigned_manager(obj)
        if expected_response_by_for_manager(manager) is None:
            return None
        expected = getattr(obj, "expected_manager_response_by", None)
        return expected.isoformat() if expected is not None else None

    def get_manager_response_overdue(self, obj):
        from quotes.manager_response import manager_response_overdue

        return manager_response_overdue(obj)

    def get_awaiting_manager_match(self, obj):
        from quotes.manager_response import awaiting_manager_match

        return awaiting_manager_match(obj, manager=_effective_assigned_manager(obj))

    def get_manager_declined(self, obj):
        from quotes.manager_response import manager_declined

        return manager_declined(obj)

    def get_artwork(self, obj):
        return build_request_artwork_payload(obj, self.context.get("request"))

    def get_delivery_location(self, obj):
        snapshot = _as_dict(getattr(obj, "request_snapshot", None))
        delivery = _as_dict(snapshot.get("delivery"))
        location = (
            snapshot.get("delivery_location")
            or snapshot.get("delivery_location_name")
            or delivery.get("location")
            or delivery.get("location_name")
        )
        if isinstance(location, dict):
            return location.get("name") or location.get("label") or location
        return location

    def get_spec_summary(self, obj):
        return _buyer_spec_summary(obj)

    def get_delivery(self, obj):
        return _buyer_delivery(obj)

    def get_latest_response(self, obj):
        latest = obj.quotes.exclude(status=QuoteOfferStatus.PENDING).order_by("-created_at", "-id").first()
        if latest is None:
            return None
        snapshot = latest.response_snapshot
        client_total = _client_visible_quote_total(
            latest.total,
            snapshot,
            client_total=_quote_financial_split_client_total(latest),
        )
        return {
            "id": latest.id,
            "quote_reference": latest.quote_reference,
            "status": normalize_quote_response_status(latest.status),
            "raw_status": latest.status,
            "status_label": quote_response_status_label(normalize_quote_response_status(latest.status)),
            "total": client_total,
            "per_piece": _buyer_per_piece(obj, client_total),
            "turnaround_days": latest.turnaround_days,
            "turnaround_hours": latest.turnaround_hours,
            "estimated_ready_at": latest.estimated_ready_at,
            # Due date before payment: selected speed's frozen ready_by.
            "ready_by": (
                (buyer_speed_from_snapshot(snapshot) or {}).get("ready_by")
                or next(
                    (o.get("ready_by") for o in buyer_speed_options_from_snapshot(snapshot) if o.get("ready_by")),
                    None,
                )
                or (latest.estimated_ready_at.isoformat() if latest.estimated_ready_at else None)
            ),
            "human_ready_text": latest.human_ready_text,
            "turnaround_label": latest.turnaround_label,
            "speed": buyer_speed_from_snapshot(snapshot),
            "speed_options": buyer_speed_options_from_snapshot(snapshot),
            "created_at": latest.created_at,
            "sent_at": latest.sent_at,
        }

    def get_shop_name(self, obj):
        topology_mode = resolve_topology_mode_for_quote_request(obj)
        return project_client_counterparty_name(
            fallback_name=obj.shop.name if obj.shop_id else None,
            topology_mode=topology_mode,
            request_snapshot=obj.request_snapshot,
        )

    def get_shop_slug(self, obj):
        topology_mode = resolve_topology_mode_for_quote_request(obj)
        if topology_mode == "marketplace_legacy":
            return obj.shop.slug if obj.shop_id else ""
        return "partner"

    def get_status_label(self, obj):
        return quote_request_status_label(self.get_status(obj))

    def get_sibling_responses(self, obj):
        return self.get_responses(obj)

    def get_responses(self, obj):
        source_draft = obj.source_draft
        if not source_draft:
            siblings = [obj]
        else:
            siblings = source_draft.generated_requests.all().select_related("shop")

        responses = []
        for sib in siblings:
            # Only show responses that are sent/accepted/etc, not pending drafts
            latest = sib.quotes.exclude(status=QuoteOfferStatus.PENDING).order_by("-created_at").first()
            if latest:
                # We want the full QuoteResponseReadSerializer to give all the details requested
                responses.append(QuoteResponseReadSerializer(latest, context=self.context).data)
        return responses

    def get_managed_job(self, obj):
        managed_job = obj.managed_jobs.order_by("-id").first()
        if not managed_job:
            return None
        return {
            "id": managed_job.id,
            "managed_reference": managed_job.managed_reference,
            "status": managed_job.status,
            "payment_status": managed_job.payment_status,
            "assignment_status": managed_job.assignment_status,
            "fee_waived": managed_job.fee_waived,
            "client_total": str(managed_job.client_total) if managed_job.client_total is not None else None,
            "tracking_token": str(managed_job.tracking_token) if managed_job.tracking_token else None,
            "public_token": None,
        }

    def get_tracking_token(self, obj):
        managed_job = obj.managed_jobs.order_by("-id").first()
        if not managed_job or not managed_job.tracking_token:
            return None
        return str(managed_job.tracking_token)

    def get_public_token(self, obj):
        return None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Law 1.3 / buyer-manager relationship: the buyer never sees the
        # production shop's identity on their request.
        for key in ("shop", "shop_name", "shop_slug", "shop_currency"):
            data.pop(key, None)
        data["request_snapshot"] = project_request_snapshot_for_client(instance.request_snapshot)
        # The manager writes this reason for the client.
        declined = _as_dict(_as_dict(instance.request_snapshot).get("manager_declined"))
        data["decline_reason"] = (
            str(declined.get("reason") or "") if instance.status == QuoteStatus.REJECTED else ""
        )
        # LAW 37-41: this shape is the buyer's own view. A manager viewer
        # gets first name only (and a scrubbed snapshot) unless entitled.
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor == PARTNER_ACTOR:
            user = getattr(request, "user", None)
            visible = manager_can_see_client_identity(
                user,
                client_user=client_user_for_quote_request(instance),
                quote_request=instance,
            )
            if not visible:
                if "customer_name" in data:
                    data["customer_name"] = first_name_from_text(data.get("customer_name"))
                data["customer_email"] = ""
                data["customer_phone"] = ""
                data["request_snapshot"] = scrub_client_pii(data.get("request_snapshot"), visible=False)
        return data


class RateWizardValueSerializer(serializers.Serializer):
    key = serializers.CharField()
    value = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)


class RateWizardStepActionSerializer(serializers.Serializer):
    shop_slug = serializers.CharField(required=False, allow_blank=True)
    step_key = serializers.CharField()
    quantity = serializers.IntegerField(required=False, min_value=1)
    values = RateWizardValueSerializer(many=True, required=False, default=list)


class PublicRateWizardPreviewSerializer(serializers.Serializer):
    preset_key = serializers.CharField()
    quantity = serializers.IntegerField(min_value=1)
    rates = serializers.DictField(child=serializers.DecimalField(max_digits=12, decimal_places=2, allow_null=True), required=False, default=dict)


class MvpRateCardPaperRowSerializer(serializers.Serializer):
    key = serializers.CharField(required=False, allow_blank=True)
    id = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)
    paper_name = serializers.CharField(required=False, allow_blank=True)
    gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    paper_type = serializers.CharField(required=False, allow_blank=True)
    category = serializers.CharField(required=False, allow_blank=True)
    size = serializers.CharField(required=False, allow_blank=True)
    paper_base_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    single_print_base = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    double_print_base = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    heavy_paper_surcharge = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    surcharge_threshold_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    single_side_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    double_side_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    # Law 11.3: explicit per-row overrides; null/absent means "follow master".
    override_single_print = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    override_double_print = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    override_surcharge = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    supports_double_side = serializers.BooleanField(required=False, allow_null=True)
    double_sided_enabled = serializers.BooleanField(required=False, allow_null=True)
    is_sticker_stock = serializers.BooleanField(required=False, allow_null=True)
    active = serializers.BooleanField(required=False, default=False)


class MvpRateCardFinishingRowSerializer(serializers.Serializer):
    key = serializers.CharField(required=False, allow_blank=True)
    id = serializers.CharField(required=False, allow_blank=True)
    label = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    pricing_mode = serializers.CharField(required=False, allow_blank=True, default="flat_per_job")
    unit = serializers.CharField(required=False, allow_blank=True)
    price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    minimum_charge = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    # Law 11.3: per-row overrides; null/absent means "follow master/default".
    override_rate = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    override_minimum = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    active = serializers.BooleanField(required=False, default=False)


class MvpRateCardMasterSettingsSerializer(serializers.Serializer):
    """Law 11.3 master inputs. Every field is optional; missing values fall
    back to the preset defaults."""

    single_print = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    double_print = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    surcharge = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    surcharge_threshold_gsm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    gloss_first_side = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    matt_first_side = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    lamination_second_multiplier = serializers.DecimalField(max_digits=6, decimal_places=2, required=False, allow_null=True)

    def validate(self, attrs):
        # Drop nulls so the resolver applies preset defaults for blank inputs.
        return {key: value for key, value in attrs.items() if value is not None}


class MvpRateCardShopDetailsSerializer(serializers.Serializer):
    shop_name = serializers.CharField(required=False, allow_blank=True, default="")
    whatsapp_number = serializers.CharField(required=False, allow_blank=True, default="")
    location_area = serializers.CharField(required=False, allow_blank=True, default="")
    # LAW 17: the shop's estimated standard turnaround in business hours.
    standard_turnaround_hours = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=2000,
    )

    def to_internal_value(self, data):
        # The setup response represents "not configured yet" as "". That value
        # is read back into the editor and sent on the next save, so accept it
        # here instead of failing IntegerField validation.
        if isinstance(data, dict):
            value = data.get("standard_turnaround_hours")
            if isinstance(value, str) and not value.strip():
                data = {**data, "standard_turnaround_hours": None}
        return super().to_internal_value(data)


class MvpRateCardPublicShopSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True, default="")
    whatsapp = serializers.CharField(required=False, allow_blank=True, default="")
    location = serializers.CharField(required=False, allow_blank=True, default="")


LEGACY_MVP_FINISHING_KEY_ALIASES = {
    "matte_lamination": "matte_lamination_double",
    "gloss_lamination": "gloss_lamination_double",
}


def _normalize_mvp_finishing_rows(rows):
    normalized_rows = []
    for row in rows or []:
        current = dict(row or {})
        key = str(current.get("key") or "").strip()
        if key in LEGACY_MVP_FINISHING_KEY_ALIASES:
            current["key"] = LEGACY_MVP_FINISHING_KEY_ALIASES[key]
        normalized_rows.append(current)
    return normalized_rows


def _validate_mvp_rate_card_keys(*, rows, field_name: str, allowed_keys: set[str]):
    invalid_rows = []
    for idx, row in enumerate(rows or []):
        key = str((row or {}).get("key") or "").strip()
        if key and key not in allowed_keys:
            invalid_rows.append({idx: {"key": ["Unknown predefined product key."]}})
    if invalid_rows:
        raise serializers.ValidationError({field_name: invalid_rows})


class MvpRateCardPreviewSerializer(serializers.Serializer):
    paper_prices = MvpRateCardPaperRowSerializer(many=True, required=False, default=list)
    finishings = MvpRateCardFinishingRowSerializer(many=True, required=False, default=list)
    paper_rows = MvpRateCardPaperRowSerializer(many=True, required=False, default=list)
    finishing_rows = MvpRateCardFinishingRowSerializer(many=True, required=False, default=list)
    master_settings = MvpRateCardMasterSettingsSerializer(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        attrs["paper_rows"] = attrs.get("paper_prices") or attrs.get("paper_rows") or []
        attrs["finishing_rows"] = _normalize_mvp_finishing_rows(attrs.get("finishings") or attrs.get("finishing_rows") or [])
        _validate_mvp_rate_card_keys(
            rows=attrs["paper_rows"],
            field_name="paper_prices",
            allowed_keys=set(PAPER_DEFINITION_BY_KEY.keys()),
        )
        _validate_mvp_rate_card_keys(
            rows=attrs["finishing_rows"],
            field_name="finishings",
            allowed_keys=set(FINISHING_DEFINITION_BY_KEY.keys()),
        )
        return attrs


class MvpRateCardSetupSerializer(serializers.Serializer):
    paper_prices = MvpRateCardPaperRowSerializer(many=True, required=False, default=list)
    finishings = MvpRateCardFinishingRowSerializer(many=True, required=False, default=list)
    paper_rows = MvpRateCardPaperRowSerializer(many=True, required=False, default=list)
    finishing_rows = MvpRateCardFinishingRowSerializer(many=True, required=False, default=list)
    shop_details = MvpRateCardShopDetailsSerializer(required=False, default=dict)
    expected_version = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    master_settings = MvpRateCardMasterSettingsSerializer(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        attrs["paper_rows"] = attrs.get("paper_prices") or attrs.get("paper_rows") or []
        attrs["finishing_rows"] = _normalize_mvp_finishing_rows(attrs.get("finishings") or attrs.get("finishing_rows") or [])
        _validate_mvp_rate_card_keys(
            rows=attrs["paper_rows"],
            field_name="paper_prices",
            allowed_keys=set(PAPER_DEFINITION_BY_KEY.keys()),
        )
        _validate_mvp_rate_card_keys(
            rows=attrs["finishing_rows"],
            field_name="finishings",
            allowed_keys=set(FINISHING_DEFINITION_BY_KEY.keys()),
        )
        return attrs


class MvpRateCardTablePreviewSerializer(serializers.Serializer):
    paper_rows = MvpRateCardPaperRowSerializer(many=True, required=False, default=list)
    finishing_rows = MvpRateCardFinishingRowSerializer(many=True, required=False, default=list)
    quantity = serializers.IntegerField(required=False, min_value=1, max_value=1_000_000, default=100)
    product_key = serializers.CharField(required=False, allow_blank=True, default="business-cards")
    finishing_keys = serializers.ListField(
        child=serializers.CharField(allow_blank=False),
        required=False,
        allow_empty=True,
        default=None,
        allow_null=True,
    )
    shop_slug = serializers.CharField(required=False, allow_blank=True)
    master_settings = MvpRateCardMasterSettingsSerializer(required=False, allow_null=True, default=None)
    sides = serializers.ChoiceField(
        choices=["DUPLEX", "SIMPLEX"],
        required=False,
        default="DUPLEX",
    )

    def validate(self, attrs):
        attrs["finishing_rows"] = _normalize_mvp_finishing_rows(attrs.get("finishing_rows") or [])
        _validate_mvp_rate_card_keys(
            rows=attrs["paper_rows"],
            field_name="paper_prices",
            allowed_keys=set(PAPER_DEFINITION_BY_KEY.keys()),
        )
        return attrs


class MvpRateCardPublicSaveSerializer(serializers.Serializer):
    shop = MvpRateCardPublicShopSerializer(required=False, default=dict)
    paper_prices = MvpRateCardPaperRowSerializer(many=True, required=False, default=list)
    finishings = MvpRateCardFinishingRowSerializer(many=True, required=False, default=list)
    master_settings = MvpRateCardMasterSettingsSerializer(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        attrs["shop_details"] = {
            "shop_name": (attrs.get("shop") or {}).get("name", ""),
            "whatsapp_number": (attrs.get("shop") or {}).get("whatsapp", ""),
            "location_area": (attrs.get("shop") or {}).get("location", ""),
        }
        attrs["paper_rows"] = attrs.get("paper_prices") or []
        attrs["finishing_rows"] = _normalize_mvp_finishing_rows(attrs.get("finishings") or [])
        _validate_mvp_rate_card_keys(
            rows=attrs["paper_rows"],
            field_name="paper_prices",
            allowed_keys=set(PAPER_DEFINITION_BY_KEY.keys()),
        )
        _validate_mvp_rate_card_keys(
            rows=attrs["finishing_rows"],
            field_name="finishings",
            allowed_keys=set(FINISHING_DEFINITION_BY_KEY.keys()),
        )
        return attrs
