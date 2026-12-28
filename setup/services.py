"""Backend truth for shop setup and rate-card readiness."""

from django.db import OperationalError, ProgrammingError

from catalog.models import Product
from inventory.models import Machine, Paper
from pricing.models import FinishingRate, PrintingRate, ShopRateCardSetup
from shops.models import Shop

PROFILE_PLACEHOLDERS = {
    "description": "Business description for the shop.",
    "business_email": "shop@printy.ke",
    "phone_number": "+254 700 000 000",
    "address_line": "Street address",
}

READINESS_STEPS = [
    ("profile", "Public shop details", "Open profile"),
    ("materials", "Papers and materials", "Add papers"),
    ("pricing", "Print pricing rules", "Add pricing"),
    ("finishing", "Finishing rates", "Add finishing"),
    ("turnaround", "Turnaround guidance", "Add turnaround"),
    ("publish", "Publish your shop", "Review visibility"),
]

SHOP_STATUS_ONLY_FIELDS = [
    "id",
    "owner_id",
    "name",
    "description",
    "business_email",
    "phone_number",
    "address_line",
    "city",
    "state",
    "country",
    "service_area",
    "turnaround_statement",
    "public_whatsapp_number",
    "is_active",
    "is_public",
    "supports_custom_requests",
    "supports_catalog_requests",
]


# Row 9: one three-stage printer onboarding. Every route is a real frontend
# page (/printer/shop) with the stage anchor so legacy /app/printer/* links
# and the owner guidance all land on the same screen.
ONBOARDING_STAGES = [
    {
        "key": "shop_details",
        "index": 1,
        "label": "Shop details",
        "summary": "Name, WhatsApp number and location so clients can reach you.",
    },
    {
        "key": "pricing_speed",
        "index": 2,
        "label": "Prices & speeds",
        "summary": "Paper prices, printing rates and the standard turnaround you can meet.",
    },
    {
        "key": "review_go_live",
        "index": 3,
        "label": "Review & go live",
        "summary": "Check what buyers will see, then publish your shop.",
    },
]

# code, label, field, stage, route, hint, weight
ONBOARDING_ITEM_DEFINITIONS = [
    ("shop_name", "Shop name", "shop_name", "shop_details", "/printer/shop#shop-details", "Enter the name clients will see.", 10),
    ("whatsapp_number", "WhatsApp number", "whatsapp_number", "shop_details", "/printer/shop#shop-details", "Add the WhatsApp or phone number clients can reach you on.", 10),
    ("location_area", "Location", "location_area", "shop_details", "/printer/shop#shop-details", "Add the town or area your shop serves.", 10),
    ("machine", "Printing machine", "machines", "pricing_speed", "/printer/shop#prices-speeds", "Keep at least one active printing machine.", 10),
    ("paper", "Priced paper stock", "paper_rows", "pricing_speed", "/printer/shop#prices-speeds", "Add at least one active paper with a selling price so we can quote jobs.", 15),
    ("printing_rate", "Printing rate", "printing_rates", "pricing_speed", "/printer/shop#prices-speeds", "Add your per-sheet printing price.", 15),
    ("standard_turnaround", "Standard turnaround", "standard_turnaround_hours", "pricing_speed", "/printer/shop#prices-speeds", "Set how many working hours a standard job takes.", 10),
]

GO_LIVE_WEIGHT = 20
REVIEW_ETA_HOURS = 24
REVIEW_ETA_LABEL = "Within 24 hours"
REVIEW_ETA_NOTE = (
    "Your shop goes live as soon as every item is complete. "
    "The Printy team reviews new shops within 24 hours."
)


def _dashboard_url(shop: Shop | None, step: str) -> str:
    if not shop:
        return "/printer/shop"
    mapping = {
        "profile": "/printer/shop#shop-details",
        "materials": "/printer/shop#prices-speeds",
        "pricing": "/printer/shop#prices-speeds",
        "finishing": "/printer/shop#prices-speeds",
        "turnaround": "/printer/shop#prices-speeds",
        "publish": "/printer/shop#review-go-live",
        "complete": "/printer/shop",
        "shop": "/printer/shop",
        "machines": "/printer/shop#prices-speeds",
        "papers": "/printer/shop#prices-speeds",
        "products": "/printer/shop#prices-speeds",
    }
    return mapping.get(step, "/printer/shop")


