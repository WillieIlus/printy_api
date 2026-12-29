"""Manager-facing production shop matching."""

from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from django.conf import settings
from django.db.models import Q
from django.utils.text import slugify

from inventory.models import Machine, Paper
from pricing.models import FinishingRate, PrintingRate
from pricing.services.platform_fee_policy import calculate_financial_split
from services.pricing.breakdown_projection import (
    line_items_from_preview,
    production_breakdown_from_preview,
)
from services.pricing.calculator_preview import production_preview_from_engine_payload
from services.pricing.engine import calculate_sheet_pricing
from services.pricing.finishing_normalization import (
    finishing_is_offered_anywhere,
    is_empty_finishing,
    normalize_finishing_slug,
    resolve_finishing_rate_for_slug,
)
from shops.models import Shop


logger = logging.getLogger(__name__)

MAX_MANAGER_MATCHES = 25
SHEET_PRODUCT_TYPES = {
    "business_card",
    "flyer",
    "poster",
    "letterhead",
    "certificate",
    "invitation_card",
    "brochure",
    "sticker",
}
PRODUCT_REQUIRED_FINISHINGS = {
    "business_card": ["cutting"],
}


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _option_shop_name(shop: Shop) -> str:
    """Law 7.4a: a printer option must always carry the shop's own name.

    A blank name is a data error, not something to hide behind an em dash: it
    is logged (with the shop id) so it can be corrected, and the option falls
    back to a stable, non-empty label so the row is still identifiable.
    """
    name = (getattr(shop, "name", "") or "").strip()
    if not name:
        logger.error(
            "production_matching: shop %s has a blank name; printer option "
            "would be unnamed (law 7.4a data error).",
            getattr(shop, "pk", None),
        )
        return "Unnamed print partner"
    return name


def _shop_contact(shop: Shop) -> tuple[str, str]:
    whatsapp = getattr(shop, "public_whatsapp_number", "") or ""
    phone = getattr(shop, "phone_number", "") or ""
    contact = whatsapp or phone
    label = "WhatsApp" if whatsapp else ("Phone" if phone else "")
    return contact, label


def _decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    try:
        if value in (None, ""):
            return default
        return Decimal(str(value))
    except Exception:
        return default


def _money(value: Any) -> str | None:
    amount = _decimal(value)
    if amount <= 0:
        return None
    return str(amount.quantize(Decimal("0.01")))


