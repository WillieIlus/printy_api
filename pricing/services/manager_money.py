"""Manager money view (law 49-51): printer price, markup, fee, earnings.

Reads only the stored QuoteFinancialSplit (the single fee function's
output) - never a second copy of the maths. Manager earnings are
``client price - printer price - Printy fee`` in Decimal, exactly as
stored. Authorization is the caller's job; the view layer filters to
the owning manager and returns 404 to everyone else.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.utils import timezone

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

PAYOUT_QUOTED = "quoted"
PAYOUT_AWAITING = "awaiting_payment"
PAYOUT_HELD = "held_in_escrow"
PAYOUT_RELEASED = "released"
PAYOUT_REFUNDED = "refunded"
PAYOUT_CANCELLED = "cancelled"

HELD_PAYMENT_STATUSES = {"confirmed", "release_ready", "payout_on_hold"}
PAID_STATUSES = HELD_PAYMENT_STATUSES | {"released"}


def _money(value) -> Decimal:
    if value is None:
        return ZERO
    return Decimal(str(value)).quantize(CENT)


def is_test_job(job) -> bool:
    """Test/sandbox jobs carry no dedicated flag today (law 51): they are
    tagged in workflow/operational metadata or a TEST- managed reference."""
    for source in (getattr(job, "workflow_metadata", None), getattr(job, "operational_snapshot", None)):
        if isinstance(source, dict) and (source.get("test_job") or source.get("sandbox")):
            return True
    reference = str(getattr(job, "managed_reference", "") or "").upper()
    return reference.startswith("TEST")


def payout_status_for_job(job) -> str:
    """Derived per-job payout status reusing existing job/payment statuses."""
    payment_status = str(getattr(job, "payment_status", "") or "").strip().lower()
    status = str(getattr(job, "status", "") or "").strip().lower()
    if payment_status == "refunded":
        return PAYOUT_REFUNDED
    if status == "cancelled":
        return PAYOUT_CANCELLED
    if payment_status == "released":
        return PAYOUT_RELEASED
    if payment_status in HELD_PAYMENT_STATUSES:
        return PAYOUT_HELD
    if status in {"draft", "quoted"}:
        return PAYOUT_QUOTED
    if status == "awaiting_payment" or payment_status in {"pending", "confirmation_pending", ""}:
        # A job past acceptance with no payment state recorded is treated as
        # paid-in-progress only when its workflow status says money landed.
        if status in {
            "payment_confirmed",
            "assigned",
            "in_production",
            "finishing",
            "ready",
            "delivered",
            "completed",
        }:
            return PAYOUT_HELD
        return PAYOUT_AWAITING
    return PAYOUT_AWAITING


def source_kind_for_split(split) -> str:
    """own_client = manager-added (fee waived, frozen flag); else Printy-sourced."""
    return "own_client" if bool(getattr(split, "fee_waived", False)) else "printy_sourced"


def _split_for_quote(quote):
    if quote is None or getattr(quote, "pk", None) is None:
        return None
    from quotes.models import QuoteFinancialSplit

    return (
        QuoteFinancialSplit.objects.filter(quote_id=quote.pk)
        .select_related("policy_used")
        .first()
    )


def money_amounts_from_split(split) -> dict:
    """The manager money figures from one stored split (no recomputation)."""
    if split is None:
        return {
            "printer_price": None,
            "markup": None,
            "client_price": None,
            "printy_fee": None,
            "manager_earnings": None,
            "manager_payout": None,
            "fee_waived": False,
            "source_kind": "printy_sourced",
            "currency": "KES",
        }
    printer_price = _money(split.production_cost)
    client_price = _money(split.client_total)
    printy_fee = _money(split.printy_fee)
    return {
        "printer_price": printer_price,
        "markup": _money(split.manager_markup),
        "client_price": client_price,
        "printy_fee": printy_fee,
        "manager_earnings": (client_price - printer_price - printy_fee).quantize(CENT),
        # The stored payout figure itself (broker_payout). It differs from
        # manager_earnings by the printer-side uplift (shop_payout -
        # production cost) whenever the shop floor multiple is above 1.
        "manager_payout": _money(split.broker_payout),
        "fee_waived": bool(split.fee_waived),
        "source_kind": source_kind_for_split(split),
        "currency": getattr(split, "currency", "") or "KES",
    }


def _is_quote_manager(quote, manager) -> bool:
    if manager is None or not getattr(manager, "pk", None):
        return False
    from pricing.services.fee_waiver import _manager_candidates

    quote_request = getattr(quote, "quote_request", None)
    candidates = list(_manager_candidates(quote_request)) if quote_request is not None else []
    created_by = getattr(quote, "created_by", None)
    if created_by is not None:
        candidates.append(created_by)
    return any(getattr(candidate, "pk", None) == manager.pk for candidate in candidates)


def manager_money_for_quote(quote, *, manager) -> dict:
    """Money for one quote, for its own manager only (law 49/51)."""
    if not _is_quote_manager(quote, manager):
        raise PermissionDenied("This quote does not belong to you.")
    split = _split_for_quote(quote)
    amounts = money_amounts_from_split(split)
    if amounts["client_price"] is None and getattr(quote, "total", None) is not None:
        amounts["client_price"] = _money(quote.total)
    return {
        "quote_id": quote.pk,
        "manager_id": manager.pk,
        **amounts,
    }


def manager_money_for_job(job, *, manager) -> dict:
    """Money + payout status for one job, for its own broker-manager only."""
    if manager is None or getattr(job, "broker_id", None) != getattr(manager, "pk", None):
        raise PermissionDenied("This job does not belong to you.")
    split = _split_for_quote(getattr(job, "source_quote", None))
    amounts = money_amounts_from_split(split)
    if amounts["client_price"] is None and getattr(job, "client_total", None) is not None:
        amounts["client_price"] = _money(job.client_total)
    if amounts["printy_fee"] is None and getattr(job, "printy_fee", None) is not None:
        amounts["printy_fee"] = _money(job.printy_fee)
        if amounts["printer_price"] is not None and amounts["client_price"] is not None:
            amounts["manager_earnings"] = (
                amounts["client_price"] - amounts["printer_price"] - amounts["printy_fee"]
            ).quantize(CENT)
    return {
        "job_id": job.pk,
        "reference": getattr(job, "managed_reference", "") or "",
        "manager_id": manager.pk,
        "payout_status": payout_status_for_job(job),
        "is_test_job": is_test_job(job),
        "fee_waived": bool(getattr(job, "fee_waived", False)) if split is None else amounts["fee_waived"],
        "source_kind": amounts["source_kind"],
        "printer_price": amounts["printer_price"],
        "markup": amounts["markup"],
        "client_price": amounts["client_price"],
        "printy_fee": amounts["printy_fee"],
        "manager_earnings": amounts["manager_earnings"],
        "manager_payout": amounts.get("manager_payout"),
        "currency": amounts["currency"],
    }


def _empty_bucket() -> dict:
    return {
        "job_count": 0,
        "earnings_released": ZERO,
        "earnings_held_in_escrow": ZERO,
        "fees_paid": ZERO,
    }


def manager_money_summary(manager, *, range_key: str = "30d", include_test: bool = False) -> dict:
    """Per-manager totals by range + own/Printy-sourced split (law 51).

    Scope: jobs brokered by this manager in the range, excluding cancelled
    jobs entirely. Refunded jobs count in job_count but contribute no
    earnings or fees. Fees paid are the Printy fees on released jobs.
    """
    from jobs.models import ManagedJob

    range_key = str(range_key or "30d").strip().lower()
    if range_key not in {"7d", "30d", "all"}:
        raise ValueError("range must be 7d, 30d or all")
    queryset = ManagedJob.objects.filter(broker=manager)
    if range_key != "all":
        days = 7 if range_key == "7d" else 30
        queryset = queryset.filter(created_at__gte=timezone.now() - timedelta(days=days))
    queryset = queryset.select_related("source_quote__financial_split").order_by("id")

    totals = _empty_bucket()
    by_source = {"own_client": _empty_bucket(), "printy_sourced": _empty_bucket()}
    for job in queryset.iterator():
        payout_status = payout_status_for_job(job)
        if payout_status == PAYOUT_CANCELLED:
            continue
        if is_test_job(job) and not include_test:
            continue
        split = _split_for_quote(getattr(job, "source_quote", None))
        amounts = money_amounts_from_split(split)
        bucket = by_source[amounts["source_kind"]]
        for target in (totals, bucket):
            target["job_count"] += 1
        if payout_status == PAYOUT_REFUNDED:
            continue
        earnings = amounts["manager_earnings"] or ZERO
        fee = amounts["printy_fee"] or ZERO
        if payout_status == PAYOUT_RELEASED:
            for target in (totals, bucket):
                target["earnings_released"] += earnings
                target["fees_paid"] += fee
        elif payout_status == PAYOUT_HELD:
            for target in (totals, bucket):
                target["earnings_held_in_escrow"] += earnings

    def _finalize(bucket: dict) -> dict:
        return {
            "job_count": bucket["job_count"],
            "earnings_released": bucket["earnings_released"].quantize(CENT),
            "earnings_held_in_escrow": bucket["earnings_held_in_escrow"].quantize(CENT),
            "fees_paid": bucket["fees_paid"].quantize(CENT),
        }

    return {
        "manager_id": manager.pk,
        "range": range_key,
        "include_test": bool(include_test),
        "currency": "KES",
        "totals": _finalize(totals),
        "by_source": {kind: _finalize(bucket) for kind, bucket in by_source.items()},
    }