def _has_real_text(value: str | None, placeholder: str | None = None) -> bool:
    normalized = (value or "").strip()
    if not normalized:
        return False
    if placeholder and normalized == placeholder:
        return False
    return True

def _shop_profile_complete(shop: Shop) -> bool:
    return all(
        [
            _has_real_text(shop.name),
            _has_real_text(shop.description, PROFILE_PLACEHOLDERS["description"]),
            (
                _has_real_text(shop.business_email, PROFILE_PLACEHOLDERS["business_email"])
                or _has_real_text(shop.phone_number, PROFILE_PLACEHOLDERS["phone_number"])
            ),
            _has_real_text(shop.address_line, PROFILE_PLACEHOLDERS["address_line"]),
            _has_real_text(shop.city),
            _has_real_text(shop.country),
        ]
    )


def _product_turnaround_configured(shop: Shop) -> bool | None:
    """NOT DERIVABLE without a model change (Phase 3A.1 Task 2, step 2c).

    `catalog.models.Product` is a global catalog model: it has no `shop`
    foreign key and no per-shop turnaround row exists anywhere (the only
    shop-scoped turnaround data is `Shop.turnaround_statement`). So there is
    nothing to read.

    Returns None ("unknown / not applicable") instead of the silent constant
    False, so no caller can ever turn this into a false "not configured".
    """
    return None


def _turnaround_configured(shop: Shop) -> bool:
    # `Shop.turnaround_statement` is the ONLY per-shop turnaround signal that
    # exists, so it alone decides. `_product_turnaround_configured()` is None
    # by design and must never be able to flip a configured turnaround to
    # "not configured".
    return _has_real_text(getattr(shop, "turnaround_statement", ""))


def _build_steps_payload(*, shop: Shop | None, state: dict, next_step: str) -> list[dict]:
    if not shop:
        return [
            {
                "key": "shop",
                "label": "Shop",
                "done": False,
                "accessible": True,
                "cta_label": "Create shop",
                "cta_url": "/printer/shop",
                "blocking_reason": "Create your shop first so Printy can track pricing readiness.",
            },
        ]

    step_done = {
        "profile": state["shop_profile_complete"],
        "materials": state["has_materials"],
        "pricing": state["has_pricing_rules"],
        "finishing": state["has_finishing_rates"],
        "turnaround": state["turnaround_configured"],
        "publish": state["shop_published"],
        "papers": state["has_materials"],
        "products": state["turnaround_configured"],
        "machines": state["has_pricing_rules"],
    }
    helpers = {
        "profile": "Complete your profile so buyers trust your shop.",
        "materials": "Add papers so Printy can match your shop to real jobs.",
        "pricing": "Add pricing rules so buyers can see accurate estimates.",
        "finishing": "Add finishing rates to reduce manual confirmation.",
        "turnaround": "Add a turnaround statement so buyers know how fast you usually respond.",
        "publish": "Publish your shop when you are ready for buyer traffic.",
    }

    steps = []
    for key, label, cta_label in READINESS_STEPS:
        done = step_done[key]
        is_current = key == next_step
        steps.append(
            {
                "key": key,
                "label": label,
                "done": done,
                "accessible": True,
                "cta_label": "Review" if done else ("Complete now" if is_current else cta_label),
                "cta_url": _dashboard_url(shop, key),
                "blocking_reason": "" if done else helpers[key],
            }
        )
    return steps