def _quantize_money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _int(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except Exception:
        return None


def _normal(value: Any) -> str:
    return str(value or "").strip()


def _normalized_key(value: Any) -> str:
    return slugify(_normal(value)).replace("-", "_")


def _millimetres(value: Any) -> Decimal | None:
    """Coerce a millimetre value to Decimal without discarding supplied precision.

    ``int(Decimal("106.9"))`` is 106, which silently shrinks the piece and can
    make an impossible imposition fit. Millimetres are physical measurements, so
    they travel as Decimal all the way to the imposition maths.
    """
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (ArithmeticError, InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed <= 0:
        return None
    return parsed


def _parse_finished_size(payload: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    width = _millimetres(payload.get("width_mm"))
    height = _millimetres(payload.get("height_mm"))
    if width and height:
        return width, height
    raw_value = payload.get("finished_size") or payload.get("size")
    if isinstance(raw_value, dict):
        raw_value = raw_value.get("value") or raw_value.get("label") or raw_value.get("key") or ""
    raw = _normal(raw_value)
    if not raw:
        return None, None
    # The calculator sends catalogue values such as "A5" and "90x55mm". Resolve
    # a catalogue name to its real millimetres before the imposition check, so a
    # named size can never be reported as 0x0.
    from services.pricing.calculator_config import resolve_request_finished_size

    resolved, _is_custom = resolve_request_finished_size(
        _normal(payload.get("product_type")),
        raw,
        width_mm=width,
        height_mm=height,
    )
    if resolved:
        resolved_width = _millimetres(resolved.get("width_mm"))
        resolved_height = _millimetres(resolved.get("height_mm"))
        if resolved_width and resolved_height:
            return resolved_width, resolved_height
    # Tolerate labels that embed a dimension (for example
    # "business_card_90x54") even when the product has no catalogue entry.
    match = re.search(r"(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)", raw)
    if not match:
        return None, None
    return _millimetres(match.group(1)), _millimetres(match.group(2))


def _requested_gsm(payload: dict[str, Any]) -> int | None:
    explicit = _int(payload.get("requested_gsm") or payload.get("paper_gsm"))
    if explicit:
        return explicit
    for key in ("paper_stock", "cover_stock", "insert_stock"):
        match = re.search(r"(\d{2,4})\s*gsm", _normal(payload.get(key)), flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def _requested_paper_category(payload: dict[str, Any]) -> str:
    explicit = _normal(payload.get("requested_paper_category"))
    if explicit:
        return explicit
    paper_type = _normal(payload.get("paper_type"))
    if paper_type:
        return paper_type
    stock = _normal(payload.get("paper_stock")).lower()
    if "artcard" in stock or "art card" in stock:
        return "artcard"
    if "gloss" in stock:
        return "gloss"
    if "matt" in stock or "matte" in stock:
        return "matt"
    if "bond" in stock:
        return "bond"
    if "conqueror" in stock:
        return "conqueror"
    if "tictac" in stock or "sticker" in stock:
        return "tictac"
    return ""


DEFAULT_PAPER_BY_PRODUCT: dict[str, tuple[int, str]] = {
    "business_card": (300, "artcard"),
    "flyer": (150, "matt"),
    "poster": (150, "matt"),
    "letterhead": (80, "bond"),
    "certificate": (250, "artcard"),
    "invitation_card": (300, "artcard"),
    "brochure": (130, "matt"),
    "sticker": (80, "tictac"),
}


def _has_paper_spec(payload: dict[str, Any]) -> bool:
    return bool(
        _normal(payload.get("paper_stock"))
        or _normal(payload.get("paper_type"))
        or _requested_gsm(payload)
        or _requested_paper_category(payload)
    )


def _imply_paper_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    """Fall back to the product's recommended paper when the spec carries no
    paper choice at all (common in manager-led intake). Returns a new payload;
    the original request is never mutated."""
    if _has_paper_spec(payload):
        return payload
    defaults = DEFAULT_PAPER_BY_PRODUCT.get(_normalized_key(payload.get("product_type")))
    if not defaults:
        return payload
    gsm, category = defaults
    implied = dict(payload)
    implied["requested_gsm"] = gsm
    implied["requested_paper_category"] = category
    return implied


def _is_truthy_flag(value: Any) -> bool:
    """Bool-ish flag reader for specs that travel as booleans in one payload
    shape and as "true"/"1" strings in another (stored request snapshots)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "t", "y"}


def _explicit_finishing_requirements(payload: dict[str, Any]) -> list[str]:
    """Finishings the caller has explicitly asked for (lamination plus any
    finishing rows in the request). These must be available or the shop is
    excluded. Structural requirements are handled separately."""
    keys: list[str] = []
    lamination = normalize_finishing_slug(payload.get("lamination") or payload.get("cover_lamination"))
    if lamination and not is_empty_finishing(lamination):
        keys.append(lamination)
    # Round corners travel as a boolean flag (``corner_rounding``) on the
    # manager workspace, not as a finishing row. Map a truthy flag to the
    # canonical requirement so it goes through the same capability gate and
    # ``round_corner_piece`` family resolution as an explicit
    # ``finishings: [{slug: "corner-rounding"}]`` entry (deduped below).
    if _is_truthy_flag(payload.get("corner_rounding")) and "corner-rounding" not in keys:
        keys.append("corner-rounding")
    # Brochures/booklets carry their structural finishing in ``binding_type``
    # (saddle stitch, perfect bind, wire-o). Without it the binding was silently
    # dropped and the shop priced a brochure as if it needed no binding at all.
    binding = normalize_finishing_slug(payload.get("binding_type"))
    if binding and not is_empty_finishing(binding) and binding not in {"none", "no"}:
        keys.append(binding)
    finishings = payload.get("finishings")
    if isinstance(finishings, list):
        for item in finishings:
            if isinstance(item, dict):
                value = item.get("slug") or item.get("key") or item.get("name") or item.get("label")
            else:
                value = item
            key = normalize_finishing_slug(value)
            if key and key not in keys:
                keys.append(key)
    return keys


def _required_finishing_keys(payload: dict[str, Any]) -> list[str]:
    keys = list(PRODUCT_REQUIRED_FINISHINGS.get(_normalized_key(payload.get("product_type")), []))
    for key in _explicit_finishing_requirements(payload):
        if key not in keys:
            keys.append(key)
    return keys


def _global_missing_fields(payload: dict[str, Any]) -> list[str]:
    missing = []
    if not _normal(payload.get("product_type")):
        missing.append("product_type")
    if not _int(payload.get("quantity")):
        missing.append("quantity")
    return missing


def confirmed_printer_shop_queryset():
    """Base queryset of shops a manager is allowed to FIND or PICK as a printer.

    Law 11.7 / Wilson's D4: a shop whose owner has not confirmed its rate card
    must not appear anywhere a manager finds or picks a printer. This single
    helper is the one source of truth for that rule so find-printer surfaces
    (production-matching, shop-options, and the production-shops directory)
    can never drift apart again.

    Shops that never opened the rate-card screen have no setup record and stay
    visible (their seeded pricing is what matching has always used).
    """
    return (
        Shop.objects.filter(is_active=True)
        .exclude(rate_card_setup__is_confirmed=False)
        .distinct()
    )


def _shop_queryset(payload=None):
    qs = confirmed_printer_shop_queryset().select_related("owner").order_by("id")
    # Honour an explicit shop pin so a manager sourcing on behalf of one
    # printer gets that printer only, instead of every shop in the platform.
    if isinstance(payload, dict):
        fixed_slug = str(payload.get("fixed_shop_slug") or "").strip()
        if fixed_slug:
            return qs.filter(slug=fixed_slug)
    return qs[:MAX_MANAGER_MATCHES]


def _machine_fits(machine: Machine, paper: Paper) -> bool:
    width = paper.width_mm or 0
    height = paper.height_mm or 0
    max_width = machine.max_width_mm or 0
    max_height = machine.max_height_mm or 0
    if not width or not height or not max_width or not max_height:
        return True
    return (width <= max_width and height <= max_height) or (height <= max_width and width <= max_height)


def _paper_score(paper: Paper, *, category: str, gsm: int | None) -> tuple[int, int, int, Decimal]:
    category_penalty = 0
    if category and paper.category != category and paper.paper_type.lower() != category.lower():
        category_penalty = 1000
    gsm_penalty = abs(int(paper.gsm or 0) - int(gsm or paper.gsm or 0))
    default_penalty = 0 if paper.is_default else 1
    return category_penalty, gsm_penalty, default_penalty, _decimal(paper.selling_price)


def _candidate_papers(shop: Shop, payload: dict[str, Any]) -> list[Paper]:
    qs = Paper.objects.filter(shop=shop, is_active=True, selling_price__gt=0)
    category = _requested_paper_category(payload)
    gsm = _requested_gsm(payload)
    if category:
        exact_qs = qs.filter(Q(category=category) | Q(paper_type__iexact=category))
        if exact_qs.exists():
            qs = exact_qs
    if gsm:
        close_qs = qs.filter(gsm__gte=max(1, gsm - 40), gsm__lte=gsm + 40)
        if close_qs.exists():
            qs = close_qs
    papers = list(qs.order_by("-is_default", "gsm", "selling_price", "id"))
    return sorted(papers, key=lambda paper: _paper_score(paper, category=category, gsm=gsm))


def _resolve_machine(shop: Shop, paper: Paper, payload: dict[str, Any]) -> Machine | None:
    color_mode = _normal(payload.get("color_mode") or payload.get("colour_mode") or "COLOR").upper()
    sides = _normal(payload.get("print_sides") or payload.get("sides") or "SIMPLEX").upper()
    machines = list(
        Machine.objects.filter(shop=shop, is_active=True)
        .filter(Q(min_gsm__isnull=True) | Q(min_gsm__lte=paper.gsm))
        .filter(Q(max_gsm__isnull=True) | Q(max_gsm__gte=paper.gsm))
        .order_by("id")
    )
    fitting = [machine for machine in machines if _machine_fits(machine, paper)]
    rated = [
        machine for machine in fitting
        if PrintingRate.resolve(machine, paper.sheet_size, color_mode, sides, paper=paper)[1] is not None
    ]
    return (rated or fitting or machines or [None])[0]


def _find_finishing(shop: Shop, key: str) -> FinishingRate | None:
    if _normalized_key(key) == "cutting":
        lookup_key = "cutting"
    else:
        lookup_key = normalize_finishing_slug(key)
    key = _normalized_key(lookup_key)
    if not key:
        return None
    if key != "cutting":
        return resolve_finishing_rate_for_slug(shop, lookup_key)
    rows = FinishingRate.objects.filter(shop=shop, is_active=True).order_by("id")
    for row in rows:
        candidates = {_normalized_key(row.slug), _normalized_key(row.name)}
        if key in candidates or any(candidate.startswith(key) or key in candidate for candidate in candidates):
            return row
    return None


def _finishing_selections(shop: Shop, payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    selections = []
    missing = []
    explicit_keys = set(_explicit_finishing_requirements(payload))
    for key in _required_finishing_keys(payload):
        rule = _find_finishing(shop, key)
        if rule is None:
            if key == "cutting" and key not in explicit_keys:
                # Cutting is an imposition concern for sheet-fed products: the
                # finished pieces are cut out of the imposed parent sheet. A shop
                # that handles trimming in-house must never be excluded from
                # pricing because it has no catalogued cutting finishing rate.
                continue
            if not finishing_is_offered_anywhere(key):
                # Nobody on the platform configures this finishing, so it is a
                # preference rather than a capability gate. Excluding every shop
                # here is what produced "finish your spec" on a complete spec.
                continue
            missing.extend(["finishing", key])
            continue
        selections.append({"rule": rule, "selected_side": "both"})
    return selections, sorted(set(missing), key=missing.index)


def _location_summary(shop: Shop) -> str:
    parts = [
        _normal(getattr(shop, "service_area", "")),
        _normal(getattr(shop, "city", "")),
    ]
    return ", ".join(part for part in parts if part)


def _diagnostic_row(*, shop: Shop, payload: dict[str, Any], missing: list[str], available: list[str] | None = None, reason: str = "") -> dict[str, Any]:
    missing = sorted(set(missing), key=missing.index)
    shop_contact, shop_contact_label = _shop_contact(shop)
    shop_name = _option_shop_name(shop)
    return {
        "shop_id": shop.id,
        "name": shop_name,
        "shop_name": shop_name,
        "shop_display_name": shop_name,
        "shop_slug": shop.slug or "",
        "shop_contact": shop_contact,
        "shop_contact_label": shop_contact_label,
        "shop_location": _location_summary(shop),
        "shop_location_area": getattr(shop, "service_area", "") or getattr(shop, "city", ""),
        "location_summary": _location_summary(shop),
        "location_area": getattr(shop, "service_area", "") or getattr(shop, "city", ""),
        "can_produce": False,
        "production_cost": None,
        "printer_quoted_price": None,
        "printer_quoted_price_per_piece": None,
        "currency": getattr(shop, "currency", "KES") or "KES",
        "price_available": False,
        "price_status": "missing_pricing" if "pricing" in missing else "insufficient_data",
        "pricing_source": "insufficient_data",
        "missing_requirements": missing,
        "missing_spec_warnings": missing,
        "available_reasons": available or [],
        "capability_notes": available or [],
        "estimated_turnaround": getattr(shop, "turnaround_statement", "") or None,
        "turnaround_hours": None,
        "turnaround_days": None,
        "turnaround_label": getattr(shop, "turnaround_statement", "") or "",
        "match_type": "diagnostic",
        "match_score": 0,
        "score": 0,
        "is_recommended": False,
        "recommendation_rank": None,
        "recommendation_label": "",
        "explanation": reason or "Shop setup is missing required pricing data.",
        "reason": reason or "Shop setup is missing required pricing data.",
        "product_type": _normal(payload.get("product_type")),
        "preview_snapshot": None,
        "selection": None,
    }


def _priced_row(*, shop: Shop, payload: dict[str, Any], paper: Paper, machine: Machine, preview: dict[str, Any], rank: int | None = None) -> dict[str, Any]:
    totals = _as_dict(preview.get("totals"))
    subtotal = _money(totals.get("subtotal") or totals.get("grand_total"))
    breakdown = _as_dict(preview.get("breakdown"))
    imposition = _as_dict(breakdown.get("imposition"))
    score = float(_decimal(subtotal, Decimal("0"))) if subtotal else 0.0
    shop_contact, shop_contact_label = _shop_contact(shop)
    selection = {
        "paper_id": paper.id,
        "paper_label": _as_dict(breakdown.get("paper")).get("label") or f"{paper.sheet_size} {paper.gsm}gsm",
        "machine_id": machine.id,
        "machine_name": machine.name,
        "sheet_size": paper.sheet_size,
        "good_sheets": imposition.get("good_sheets") or imposition.get("parent_sheets_required"),
    }
    quantity = _int(payload.get("quantity"))
    printer_quoted_price_per_piece = None
    if subtotal and quantity:
        printer_quoted_price_per_piece = _money(Decimal(str(subtotal)) / Decimal(quantity))
    shop_name = _option_shop_name(shop)
    cost_lines = line_items_from_preview(preview)
    return {
        "shop_id": shop.id,
        "name": shop_name,
        "shop_name": shop_name,
        "shop_display_name": shop_name,
        "shop_slug": shop.slug or "",
        "shop_contact": shop_contact,
        "shop_contact_label": shop_contact_label,
        "shop_location": _location_summary(shop),
        "shop_location_area": getattr(shop, "service_area", "") or getattr(shop, "city", ""),
        "location_summary": _location_summary(shop),
        "location_area": getattr(shop, "service_area", "") or getattr(shop, "city", ""),
        "can_produce": True,
        # Law 7.10a: `production_cost` / `printer_quoted_price` are the shop's
        # own rate-card price for the spec -- what the printer charges -- before
        # any Printy printer-side fee and before any manager markup. It is NOT
        # the printer payout and must never be relabelled as one.
        "production_cost": subtotal,
        "printer_quoted_price": subtotal,
        "printer_quoted_price_per_piece": printer_quoted_price_per_piece,
        "currency": preview.get("currency") or getattr(shop, "currency", "KES") or "KES",
        "price_available": bool(subtotal),
        "price_status": "priced",
        "pricing_source": "canonical_rate",
        "missing_requirements": [],
        "missing_spec_warnings": [],
        "available_reasons": ["Pricing path available through canonical shop paper, machine, and printing rate."],
        "capability_notes": ["Pricing path available through canonical shop paper, machine, and printing rate."],
        "estimated_turnaround": getattr(shop, "turnaround_statement", "") or None,
        "turnaround_hours": None,
        "turnaround_days": None,
        "turnaround_label": getattr(shop, "turnaround_statement", "") or "",
        "match_type": "canonical_rate",
        "match_score": score,
        "score": score,
        "is_recommended": rank == 1,
        "recommendation_rank": rank,
        "recommendation_label": "Recommended" if rank == 1 else "",
        "explanation": "Lowest production cost among currently priced eligible shops." if rank == 1 else "Eligible production shop with canonical pricing.",
        "reason": "Eligible production shop with canonical pricing.",
        "product_type": _normal(payload.get("product_type")),
        "preview_snapshot": preview,
        # The canonical sheet projection of this engine result: the imposed
        # outline, cols x rows grid, sheet margins, sheet counts and spoilage
        # the manager renders directly below the pricing results (law 7.4a item
        # 4). Built by the ONE production-preview extractor (law 1.1), never
        # re-derived in the UI.
        "production_preview": production_preview_from_engine_payload(preview, payload.get("product_type")),
        "production_breakdown": production_breakdown_from_preview(preview),
        # Law 7.4a: itemized cost lines from the one engine's cost components
        # (sheets, printing, lamination/cutting/finishing). Manager-only.
        "cost_lines": cost_lines,
        "selection": selection,
    }


def _match_shop(shop: Shop, payload: dict[str, Any]) -> dict[str, Any]:
    available = []
    papers = _candidate_papers(shop, payload)
    if not papers:
        return _diagnostic_row(
            shop=shop,
            payload=payload,
            missing=["paper"],
            reason="No active paper is priced on this shop's rate card, so it cannot produce a number for the job.",
        )
    paper = papers[0]
    available.append(f"Matched paper {paper.sheet_size} {paper.gsm}gsm.")

    machine = _resolve_machine(shop, paper, payload)
    if machine is None:
        return _diagnostic_row(shop=shop, payload=payload, missing=["machine"], available=available, reason="No active machine can handle the selected paper.")
    available.append(f"Matched machine {machine.name}.")

    finishing_selections, missing_finishings = _finishing_selections(shop, payload)
    if missing_finishings:
        return _diagnostic_row(shop=shop, payload=payload, missing=missing_finishings, available=available, reason="Required finishing is not configured for this shop.")

    width, height = _parse_finished_size(payload)
    if width is None or height is None:
        return _diagnostic_row(
            shop=shop,
            payload=payload,
            missing=["size"],
            available=available,
            reason="Size missing. Add the finished width and height.",
        )
    result = calculate_sheet_pricing(
        shop=shop,
        product=None,
        quantity=int(payload.get("quantity") or 0),
        paper=paper,
        machine=machine,
        color_mode=_normal(payload.get("color_mode") or payload.get("colour_mode") or "COLOR").upper(),
        sides=_normal(payload.get("print_sides") or payload.get("sides") or "SIMPLEX").upper(),
        finishing_selections=finishing_selections,
        width_mm=width,
        height_mm=height,
    )
    preview = result.to_dict()
    if not result.can_calculate:
        if result.copies_per_sheet <= 0:
            missing = ["size"]
            reason = "This finished size does not fit a standard sheet. Check the size."
        else:
            missing = ["pricing"]
            reason = (
                "Add your price for printing on a standard sheet "
                "(320 x 450 mm) to price this job."
            )
        return _diagnostic_row(
            shop=shop,
            payload=payload,
            missing=missing,
            available=available,
            reason=reason,
        )
    row = _priced_row(shop=shop, payload=payload, paper=paper, machine=machine, preview=preview)
    row["available_reasons"] = available + row["available_reasons"]
    row["capability_notes"] = row["available_reasons"]
    return row


def _pricing_snapshot(rows: list[dict[str, Any]], *, currency: str) -> dict[str, Any]:
    selected_shops = []
    for row in rows:
        if not row.get("price_available"):
            continue
        selected_shops.append(
            {
                "id": row["shop_id"],
                "slug": row.get("shop_slug") or "",
                "shop_id": row["shop_id"],
                "name": row.get("name") or row.get("shop_name") or row.get("shop_display_name"),
                "shop_name": row.get("shop_name") or row.get("name") or row.get("shop_display_name"),
                "shop_display_name": row.get("shop_display_name") or row.get("shop_name") or row.get("name"),
                "can_produce": row.get("can_produce"),
                "price_available": row.get("price_available"),
                "price_status": row.get("price_status"),
                "production_cost": row.get("production_cost"),
                "preview": row.get("preview_snapshot"),
                "cost_lines": row.get("cost_lines"),
                "selection": row.get("selection"),
            }
        )
    return {
        "currency": currency,
        "selected_shops": selected_shops,
        "pricing_source": "manager_production_matching",
    }


def build_partner_production_matches(payload):
    payload = _imply_paper_defaults(_as_dict(payload))
    product_type = _normal(payload.get("product_type"))
    missing_fields = _global_missing_fields(payload)
    if missing_fields:
        return {
            "product_type": product_type,
            "summary": "Complete required specs before production shops can be priced.",
            "missing_fields": missing_fields,
            "results": [],
            "matched_count": 0,
            "results_count": 0,
            "pricing_snapshot": {"currency": "KES", "selected_shops": [], "pricing_source": "insufficient_data"},
            "spec_snapshot": payload,
            "visibility": {
                "audience": "manager",
                "exposes_shop_identity": True,
                "exposes_internal_economics": True,
                "status": "missing_specs",
            },
        }

    if _normalized_key(product_type) not in SHEET_PRODUCT_TYPES:
        return {
            "product_type": product_type,
            "summary": "Production matching currently supports sheet-fed flat products only.",
            "missing_fields": ["product_type"],
            "results": [],
            "matched_count": 0,
            "results_count": 0,
            "pricing_snapshot": {"currency": "KES", "selected_shops": [], "pricing_source": "unsupported_product"},
            "spec_snapshot": payload,
            "visibility": {
                "audience": "manager",
                "exposes_shop_identity": True,
                "exposes_internal_economics": True,
                "status": "unsupported_product",
            },
        }

    rows = [_match_shop(shop, payload) for shop in _shop_queryset(payload)]
    priced_rows = sorted(
        [row for row in rows if row.get("price_available")],
        key=lambda row: _decimal(row.get("production_cost")),
    )
    diagnostic_rows = [row for row in rows if not row.get("price_available")]
    ranked_rows = []
    for index, row in enumerate(priced_rows, start=1):
        row["recommendation_rank"] = index
        row["is_recommended"] = index == 1
        row["recommendation_label"] = "Recommended" if index == 1 else ""
        ranked_rows.append(row)
    ranked_rows.extend(diagnostic_rows)
    currency = (ranked_rows[0].get("currency") if ranked_rows else "KES") or "KES"
    summary = (
        f"{len(priced_rows)} production shop option(s) can price this request."
        if priced_rows
        else "No production shop can price this request yet."
    )
    return {
        "product_type": product_type,
        "summary": summary,
        "missing_fields": [],
        "results": ranked_rows,
        "matched_count": len(priced_rows),
        "results_count": len(ranked_rows),
        "pricing_snapshot": _pricing_snapshot(ranked_rows, currency=currency),
        "spec_snapshot": payload,
        "visibility": {
            "audience": "manager",
            "exposes_shop_identity": True,
            "exposes_internal_economics": True,
            "status": "matched" if priced_rows else "diagnostic_only",
        },
    }


def price_single_shop_for_submission(*, shop: Shop, payload: dict[str, Any]) -> dict[str, Any]:
    return _price_single_shop_row(shop=shop, payload=payload)


def _normalized_single_shop_payload(payload: dict[str, Any]) -> dict[str, Any]:
    payload = _imply_paper_defaults(_as_dict(payload))
    paper_category = _requested_paper_category(payload)
    paper_gsm = _requested_gsm(payload)
    normalized_payload = {
        **payload,
        "product_type": _normal(payload.get("product_type") or payload.get("job_type")),
        "paper_stock": payload.get("paper_stock")
        or " ".join(
            str(part)
            for part in (paper_gsm, paper_category)
            if part not in (None, "")
        ),
        "requested_paper_category": paper_category,
        "requested_gsm": paper_gsm,
        "color_mode": payload.get("color_mode") or payload.get("colour_mode") or "COLOR",
        "print_sides": payload.get("print_sides") or payload.get("sides") or "SIMPLEX",
    }
    if not normalized_payload.get("finished_size") and normalized_payload.get("width_mm") and normalized_payload.get("height_mm"):
        normalized_payload["finished_size"] = f"{normalized_payload['width_mm']}x{normalized_payload['height_mm']}mm"
    return normalized_payload


def _price_single_shop_row(*, shop: Shop, payload: dict[str, Any]) -> dict[str, Any]:
    return _match_shop(shop, _normalized_single_shop_payload(payload))


def get_direct_shop_standard_markup_rate() -> Decimal:
    return Decimal(str(getattr(settings, "DIRECT_SHOP_STANDARD_MARKUP_RATE", Decimal("0.20")))).quantize(Decimal("0.0001"))


def build_direct_shop_pricing(*, shop: Shop, payload: dict[str, Any]) -> dict[str, Any]:
    row = _price_single_shop_row(shop=shop, payload=payload)
    if not row.get("price_available"):
        return {"row": row, "split": None}

    production_cost = _quantize_money(Decimal(str(row["production_cost"])))
    markup_rate = get_direct_shop_standard_markup_rate()
    broker_client_price = _quantize_money(production_cost * (Decimal("1.00") + markup_rate))
    split = calculate_financial_split(
        production_cost=production_cost,
        broker_client_price=broker_client_price,
    )
    row = {
        **row,
        "production_cost": str(split["production_cost"]),
        "estimated_production_cost": str(split["production_cost"]),
        "estimated_shop_payout": str(split["shop_payout"]),
        "direct_shop_markup_rate": str(markup_rate),
        "direct_shop_broker_client_price": str(split["broker_client_price"]),
        "direct_shop_client_total": str(split["client_total"]),
        "direct_shop_printy_fee": str(split["printy_fee"]),
        "direct_shop_broker_payout": str(split["broker_payout"]),
    }
    return {"row": row, "split": split}


def build_public_single_shop_quote_preview(*, shop: Shop, payload: dict[str, Any]) -> dict[str, Any]:
    normalized_payload = _normalized_single_shop_payload(payload)
    product_type = normalized_payload.get("product_type")

    missing_fields = _global_missing_fields(normalized_payload)
    if missing_fields:
        return {
            "status": "missing_specs",
            "can_price": False,
            "missing_fields": missing_fields,
            "product_type": product_type,
            "shop": {
                "name": shop.name,
                "slug": shop.slug or "",
            },
        }

    if _normalized_key(product_type) not in SHEET_PRODUCT_TYPES:
        return {
            "status": "unsupported_product",
            "can_price": False,
            "missing_fields": ["product_type"],
            "product_type": product_type,
            "shop": {
                "name": shop.name,
                "slug": shop.slug or "",
            },
        }

    pricing = build_direct_shop_pricing(shop=shop, payload=normalized_payload)
    row = pricing["row"]
    split = pricing["split"]
    price = split["client_total"] if split else None
    return {
        "status": "priced" if price else row.get("price_status") or "unpriced",
        "can_price": bool(price),
        "missing_fields": row.get("missing_requirements") or [],
        "product_type": product_type,
        "shop": {
            "name": shop.name,
            "slug": shop.slug or "",
        },
        "price": {
            "currency": row.get("currency") or getattr(shop, "currency", "KES") or "KES",
            "total": str(price),
        } if price else None,
        "turnaround": {
            "label": row.get("turnaround_label") or row.get("estimated_turnaround") or "",
            "hours": row.get("turnaround_hours"),
            "days": row.get("turnaround_days"),
        },
        "summary": "Shop rate-card price is available." if price else row.get("reason") or "This shop cannot price the request yet.",
    }
