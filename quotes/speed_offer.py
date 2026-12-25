"""Buyer-safe speed offers attached to a sent quote.

The manager's quote carries every timeline the printer can meet, priced with
the manager's margin. Buyers see only the label, price and ready time; the
production amount stays inside ``response_snapshot`` for repricing and payout.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError

from pricing.services.platform_fee_policy import calculate_financial_split


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def buyer_speed_from_snapshot(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    """The buyer-safe selected speed: label/time only, never cost or uplift."""
    raw = _as_dict(snapshot).get("speed")
    if not isinstance(raw, dict):
        return None
    tier = _as_dict(raw.get("tier"))
    return {
        "key": tier.get("key") or raw.get("key"),
        "label": tier.get("label") or raw.get("label"),
        "turnaround_hours": raw.get("turnaround_hours"),
        "ready_by": raw.get("ready_by"),
        "ready_label": raw.get("ready_label"),
        "surcharge_percent": raw.get("surcharge_percent"),
        "is_estimate": True,
    }


def buyer_speed_options_from_snapshot(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Project every stored option down to the buyer-safe fields."""
    payload = _as_dict(snapshot)
    customer_pricing = _as_dict(payload.get("customer_pricing"))
    rows = customer_pricing.get("speed_options")
    if not isinstance(rows, list):
        rows = payload.get("speed_options")
    if not isinstance(rows, list):
        return []
    return [
        option
        for option in (buyer_speed_option(row) for row in rows if isinstance(row, dict))
        if option["key"] and option["price"]
    ]


def buyer_speed_option(row: dict[str, Any]) -> dict[str, Any]:
    tier = _as_dict(row.get("tier"))
    return {
        "key": tier.get("key") or row.get("key"),
        "label": tier.get("label") or row.get("label"),
        "price": str(row.get("price") or row.get("client_price") or ""),
        "turnaround_hours": row.get("turnaround_hours"),
        "ready_by": row.get("ready_by"),
        "ready_label": row.get("ready_label"),
        "surcharge_percent": row.get("surcharge_percent"),
        "is_estimate": True,
    }


def build_speed_offer_rows(
    *,
    options: list[dict[str, Any]],
    gross_margin_type: str,
    gross_margin_amount: Decimal,
    markup_ratio: Decimal | None,
    fee_waived: bool,
    policy: Any = None,
) -> list[dict[str, Any]]:
    """Price every printer timeline with the same manager margin.

    Each row carries the buyer price and the production amount plus the raw
    tier data needed to freeze the choice later. Options that break the fee
    policy cap or floor are omitted instead of handing the buyer a price that
    cannot be accepted.
    """
    rows: list[dict[str, Any]] = []
    for option in options:
        production = Decimal(str(option["production_total"]))
        if gross_margin_type == "fixed":
            client_request = production + gross_margin_amount
        else:
            ratio = markup_ratio if markup_ratio is not None else Decimal("0")
            client_request = production * (Decimal("1") + ratio)
        try:
            split = calculate_financial_split(
                production_cost=production,
                broker_client_price=client_request,
                policy=policy,
                fee_waived=fee_waived,
            )
        except ValidationError:
            continue
        rows.append(
            {
                **option,
                "production_total": str(split.production_cost),
                "price": str(split.client_total),
            }
        )
    return rows