def _onboarding_item_done(shop: Shop | None, code: str) -> bool:
    if shop is None:
        return False
    if code == "shop_name":
        return _has_real_text(shop.name)
    if code == "whatsapp_number":
        return _has_real_text(shop.public_whatsapp_number) or _has_real_text(
            shop.phone_number, PROFILE_PLACEHOLDERS["phone_number"]
        )
    if code == "location_area":
        return _has_real_text(shop.service_area) or _has_real_text(shop.city)
    if code == "machine":
        return Machine.objects.filter(shop=shop, is_active=True).exists()
    if code == "paper":
        return Paper.objects.filter(
            shop=shop, is_active=True, selling_price__gt=0
        ).exists()
    if code == "printing_rate":
        return PrintingRate.objects.filter(
            machine__shop=shop, machine__is_active=True, is_active=True
        ).exists()
    if code == "standard_turnaround":
        return bool(getattr(shop, "standard_turnaround_hours", None))
    return False


def onboarding_readiness_for_shop(shop: Shop | None) -> dict:
    """Computed three-stage onboarding readiness for one shop (row 9).

    Shape (documented in docs/handover-2026-12-28.md):
      score                0-100, weighted over the required items + go-live
      current_stage        shop_details | pricing_speed | review_go_live | live
      stages[]             the three stages with done flags
      can_submit_for_review  True when every required item is done and the
                           shop has not been confirmed yet
      missing_items[]      code, label, field, owner="printer", stage, route, hint
      review_status        draft | ready_to_submit | live | live_needs_attention
      review_eta           {hours, label, note}

    Read-only: derived from the live canonical rows on every call, so a
    checklist item can never stay ticked after its data is removed.
    """
    is_confirmed = False
    if shop is not None:
        setup = ShopRateCardSetup.objects.filter(shop=shop).only("is_confirmed").first()
        is_confirmed = bool(setup.is_confirmed) if setup else False

    missing_items: list[dict] = []
    done_codes: set[str] = set()
    earned = 0
    for code, label, field, stage, route, hint, weight in ONBOARDING_ITEM_DEFINITIONS:
        if _onboarding_item_done(shop, code):
            done_codes.add(code)
            earned += weight
        else:
            missing_items.append(
                {
                    "code": code,
                    "label": label,
                    "field": field,
                    "owner": "printer",
                    "stage": stage,
                    "route": route,
                    "hint": hint,
                }
            )

    if is_confirmed:
        earned += GO_LIVE_WEIGHT
    score = max(0, min(100, earned))

    missing_stages = {item["stage"] for item in missing_items}
    can_submit_for_review = bool(not is_confirmed and not missing_items)

    if is_confirmed and not missing_items:
        review_status, review_status_label, current_stage = "live", "Live", "live"
    elif is_confirmed:
        review_status, review_status_label = (
            "live_needs_attention",
            "Live — missing details",
        )
        current_stage = next(
            (stage["key"] for stage in ONBOARDING_STAGES if stage["key"] in missing_stages),
            "shop_details",
        )
    elif not missing_items:
        review_status, review_status_label, current_stage = (
            "ready_to_submit",
            "Ready to submit",
            "review_go_live",
        )
    else:
        review_status, review_status_label = "draft", "In progress"
        current_stage = next(
            (stage["key"] for stage in ONBOARDING_STAGES if stage["key"] in missing_stages),
            "shop_details",
        )

    stages = []
    for stage in ONBOARDING_STAGES:
        key = stage["key"]
        if key == "review_go_live":
            stage_done = bool(is_confirmed and not missing_items)
        else:
            stage_done = shop is not None and key not in missing_stages
        stages.append(
            {
                "key": key,
                "index": stage["index"],
                "label": stage["label"],
                "summary": stage["summary"],
                "done": stage_done,
                "missing_count": sum(1 for item in missing_items if item["stage"] == key),
            }
        )

    return {
        "score": score,
        "current_stage": current_stage,
        "stages": stages,
        "can_submit_for_review": can_submit_for_review,
        "missing_items": missing_items,
        "review_status": review_status,
        "review_status_label": review_status_label,
        "review_eta": {
            "hours": REVIEW_ETA_HOURS,
            "label": REVIEW_ETA_LABEL,
            "note": REVIEW_ETA_NOTE,
        },
    }


def onboarding_shop_detail_missing_steps(shop: Shop) -> list[dict]:
    """Shop-detail missing items in the legacy missing_steps shape.

    Used by the go-live gate so the confirm action and the readiness checklist
    agree on what is still missing.
    """
    readiness = onboarding_readiness_for_shop(shop)
    return [
        {
            "code": item["code"],
            "title": item["label"],
            "hint": item["hint"],
            "field": item["field"],
            "owner": item["owner"],
            "stage": item["stage"],
            "route": item["route"],
        }
        for item in readiness["missing_items"]
        if item["stage"] == "shop_details"
    ]


def _build_status_for_shop(shop: Shop | None) -> dict:
    if not shop:
        recommendations = [
            "Create a shop first so you can start building a rate card.",
        ]
        return {
            "has_shop": False,
            "has_machines": False,
            "has_papers": False,
            "has_materials": False,
            "materials_count": 0,
            "has_pricing": False,
            "has_pricing_rules": False,
            "pricing_rules_count": 0,
            "has_finishing": False,
            "has_finishing_rates": False,
            "finishing_rates_count": 0,
            "has_products": False,
            "shop_profile_complete": False,
            "turnaround_configured": False,
            "shop_published": False,
            "can_receive_requests": False,
            "can_price_requests": False,
            "rate_card_completeness": 0,
            "setup_percent": 0,
            "next_step": "shop",
            "next_url": "/printer/shop",
            "warnings": [],
            "recommendations": recommendations,
            "blocking_reason": recommendations[0],
            "completed_steps": [],
            "pending_steps": ["shop"],
            "steps": _build_steps_payload(shop=None, state={}, next_step="shop"),
            "missing_steps": [],
            "setup_status": build_rate_card_setup_status(None),
            "onboarding_readiness": onboarding_readiness_for_shop(None),
        }

    machine_count = Machine.objects.filter(shop=shop, is_active=True).count()
    paper_count = Paper.objects.filter(shop=shop, is_active=True).count()
    material_count = 0
    pricing_rules_count = PrintingRate.objects.filter(machine__shop=shop, is_active=True).count()
    finishing_rates_count = FinishingRate.objects.filter(shop=shop, is_active=True).count()
    # Product is a global catalog with no per-shop relation (see
    # _product_turnaround_configured), so a per-shop product count cannot be
    # derived without a model change. Task 2c: report None (unknown) rather
    # than a hard-coded 0, which every consumer would read as "no products".
    products_count: int | None = None

    has_machines = machine_count > 0
    has_papers = paper_count > 0
    has_materials = (paper_count + material_count) > 0
    has_pricing_rules = pricing_rules_count > 0 and paper_count > 0
    has_finishing_rates = finishing_rates_count > 0
    has_products: bool | None = products_count
    shop_profile_complete = _shop_profile_complete(shop)
    turnaround_configured = _turnaround_configured(shop)
    shop_published = bool(shop.is_active and shop.is_public)
    can_receive_requests = bool(shop_published and (shop.supports_custom_requests or shop.supports_catalog_requests))
    can_price_requests = bool(can_receive_requests and has_materials and has_pricing_rules)

    rate_card_completeness = (
        (35 if has_materials else 0)
        + (35 if has_pricing_rules else 0)
        + (20 if has_finishing_rates else 0)
        + (10 if turnaround_configured else 0)
    )
    setup_percent = (
        (25 if shop_profile_complete else 0)
        + (25 if has_materials else 0)
        + (20 if has_pricing_rules else 0)
        + (10 if has_finishing_rates else 0)
        + (10 if turnaround_configured else 0)
        + (10 if shop_published else 0)
    )

    warnings: list[str] = []
    recommendations: list[str] = []

    if not shop_profile_complete:
        recommendations.append("Complete your profile so buyers trust your shop.")
    if not has_materials:
        recommendations.append("Add papers so Printy can match your shop to real jobs.")
    if not has_pricing_rules:
        recommendations.append("Add pricing rules so buyers can see accurate estimates.")
    if can_receive_requests and not has_finishing_rates:
        warnings.append("Your shop can receive requests, but some add-ons still need manual confirmation until finishing rates are added.")
    elif not has_finishing_rates:
        recommendations.append("Add finishing rates to reduce manual confirmation.")
    if not turnaround_configured:
        recommendations.append("Add a turnaround statement so buyers know how fast you usually respond.")
    if not shop_published:
        recommendations.append("Publish your shop when you are ready for marketplace visibility.")

    if not shop_profile_complete:
        next_step = "profile"
    elif not has_materials:
        next_step = "materials"
    elif not has_pricing_rules:
        next_step = "pricing"
    elif not has_finishing_rates:
        next_step = "finishing"
    elif not turnaround_configured:
        next_step = "turnaround"
    elif not shop_published:
        next_step = "publish"
    else:
        next_step = "complete"

    completed_steps = [
        key for key, done in [
            ("profile", shop_profile_complete),
            ("materials", has_materials),
            ("pricing", has_pricing_rules),
            ("finishing", has_finishing_rates),
            ("turnaround", turnaround_configured),
            ("publish", shop_published),
        ] if done
    ]

    pending_steps = [
        key for key, _label, _cta in READINESS_STEPS if key not in completed_steps
    ]

    state = {
        "shop_profile_complete": shop_profile_complete,
        "has_materials": has_materials,
        "has_pricing_rules": has_pricing_rules,
        "has_finishing_rates": has_finishing_rates,
        "turnaround_configured": turnaround_configured,
        "shop_published": shop_published,
    }
    steps = _build_steps_payload(shop=shop, state=state, next_step=next_step)
    rate_card_status = build_rate_card_setup_status(shop)

    return {
        "has_shop": True,
        "has_machines": has_machines,
        "has_papers": has_papers,
        "has_materials": has_materials,
        "materials_count": paper_count + material_count,
        "has_pricing": has_pricing_rules,
        "has_pricing_rules": has_pricing_rules,
        "pricing_rules_count": pricing_rules_count,
        "has_finishing": has_finishing_rates,
        "has_finishing_rates": has_finishing_rates,
        "finishing_rates_count": finishing_rates_count,
        "has_rate_card": bool(has_materials and has_pricing_rules),
        "has_products": has_products,
        "shop_profile_complete": shop_profile_complete,
        "turnaround_configured": turnaround_configured,
        "shop_published": shop_published,
        "can_receive_requests": can_receive_requests,
        "can_price_requests": can_price_requests,
        "rate_card_completeness": rate_card_completeness,
        "setup_percent": setup_percent,
        "next_step": next_step,
        "next_url": _dashboard_url(shop, next_step),
        "warnings": warnings,
        "recommendations": recommendations,
        "blocking_reason": recommendations[0] if recommendations else (warnings[0] if warnings else ""),
        "completed_steps": completed_steps,
        "pending_steps": pending_steps,
        "steps": steps,
        "missing_steps": rate_card_status["missing_steps"],
        "setup_status": rate_card_status,
        "onboarding_readiness": onboarding_readiness_for_shop(shop),
    }


# Phase 3A Task B: additive owner-guidance block. Codes are stable; titles
# and hints are short plain English. Routes point at the real frontend pages
# that already exist (printer shop setup + printer rate card).
RATE_CARD_STEP_DEFINITIONS = [
    ("machine", "Add your first machine", "Tell us which press you print on so we can price jobs.", "/printer/shop#prices-speeds"),
    ("paper", "Add priced paper stock", "Add at least one paper with a selling price so we can quote jobs.", "/printer/shop#prices-speeds"),
    ("printing_rate", "Set a printing rate", "Set your per-sheet price so jobs can be matched to you.", "/printer/shop#prices-speeds"),
    (
        "standard_turnaround",
        "Set your standard turnaround",
        "Set how many business hours a standard job takes; Faster and Fastest are calculated from it.",
        "/printer/shop#prices-speeds",
    ),
    ("confirm", "Confirm and go live", "Confirm your rate card so managers can find and pick your shop.", "/printer/shop#review-go-live"),
]


def build_rate_card_setup_status(shop: Shop | None) -> dict:
    """Derive owner guidance from REAL readiness data (Phase 3A Task B, D2).

    Additive only: this never removes or renames existing setup-status fields.
    """
    if not shop:
        return {
            "is_confirmed": False,
            "is_ready_to_confirm": False,
            "completed_steps": 0,
            "total_steps": len(RATE_CARD_STEP_DEFINITIONS),
            "next_step": None,
            "steps": [],
            "missing_steps": [],
        }

    has_machine = Machine.objects.filter(shop=shop, is_active=True).exists()
    has_priced_paper = Paper.objects.filter(
        shop=shop, is_active=True, selling_price__gt=0
    ).exists()
    has_printing_rate = PrintingRate.objects.filter(
        machine__shop=shop, machine__is_active=True, is_active=True
    ).exists()
    # LAW 17: a standard turnaround is part of a complete, usable rate card.
    has_standard_turnaround = bool(getattr(shop, "standard_turnaround_hours", None))
    setup = ShopRateCardSetup.objects.filter(shop=shop).only("is_confirmed").first()
    is_confirmed = bool(setup.is_confirmed) if setup else False

    done_by_code = {
        "machine": has_machine,
        "paper": has_priced_paper,
        "printing_rate": has_printing_rate,
        "standard_turnaround": has_standard_turnaround,
        "confirm": is_confirmed,
    }
    is_ready_to_confirm = bool(
        has_machine and has_priced_paper and has_printing_rate and has_standard_turnaround
    ) and not is_confirmed

    steps = []
    next_step = None
    for code, title, hint, route in RATE_CARD_STEP_DEFINITIONS:
        done = done_by_code[code]
        step = {
            "code": code,
            "title": title,
            "hint": hint,
            "done": done,
            "route": route,
        }
        steps.append(step)
        if not done and next_step is None:
            next_step = step

    completed_steps = sum(1 for code in done_by_code if done_by_code[code])
    missing_steps = [
        step for step in steps if step["code"] != "confirm" and not step.get("done")
    ]
    return {
        "is_confirmed": is_confirmed,
        "is_ready_to_confirm": is_ready_to_confirm,
        "completed_steps": completed_steps,
        "total_steps": len(RATE_CARD_STEP_DEFINITIONS),
        "next_step": next_step,
        "steps": steps,
        "missing_steps": missing_steps,
    }


def get_setup_status_for_user(user) -> dict:
    try:
        shop = Shop.objects.filter(owner=user).only(*SHOP_STATUS_ONLY_FIELDS).order_by("id").first()
    except (ProgrammingError, OperationalError):
        shop = None
    return _build_status_for_shop(shop)


def get_setup_status_for_shop(shop: Shop) -> dict:
    return _build_status_for_shop(shop)


def get_setup_status(user) -> dict:
    status = get_setup_status_for_user(user)
    return {
        "has_shop": status["has_shop"],
        "has_materials": status["has_materials"],
        "has_rate_card": status.get("has_rate_card", False),
        "has_papers": status["has_papers"],
        "has_machines": status["has_machines"],
        "has_pricing": status["has_pricing"],
        "has_finishing": status["has_finishing"],
        "has_published_products": status["shop_published"],
        "pricing_ready": status["can_price_requests"],
        "next_step": "done" if status["next_step"] == "complete" else status["next_step"],
        "completion_percent": status["rate_card_completeness"],
    }


def pricing_exists(shop: Shop) -> bool:
    return bool(
        PrintingRate.objects.filter(machine__shop=shop, is_active=True).exists()
        and Paper.objects.filter(shop=shop, is_active=True, selling_price__gt=0).exists()
    )


def get_product_publish_check(product: Product) -> dict:
    reasons = []
    if not product.name:
        reasons.append("Product name is required.")
    if not product.default_finished_width_mm or not product.default_finished_height_mm:
        reasons.append("Default finished dimensions are required.")
    if not Machine.objects.filter(shop=product.shop, is_active=True).exists():
        reasons.append("Add at least one machine before publishing products.")
    if not pricing_exists(product.shop):
        reasons.append("Add papers and printing rates before publishing products.")
    return {
        "can_publish": not reasons,
        "block_reasons": reasons,
    }
