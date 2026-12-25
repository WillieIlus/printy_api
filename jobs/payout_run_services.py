"""Admin payout-run batching services (2.2).

One PayoutRun is one Daraja B2C request for one recipient person. Several
ManagedJobPayout rows (across several jobs) for that same recipient are linked
to the run and paid together, so the per-transaction B2C fee is paid once per
recipient group (subject to the per-transaction cap).

All business logic lives here; the views in jobs/payout_views.py stay thin.
Rows without a payout_run keep using the existing per-row auto path unchanged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from jobs import auto_payouts
from jobs.audit_services import EVENT_PAYOUT_RELEASED, record_job_status_event
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import ManagedJob, ManagedJobPayout as P, PayoutRun
from jobs.payout_rollup import all_expected_payouts_released
from jobs.payout_state import (
    SOURCE_AUTO,
    SOURCE_B2C_CALLBACK,
    SOURCE_MANUAL,
    SOURCE_SYSTEM,
    transition,
)
from notifications import services as notification_services
from notifications.models import Notification
from notifications.services import notify

_ORIGINAL_AUTO_GET_B2C = auto_payouts.get_b2c_client
_ORIGINAL_NOTIFY = notify

logger = logging.getLogger("payments")

HELD_PAYMENT_STATUSES = {
    ManagedJobPaymentStatus.CONFIRMED,
    ManagedJobPaymentStatus.RELEASE_READY,
    ManagedJobPaymentStatus.PAYOUT_ON_HOLD,
}

STATUS_QUEUED = PayoutRun.STATUS_QUEUED
STATUS_PROCESSING = PayoutRun.STATUS_PROCESSING
STATUS_RELEASED = PayoutRun.STATUS_RELEASED
STATUS_FAILED = PayoutRun.STATUS_FAILED
STATUS_NEEDS_REVIEW = PayoutRun.STATUS_NEEDS_REVIEW
STATUS_CANCELLED = PayoutRun.STATUS_CANCELLED


class PayoutRunError(ValidationError):
    def __init__(self, message: str, *, code: str):
        super().__init__(message, code=code)
        self.code_name = code


# ---------------------------------------------------------------------------
# small helpers / configuration
# ---------------------------------------------------------------------------


def _dec(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else "0")).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0.00")


def _amount_str(value) -> str:
    return str(_dec(value))


def _int_setting(name: str, default: int) -> int:
    try:
        return int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def min_amount() -> Decimal:
    return _dec(getattr(settings, "PAYOUT_RUN_MIN_AMOUNT_KES", 0) or 0)


def per_txn_cap() -> Decimal:
    cap = _dec(_int_setting("AUTO_PAYOUT_MAX_AMOUNT", 50000))
    return cap if cap > 0 else Decimal("50000.00")


def daily_cap() -> Decimal:
    cap = _dec(_int_setting("AUTO_PAYOUT_DAILY_CAP", 200000))
    return cap if cap > 0 else Decimal("200000.00")


def _fee_table() -> list[dict]:
    raw = getattr(settings, "B2C_FEE_TABLE", [])
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    tiers: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            maximum = _dec(item.get("max_amount"))
            fee = _dec(item.get("fee"))
        except Exception:  # noqa: BLE001
            continue
        if maximum > 0 and fee >= 0:
            tiers.append({"max_amount": maximum, "fee": fee})
    return sorted(tiers, key=lambda row: row["max_amount"])


def fee_estimate_configured() -> bool:
    return bool(_fee_table())


def estimate_fee(amount) -> Decimal | None:
    """Fee for one B2C transaction of ``amount``, or None if not configured/covered."""
    tiers = _fee_table()
    if not tiers:
        return None
    value = _dec(amount)
    for tier in tiers:
        if value <= tier["max_amount"]:
            return tier["fee"]
    return None


def _estimate_amount_fee(amount) -> Decimal | None:
    """Estimate a fee; split batches under the per-transaction cap when needed."""
    cap = per_txn_cap()
    value = _dec(amount)
    if value <= cap:
        return estimate_fee(value)
    # Simulate the same fewest-batches split used by execute.
    total_fee = Decimal("0.00")
    remaining = value
    while remaining > 0:
        chunk = min(remaining, cap)
        fee = estimate_fee(chunk)
        if fee is None:
            return None
        total_fee += fee
        remaining -= chunk
    return total_fee


def payout_run_mode() -> str:
    env_a = str(getattr(settings, "MPESA_ENV", "") or "").strip().lower()
    env_b = str(getattr(settings, "MPESA_ENVIRONMENT", "") or "").strip().lower()
    return "live" if "production" in {env_a, env_b} else "sandbox"


def get_b2c_client():
    # Honour patches on either this module/auto_payouts or payments.b2c.
    if auto_payouts.get_b2c_client is not _ORIGINAL_AUTO_GET_B2C:
        return auto_payouts.get_b2c_client()
    from payments import b2c as b2c_module

    return b2c_module.get_b2c_client()


# ---------------------------------------------------------------------------
# recipient / phone presentation (masked; no client contact)
# ---------------------------------------------------------------------------


def _mask_phone(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    if len(text) <= 7:
        return f"{text[:1]}{'*' * (len(text) - 2)}{text[-1:]}"
    return f"{text[:4]}{'*' * max(3, len(text) - 7)}{text[-3:]}"


def recipient_phone_info(user) -> dict:
    """Return {msisdn, masked, status, detail} for a payout recipient.

    ``status`` is ``verified`` (number proven), ``usable`` (valid number, not
    proven — payable while ``PAYOUT_REQUIRE_VERIFIED_PHONE`` is off),
    ``unverified`` (only when that policy is on), ``invalid`` or ``missing``.
    Only a usable/verified number ever populates ``msisdn``.
    """
    if user is None:
        return {
            "msisdn": "",
            "masked": "",
            "status": "missing",
            "detail": "No recipient account for this payout.",
        }
    candidate = auto_payouts.stored_msisdn(user)
    if not candidate:
        return {
            "msisdn": "",
            "masked": "",
            "status": "missing",
            "detail": "The recipient has no phone number saved on their account.",
        }
    if not auto_payouts.is_valid_msisdn(candidate):
        return {
            "msisdn": "",
            "masked": _mask_phone(candidate),
            "status": "invalid",
            "detail": (
                "The recipient's saved phone number is not a usable M-Pesa number "
                "(2547XXXXXXXX or 2541XXXXXXXX)."
            ),
        }
    if auto_payouts.phone_is_verified(user):
        return {
            "msisdn": candidate,
            "masked": _mask_phone(candidate),
            "status": "verified",
            "detail": "",
        }
    if auto_payouts.require_verified_phone():
        return {
            "msisdn": "",
            "masked": _mask_phone(candidate),
            "status": "unverified",
            "detail": "The recipient has no verified valid M-Pesa phone number.",
        }
    return {
        "msisdn": candidate,
        "masked": _mask_phone(candidate),
        "status": "usable",
        "detail": "Unverified number; payable while phone verification is optional.",
    }


def _recipient_payload(user) -> dict:
    if user is None:
        return {
            "id": None,
            "name": "",
            "phone_masked": "",
            "phone_status": "missing",
            "verified": False,
        }
    info = recipient_phone_info(user)
    return {
        "id": user.id,
        "name": getattr(user, "name", "") or getattr(user, "email", "") or "",
        "phone_masked": info["masked"],
        "phone_status": info["status"],
        "verified": info["status"] == "verified",
        "phone_payable": info["status"] in {"verified", "usable"},
    }


def _retained_by_printy(job) -> str:
    from jobs.settlement_compat import get_financial_split_for_job

    split = get_financial_split_for_job(job) or {}
    value = split.get("printy_fee") if split else None
    if value is None:
        value = getattr(job, "printy_fee", None)
    return _amount_str(value or 0)


# ---------------------------------------------------------------------------
# eligibility / blockers (EXACTLY the auto-payout evaluation rules)
# ---------------------------------------------------------------------------


def _blocker(code: str, detail: str | None = None) -> dict:
    text = detail or auto_payouts.WAITING_REASON_TEXT.get(str(code)) or str(code).replace("_", " ")
    return {"code": str(code), "detail": str(text)}


def _dedupe_blockers(blockers: list[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for item in blockers:
        key = (str(item.get("code") or ""), str(item.get("detail") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _job_blockers(job, ev) -> list[dict]:
    blockers: list[dict] = []
    if ev.waiting_reason:
        blockers.append(_blocker(ev.waiting_reason))
    if ev.review_reason:
        blockers.append(_blocker(ev.review_reason))
    payment_status = str(job.payment_status or "")
    if payment_status == ManagedJobPaymentStatus.RELEASED:
        blockers.append(_blocker("already_released", "This job's payouts are already released."))
    elif payment_status not in HELD_PAYMENT_STATUSES:
        blockers.append(
            _blocker(
                "custody_not_held",
                f"Funds are not held in custody for this job (payment status: {payment_status or 'unknown'}).",
            )
        )
    return blockers


def _payee_blockers(payee, recipient) -> list[dict]:
    blockers: list[dict] = []
    if getattr(payee, "waiting_reason", ""):
        blockers.append(_blocker(payee.waiting_reason))
    if getattr(payee, "review_reason", ""):
        blockers.append(_blocker(payee.review_reason))
    if recipient is None:
        blockers.append(
            _blocker(
                "no_recipient",
                f"No recipient account for the {getattr(payee, 'role', 'payout')} payout.",
            )
        )
        return blockers
    if not auto_payouts.can_receive_payouts(recipient):
        blockers.append(_blocker("recipient_cannot_receive_payouts"))
    info = recipient_phone_info(recipient)
    if info["status"] == "missing":
        blockers.append(_blocker(auto_payouts.WAIT_PHONE_MISSING, info["detail"]))
    elif info["status"] == "invalid":
        blockers.append(_blocker(auto_payouts.WAIT_PHONE_INVALID, info["detail"]))
    elif info["status"] == "unverified":
        blockers.append(_blocker(auto_payouts.WAIT_PHONE_UNVERIFIED, info["detail"]))
    return blockers


_ROW_STATUS_BLOCKERS = {
    P.STATUS_PROCESSING: ("payout_processing", "This payout is already processing through B2C."),
    P.STATUS_RELEASED: ("payout_released", "This payout has already been released."),
    P.STATUS_ON_HOLD: ("payout_on_hold", "This payout is on hold."),
    P.STATUS_CANCELLED: ("payout_cancelled", "This payout was cancelled."),
    P.STATUS_NEEDS_REVIEW: ("payout_needs_review", "This payout needs admin review before it can be paid."),
}


def _row_blockers(row, *, ev_cache: dict, include_caps: bool = True) -> dict:
    job = row.managed_job
    ev = ev_cache.get(job.id)
    if ev is None:
        ev = auto_payouts.evaluate_job(job)
        ev_cache[job.id] = ev
    payee = next((candidate for candidate in ev.payees if candidate.role == row.recipient_role), None)
    recipient = (
        payee.recipient
        if payee is not None
        else (row.recipient if row.recipient_id else None)
    )
    blockers: list[dict] = []
    blockers.extend(_job_blockers(job, ev))

    if payee is None:
        blockers.append(
            _blocker(
                "payout_not_expected",
                f"No {row.recipient_role} payout is expected for this job.",
            )
        )
    else:
        blockers.extend(_payee_blockers(payee, recipient))
        if row.recipient_id and getattr(payee.recipient, "id", None) and row.recipient_id != payee.recipient.id:
            blockers.append(
                _blocker("recipient_mismatch", "Payout recipient does not match the job's current payee.")
            )
        if payee.amount is not None and _dec(row.amount) != _dec(payee.amount):
            blockers.append(
                _blocker(
                    "amount_mismatch",
                    f"Payout amount {row.amount} does not match the expected {payee.amount}.",
                )
            )

    if row.payout_run_id:
        blockers.append(
            _blocker("already_in_run", f"This payout is already in payout run #{row.payout_run_id}.")
        )
    status_block = _ROW_STATUS_BLOCKERS.get(row.status)
    if status_block:
        blockers.append(_blocker(status_block[0], status_block[1]))
    elif row.status not in {P.STATUS_PENDING, P.STATUS_FAILED}:
        blockers.append(_blocker("ineligible_status", f"Payout status '{row.status}' is not payable."))

    if str(row.currency or "") != "KES":
        blockers.append(_blocker("unsupported_currency", "Only KES payouts are supported."))
    amount = _dec(row.amount)
    if amount <= 0:
        blockers.append(_blocker("invalid_amount", "Payout amount must be positive."))
    if amount != amount.to_integral_value():
        blockers.append(_blocker("amount_not_whole_kes"))
    if include_caps and amount > per_txn_cap():
        blockers.append(
            _blocker(
                "over_per_txn_cap",
                f"Payout {amount} is above the per-transaction cap {per_txn_cap()}.",
            )
        )
    return {
        "blockers": _dedupe_blockers(blockers),
        "job": job,
        "ev": ev,
        "payee": payee,
        "recipient": recipient,
    }


def custody_release_blockers(job) -> list[dict]:
    """Blockers for a direct custody release / Django admin release action.

    Uses the same auto-payout eligibility evaluation as payout-run preview and
    execute. Existing rows (if any) must be payable (pending/failed, not in a
    run); a missing shop owner is a blocker, never a silent skip.
    """
    ev = auto_payouts.evaluate_job(job)
    blockers: list[dict] = []
    blockers.extend(_job_blockers(job, ev))
    if not ev.payees:
        blockers.append(_blocker("no_payouts", "No payouts are owed for this job."))
    for payee in ev.payees:
        blockers.extend(_payee_blockers(payee, payee.recipient))
        if payee.amount is not None and _dec(payee.amount) != _dec(payee.amount).to_integral_value():
            blockers.append(_blocker("amount_not_whole_kes"))
        existing = (
            P.objects.filter(managed_job=job, recipient_role=payee.role).first()
        )
        if existing is not None:
            if existing.payout_run_id:
                blockers.append(
                    _blocker(
                        "already_in_run",
                        f"This payout is already in payout run #{existing.payout_run_id}.",
                    )
                )
            status_block = _ROW_STATUS_BLOCKERS.get(existing.status)
            if status_block:
                blockers.append(_blocker(status_block[0], status_block[1]))
            elif existing.status not in {P.STATUS_PENDING, P.STATUS_FAILED}:
                blockers.append(
                    _blocker("ineligible_status", f"Payout status '{existing.status}' is not payable.")
                )
            if _dec(existing.amount) != _dec(payee.amount):
                blockers.append(
                    _blocker(
                        "amount_mismatch",
                        f"Payout amount {existing.amount} does not match the expected {payee.amount}.",
                    )
                )
    return _dedupe_blockers(blockers)


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------


def _group_key(recipient, currency) -> tuple[int | None, str]:
    return (getattr(recipient, "id", None), str(currency or "KES"))


def _group_estimated_fee(total: Decimal) -> Decimal | None:
    if not fee_estimate_configured():
        return None
    return _estimate_amount_fee(total)


def build_payout_run_preview(*, now=None) -> dict:
    """Read-only preview grouped by recipient person (user + currency)."""
    now = now or timezone.now()
    ev_cache: dict = {}
    rows = list(
        P.objects.select_related(
            "managed_job",
            "managed_job__source_quote",
            "managed_job__broker",
            "managed_job__assigned_shop",
            "managed_job__assigned_shop__owner",
            "managed_job__client",
            "recipient",
            "recipient__profile",
            "assignment",
            "payout_run",
        )
        .exclude(status__in=[P.STATUS_RELEASED, P.STATUS_CANCELLED])
        .order_by("id")
    )
    sent_today = auto_payouts._sent_today_total(now)
    cap_daily = daily_cap()
    cap_txn = per_txn_cap()
    minimum = min_amount()

    grouped: OrderedDict[tuple[int | None, str], list[dict]] = OrderedDict()
    for row in rows:
        info = _row_blockers(row, ev_cache=ev_cache, include_caps=True)
        recipient = info["recipient"]
        key = _group_key(recipient, row.currency)
        grouped.setdefault(key, []).append({"row": row, **info})

    groups: list[dict] = []
    for key in sorted(grouped.keys(), key=lambda k: ((k[0] is None), k[0] or 0, k[1])):
        infos = grouped[key]
        recipient = infos[0]["recipient"]
        roles = sorted({item["row"].recipient_role for item in infos})
        total = sum((_dec(item["row"].amount) for item in infos), Decimal("0.00"))
        blockers: list[dict] = []
        lines: list[dict] = []
        for item in infos:
            row = item["row"]
            blockers.extend(item["blockers"])
            lines.append(
                {
                    "payout_id": row.id,
                    "job_id": row.managed_job_id,
                    "job_code": getattr(item["job"], "managed_reference", "") or f"MJ-{row.managed_job_id}",
                    "amount": _amount_str(row.amount),
                    "role": row.recipient_role,
                    "status": row.status,
                    "blockers": item["blockers"],
                    "retained_by_printy": _retained_by_printy(item["job"]),
                }
            )
        if total < minimum:
            blockers.append(
                _blocker(
                    "below_minimum",
                    f"below minimum, rolls over to next run (minimum KSh {minimum})",
                )
            )
        if sent_today + total > cap_daily:
            blockers.append(
                _blocker(
                    "daily_cap_reached",
                    f"Group total {total} would exceed the daily cap {cap_daily} "
                    f"(already sent today {sent_today}).",
                )
            )
        if total != total.to_integral_value():
            blockers.append(_blocker("amount_not_whole_kes"))
        blockers = _dedupe_blockers(blockers)
        payload = _recipient_payload(recipient)
        group = {
            "recipient_id": getattr(recipient, "id", None),
            "recipient": payload,
            "recipient_name": payload["name"],
            "recipient_phone": payload["phone_masked"],
            "phone_masked": payload["phone_masked"],
            "phone_status": payload["phone_status"],
            "roles": roles,
            "currency": key[1],
            "job_count": len({item["row"].managed_job_id for item in infos}),
            "payout_count": len(infos),
            "payout_ids": [item["row"].id for item in infos],
            "total": _amount_str(total),
            "total_amount": _amount_str(total),
            "lines": lines,
            "blockers": blockers,
            "executable": not blockers,
        }
        if fee_estimate_configured():
            fee = _group_estimated_fee(total)
            group["estimated_fee"] = str(fee) if fee is not None else None
        groups.append(group)

    # Completed jobs that have no payout rows yet.
    from django.db.models import Count

    unprepared_jobs: list[dict] = []
    completed = (
        ManagedJob.objects.filter(status=ManagedJobStatus.COMPLETED)
        .annotate(_payout_count=Count("payouts"))
        .filter(_payout_count=0)
        .select_related(
            "source_quote",
            "broker",
            "assigned_shop",
            "assigned_shop__owner",
            "client",
        )
        .order_by("id")
    )
    for job in completed:
        ev = ev_cache.get(job.id)
        if ev is None:
            ev = auto_payouts.evaluate_job(job)
            ev_cache[job.id] = ev
        job_blockers = _job_blockers(job, ev)
        payees_payload: list[dict] = []
        any_payee_blocker = False
        for payee in ev.payees:
            pb = _payee_blockers(payee, payee.recipient)
            if payee.amount is not None and _dec(payee.amount) != _dec(payee.amount).to_integral_value():
                pb.append(_blocker("amount_not_whole_kes"))
            if payee.amount is not None and _dec(payee.amount) > cap_txn:
                pb.append(
                    _blocker(
                        "over_per_txn_cap",
                        f"Payout {_dec(payee.amount)} is above the per-transaction cap {cap_txn}.",
                    )
                )
            pb = _dedupe_blockers(pb)
            any_payee_blocker = any_payee_blocker or bool(pb)
            rp = _recipient_payload(payee.recipient)
            payees_payload.append(
                {
                    "role": payee.role,
                    "recipient_id": rp["id"],
                    "recipient": rp,
                    "recipient_name": rp["name"],
                    "recipient_phone": rp["phone_masked"],
                    "phone_status": rp["phone_status"],
                    "amount": _amount_str(payee.amount),
                    "blockers": pb,
                }
            )
        unprepared_jobs.append(
            {
                "job_id": job.id,
                "job_code": job.managed_reference or f"MJ-{job.id}",
                "job_reference": job.managed_reference or f"MJ-{job.id}",
                "status": job.status,
                "payment_status": job.payment_status,
                "needs_preparing": True,
                "payees": payees_payload,
                "blockers": _dedupe_blockers(job_blockers),
                "executable": not job_blockers and bool(payees_payload) and not any_payee_blocker,
                "retained_by_printy": _retained_by_printy(job),
            }
        )

    response = {
        "mode": payout_run_mode(),
        "fee_estimate_configured": fee_estimate_configured(),
        "available_balance": None,
        "groups": groups,
        "unprepared_jobs": unprepared_jobs,
        "min_amount": _amount_str(minimum),
        "per_txn_cap": _amount_str(cap_txn),
    }
    if fee_estimate_configured():
        total_fee = Decimal("0.00")
        any_fee = False
        for group in groups:
            if group.get("estimated_fee") is not None:
                total_fee += _dec(group["estimated_fee"])
                any_fee = True
        response["estimated_fee_total"] = str(total_fee) if any_fee else None
        response["total_estimated_fee"] = response["estimated_fee_total"]
        response["estimated_fee"] = response["estimated_fee_total"]
    return response


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def _token_prefix(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
    return f"PRINTY-PR-{digest}-"


def _coerce_ids(values) -> list[int]:
    if values is None:
        return []
    if isinstance(values, (str, int)):
        values = [values]
    out: list[int] = []
    for value in values:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            out.append(number)
    return out


def _extra_field(detail: str, payload=None) -> dict:
    out: dict = {"ref": detail} if detail else {}
    if payload is not None:
        out["ref_payload"] = payload
    return out


def _split_batches(rows: list[P], cap: Decimal) -> list[list[P]]:
    """Fewest-batches first-fit-decreasing split under the per-transaction cap."""
    ordered = sorted(rows, key=lambda row: (-_dec(row.amount), row.id))
    batches: list[list[P]] = []
    totals: list[Decimal] = []
    for row in ordered:
        amount = _dec(row.amount)
        placed = False
        for index, current in enumerate(totals):
            if current + amount <= cap:
                batches[index].append(row)
                totals[index] = current + amount
                placed = True
                break
        if not placed:
            batches.append([row])
            totals.append(amount)
    return batches


def _run_summary(run: PayoutRun) -> dict:
    return {
        "id": run.id,
        "run_id": run.id,
        "amount": _amount_str(run.total_amount),
        "status": run.status,
        "idempotency_key": run.idempotency_key,
        "b2c_conversation_id": run.b2c_conversation_id or "",
        "receipt": run.receipt or "",
    }


def _run_outcome_reason(run: PayoutRun) -> str:
    pr = run.provider_response if isinstance(run.provider_response, dict) else {}
    for key in ("error", "rejection_reason", "reason"):
        value = pr.get(key)
        if value:
            return str(value)
    for key in ("rejection", "result"):
        value = pr.get(key)
        if isinstance(value, dict):
            desc = value.get("ResultDesc") or value.get("errorMessage") or value.get("ResponseDescription")
            if desc:
                return str(desc)
    return ""


def _group_outcome(
    *,
    recipient,
    roles: list[str],
    total: Decimal,
    status: str,
    reason: str,
    blockers: list[dict],
    runs: list[PayoutRun] | None = None,
    payout_ids: list[int] | None = None,
) -> dict:
    rp = _recipient_payload(recipient)
    run_list = list(runs or [])
    run_ids = [run.id for run in run_list]
    return {
        "recipient": rp["id"],
        "recipient_id": rp["id"],
        "recipient_name": rp["name"],
        "recipient_phone": rp["phone_masked"],
        "phone_status": rp["phone_status"],
        "roles": roles,
        "amount": _amount_str(total),
        "status": status,
        "reason": reason,
        "blockers": blockers,
        "run_id": run_ids[0] if run_ids else None,
        "run_ids": run_ids,
        "runs": [_run_summary(run) for run in run_list],
        "payout_ids": sorted(payout_ids or []),
    }


def _outcomes_from_existing_runs(token: str) -> dict | None:
    prefix = _token_prefix(token)
    runs = list(
        PayoutRun.objects.select_related("recipient", "recipient__profile")
        .filter(idempotency_key__startswith=prefix)
        .order_by("id")
    )
    if not runs:
        return None
    # Prefer the stored response snapshot so a replay returns the same outcome.
    for run in runs:
        pr = run.provider_response if isinstance(run.provider_response, dict) else {}
        snapshot = pr.get("execute_outcomes_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("outcomes") is not None:
            return {
                "idempotency_token": token,
                "outcomes": snapshot["outcomes"],
                "replayed": True,
            }
    grouped: OrderedDict[tuple[int | None, str], list[PayoutRun]] = OrderedDict()
    for run in runs:
        grouped.setdefault((run.recipient_id, run.currency), []).append(run)
    outcomes: list[dict] = []
    for (rid, currency), run_list in grouped.items():
        recipient = run_list[0].recipient
        statuses = [run.status for run in run_list]
        if all(status == STATUS_RELEASED for status in statuses):
            status = STATUS_RELEASED
        elif any(status == STATUS_NEEDS_REVIEW for status in statuses):
            status = STATUS_NEEDS_REVIEW
        elif any(status == STATUS_FAILED for status in statuses):
            status = STATUS_FAILED
        elif any(status == STATUS_PROCESSING for status in statuses):
            status = STATUS_PROCESSING
        else:
            status = statuses[0] if statuses else STATUS_QUEUED
        reason = next((_run_outcome_reason(run) for run in reversed(run_list) if _run_outcome_reason(run)), "")
        total = sum((_dec(run.total_amount) for run in run_list), Decimal("0.00"))
        roles = sorted(
            {
                role
                for run in run_list
                for role in (run.recipient_role_snapshot or "").split(",")
                if role
            }
        )
        payout_ids = sorted(
            P.objects.filter(payout_run__in=[run.id for run in run_list]).values_list("id", flat=True)
        )
        outcomes.append(
            _group_outcome(
                recipient=recipient,
                roles=roles,
                total=total,
                status=status,
                reason=reason,
                blockers=[],
                runs=run_list,
                payout_ids=payout_ids,
            )
        )
    return {"idempotency_token": token, "outcomes": outcomes, "replayed": True}


def _mark_run_needs_review_locked(
    run: PayoutRun,
    rows: list[P],
    *,
    reason: str,
    detail: str = "",
    source: str,
    payload=None,
    provider_key: str | None = None,
    now,
) -> str:
    if run.status in {STATUS_RELEASED, STATUS_CANCELLED}:
        return "ignored"
    pr = dict(run.provider_response or {})
    pr["error"] = (detail or reason)[:500]
    if provider_key and payload is not None:
        pr[provider_key] = payload
    elif payload is not None:
        pr["last_callback"] = payload
    for row in rows:
        if row.status == P.STATUS_PROCESSING:
            transition(
                row,
                P.STATUS_NEEDS_REVIEW,
                source=source,
                reason=reason,
                detail=(detail or None),
                payout_run_id=run.id,
            )
        if row.status in {P.STATUS_PROCESSING, P.STATUS_NEEDS_REVIEW}:
            row.waiting_reason = str(reason)[:64]
            row.waiting_detail = (detail or auto_payouts.WAITING_REASON_TEXT.get(reason, ""))[:1000]
            row.failure_reason = (detail or reason)[:500]
            row.failed_at = row.failed_at or now
            row.payout_run = None
            row.save()
    run.status = STATUS_NEEDS_REVIEW
    run.provider_response = pr
    run.completed_at = now
    run.save()
    return STATUS_NEEDS_REVIEW


def _mark_run_failed_locked(
    run: PayoutRun,
    rows: list[P],
    *,
    reason: str,
    detail: str = "",
    source: str,
    payload=None,
    now,
) -> str:
    if run.status != STATUS_PROCESSING:
        return "ignored"
    pr = dict(run.provider_response or {})
    attempts = int(pr.get("attempts") or 0) + 1
    pr["attempts"] = attempts
    pr["error"] = (detail or reason)[:500]
    if payload is not None:
        pr["rejection"] = payload
    max_attempts = auto_payouts._int_setting("AUTO_PAYOUT_MAX_ATTEMPTS", 3)
    if attempts >= max_attempts:
        run.provider_response = pr
        return _mark_run_needs_review_locked(
            run,
            rows,
            reason=auto_payouts.REVIEW_RETRIES_EXHAUSTED,
            detail=(detail or reason),
            source=source,
            payload=payload,
            provider_key="rejection",
            now=now,
        )
    base = auto_payouts._int_setting("AUTO_PAYOUT_RETRY_BASE_SECONDS", 300)
    for row in rows:
        if row.status == P.STATUS_PROCESSING:
            transition(row, P.STATUS_FAILED, source=source, reason=reason[:500], payout_run_id=run.id)
        if row.status == P.STATUS_FAILED:
            row.failure_reason = reason[:500]
            row.failed_at = now
            attempts_this_round = max(
                (row.attempt_count or 0) - int((row.metadata or {}).get("attempt_base") or 0), 1
            )
            row.next_attempt_at = now + timedelta(seconds=base * (2 ** max(attempts_this_round - 1, 0)))
            row.payout_run = None
            row.save()
    run.status = STATUS_FAILED
    run.provider_response = pr
    run.completed_at = now
    run.save()
    return STATUS_FAILED


def _fail_sent_run(run_id: int, key: str, *, reason: str, payload=None, now) -> str:
    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().filter(pk=run_id).first()
        if run is None or run.idempotency_key != key or run.status != STATUS_PROCESSING:
            return "ignored"
        rows = list(
            P.objects.select_for_update(of=("self",)).filter(payout_run=run).order_by("id")
        )
        return _mark_run_failed_locked(
            run,
            rows,
            reason=reason,
            detail=reason,
            source=SOURCE_AUTO,
            payload=payload,
            now=now,
        )


def _needs_review_sent_run(run_id: int, key: str, *, reason: str, detail: str, now) -> str:
    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().filter(pk=run_id).first()
        if run is None or run.idempotency_key != key or run.status != STATUS_PROCESSING:
            return "ignored"
        rows = list(
            P.objects.select_for_update(of=("self",)).filter(payout_run=run).order_by("id")
        )
        return _mark_run_needs_review_locked(
            run,
            rows,
            reason=reason,
            detail=detail,
            source=SOURCE_AUTO,
            now=now,
        )


def execute_payout_run(
    payout_ids=None,
    job_ids_to_prepare=None,
    idempotency_token=None,
    admin=None,
    *,
    client=None,
    now=None,
    job_ids=None,
) -> dict:
    """Validate, batch and send one B2C per recipient group (cap permitting).

    Cross-worker guard: the same idempotency token cannot execute twice at
    once — an admin double-click, a retried request, or the task worker and
    an admin racing the same token. The second caller gets the stored
    replay when the first run already landed, otherwise an honest
    ``already_running`` answer. (Completed runs stay replayable through
    ``_outcomes_from_existing_runs`` as before.)
    """
    from realtime.locks import acquire_lock, release_lock

    token = str(idempotency_token or "").strip() or uuid.uuid4().hex
    lock_key = f"payout-run:{token}"
    lock_token = acquire_lock(lock_key, timeout=900)
    if lock_token is None:
        replay = _outcomes_from_existing_runs(token)
        if replay is not None:
            return replay
        return {"idempotency_token": token, "outcomes": [], "already_running": True}
    try:
        return _execute_payout_run_locked(
            payout_ids=payout_ids,
            job_ids_to_prepare=job_ids_to_prepare,
            idempotency_token=token,
            admin=admin,
            client=client,
            now=now,
            job_ids=job_ids,
        )
    finally:
        release_lock(lock_key, lock_token)


def _execute_payout_run_locked(
    payout_ids=None,
    job_ids_to_prepare=None,
    idempotency_token=None,
    admin=None,
    *,
    client=None,
    now=None,
    job_ids=None,
) -> dict:
    """Validate, batch and send one B2C per recipient group (cap permitting)."""
    if job_ids_to_prepare is None:
        job_ids_to_prepare = job_ids
    now = now or timezone.now()
    token = str(idempotency_token or "").strip()
    if not token:
        token = uuid.uuid4().hex

    replay = _outcomes_from_existing_runs(token)
    if replay is not None:
        return replay

    explicit_ids = _coerce_ids(payout_ids)
    prepare_ids = sorted(set(_coerce_ids(job_ids_to_prepare)))
    for job_id in prepare_ids:
        try:
            auto_payouts.prepare_job_payouts(job_id)
        except ManagedJob.DoesNotExist:
            continue

    selected_ids = set(explicit_ids)
    if prepare_ids:
        selected_ids.update(
            P.objects.filter(
                managed_job_id__in=prepare_ids,
                payout_run__isnull=True,
            )
            .exclude(status__in=[P.STATUS_RELEASED, P.STATUS_CANCELLED])
            .values_list("id", flat=True)
        )
    if not selected_ids:
        return {"idempotency_token": token, "outcomes": [], "replayed": False}

    prefix = _token_prefix(token)
    group_records: list[dict] = []
    created_runs: list[dict] = []

    with transaction.atomic():
        job_ids = sorted(
            set(P.objects.filter(id__in=selected_ids).values_list("managed_job_id", flat=True))
        )
        jobs = {
            job.id: job
            for job in ManagedJob.objects.select_for_update(of=("self",))
            .filter(id__in=job_ids)
            .order_by("id")
            .select_related(
                "source_quote",
                "source_quote__financial_split",
                "broker",
                "assigned_shop",
                "assigned_shop__owner",
                "client",
            )
        }
        rows = list(
            P.objects.select_for_update(of=("self",))
            .filter(id__in=selected_ids)
            .order_by("id")
            .select_related(
                "managed_job",
                "managed_job__source_quote",
                "managed_job__broker",
                "managed_job__assigned_shop",
                "managed_job__assigned_shop__owner",
                "managed_job__client",
                "recipient",
                "recipient__profile",
                "assignment",
                "payout_run",
            )
        )
        for row in rows:
            locked_job = jobs.get(row.managed_job_id)
            if locked_job is not None:
                row.managed_job = locked_job

        ev_cache: dict = {}
        grouped: OrderedDict[tuple[int | None, str], list[dict]] = OrderedDict()
        for row in rows:
            info = _row_blockers(row, ev_cache=ev_cache, include_caps=True)
            recipient = info["recipient"]
            key = _group_key(recipient, row.currency)
            grouped.setdefault(key, []).append({"row": row, **info})

        sent_today = auto_payouts._sent_today_total(now)
        projected_today = sent_today
        cap_daily = daily_cap()
        cap_txn = per_txn_cap()
        minimum = min_amount()
        sequence = 0

        for key in sorted(grouped.keys(), key=lambda k: ((k[0] is None), k[0] or 0, k[1])):
            infos = grouped[key]
            recipient = infos[0]["recipient"]
            roles = sorted({item["row"].recipient_role for item in infos})
            total = sum((_dec(item["row"].amount) for item in infos), Decimal("0.00"))
            blockers: list[dict] = []
            for item in infos:
                blockers.extend(item["blockers"])
            if total < minimum:
                blockers.append(
                    _blocker(
                        "below_minimum",
                        f"below minimum, rolls over to next run (minimum KSh {minimum})",
                    )
                )
            if projected_today + total > cap_daily:
                blockers.append(
                    _blocker(
                        "daily_cap_reached",
                        f"Group total {total} would exceed the daily cap {cap_daily} "
                        f"(already sent today {projected_today}).",
                    )
                )
            if total != total.to_integral_value():
                blockers.append(_blocker("amount_not_whole_kes"))
            blockers = _dedupe_blockers(blockers)
            record = {
                "recipient": recipient,
                "roles": roles,
                "total": total,
                "blockers": blockers,
                "payout_ids": [item["row"].id for item in infos],
                "runs": [],
            }
            group_records.append(record)
            if blockers:
                continue

            batches = _split_batches([item["row"] for item in infos], cap_txn)
            msisdn = recipient_phone_info(recipient)["msisdn"] if recipient is not None else ""
            for batch_rows in batches:
                sequence += 1
                batch_total = sum((_dec(row.amount) for row in batch_rows), Decimal("0.00"))
                key_str = f"{prefix}{sequence}"
                run = PayoutRun.objects.create(
                    recipient=recipient,
                    recipient_role_snapshot=",".join(
                        sorted({row.recipient_role for row in batch_rows})
                    ),
                    currency=key[1],
                    total_amount=batch_total,
                    status=STATUS_PROCESSING,
                    idempotency_key=key_str,
                    initiated_by=admin,
                    provider_response={
                        "request_token": token,
                        "payout_ids": [row.id for row in batch_rows],
                        "group_payout_ids": record["payout_ids"],
                    },
                )
                for row in batch_rows:
                    row.payout_run = run
                    if recipient is not None:
                        row.recipient = recipient
                    row.disbursement_mode = P.DISBURSEMENT_AUTOMATIC
                    row.idempotency_key = None
                    row.b2c_conversation_id = ""
                    row.failure_reason = ""
                    row.failed_at = None
                    row.waiting_reason = ""
                    row.waiting_detail = ""
                    row.next_attempt_at = None
                    row.sent_at = now
                    row.attempt_count = (row.attempt_count or 0) + 1
                    transition(
                        row,
                        P.STATUS_PROCESSING,
                        source=SOURCE_AUTO,
                        actor=admin,
                        reason="payout_run_request",
                        payout_run_id=run.id,
                        idempotency_key=key_str,
                        amount=str(row.amount),
                        batch_total=str(batch_total),
                        attempt=row.attempt_count,
                    )
                    row.save()
                record["runs"].append(run)
                created_runs.append(
                    {
                        "run_id": run.id,
                        "key": key_str,
                        "msisdn": msisdn,
                        "total": batch_total,
                        "occasion": ",".join(record["roles"])[:100] or "payout",
                    }
                )
            projected_today += total

    # ---- network calls happen outside the transaction / row locks ----
    if created_runs:
        try:
            b2c_client = client if client is not None else get_b2c_client()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Payout run B2C client unavailable")
            for created in created_runs:
                _needs_review_sent_run(
                    created["run_id"],
                    created["key"],
                    reason=auto_payouts.REVIEW_AMBIGUOUS_SEND,
                    detail=f"B2C client unavailable: {exc}",
                    now=now,
                )
        else:
            for created in created_runs:
                try:
                    response = b2c_client.send(
                        msisdn=created["msisdn"],
                        amount=int(created["total"]),
                        originator_conversation_id=created["key"],
                        remarks=f"Printy payout run {created['run_id']}",
                        occasion=created["occasion"],
                    )
                except auto_payouts.B2CNotSent as exc:
                    _fail_sent_run(
                        created["run_id"],
                        created["key"],
                        reason=str(exc),
                        payload=getattr(exc, "payload", None),
                        now=now,
                    )
                except auto_payouts.B2CAmbiguous as exc:
                    _needs_review_sent_run(
                        created["run_id"],
                        created["key"],
                        reason=auto_payouts.REVIEW_AMBIGUOUS_SEND,
                        detail=str(exc),
                        now=now,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Unexpected B2C error for payout run %s", created["run_id"])
                    _needs_review_sent_run(
                        created["run_id"],
                        created["key"],
                        reason=auto_payouts.REVIEW_AMBIGUOUS_SEND,
                        detail=f"unexpected error: {exc}",
                        now=now,
                    )
                else:
                    with transaction.atomic():
                        run = (
                            PayoutRun.objects.select_for_update()
                            .filter(pk=created["run_id"])
                            .first()
                        )
                        if (
                            run is not None
                            and run.idempotency_key == created["key"]
                            and run.status == STATUS_PROCESSING
                        ):
                            pr = dict(run.provider_response or {})
                            pr["request"] = response
                            if response.get("stub"):
                                pr["stub"] = True
                            run.b2c_conversation_id = str(
                                response.get("ConversationID") or ""
                            )[:64]
                            run.provider_response = pr
                            run.save(
                                update_fields=[
                                    "b2c_conversation_id",
                                    "provider_response",
                                    "updated_at",
                                ]
                            )

    outcomes: list[dict] = []
    for record in group_records:
        runs = list(
            PayoutRun.objects.select_related("recipient", "recipient__profile")
            .filter(pk__in=[run.id for run in record["runs"]])
            .order_by("id")
        )
        if record["blockers"]:
            reason = "; ".join(item["detail"] for item in record["blockers"])
            outcomes.append(
                _group_outcome(
                    recipient=record["recipient"],
                    roles=record["roles"],
                    total=record["total"],
                    status="rejected",
                    reason=reason,
                    blockers=record["blockers"],
                    payout_ids=record["payout_ids"],
                )
            )
            continue
        statuses = [run.status for run in runs]
        if runs and all(status == STATUS_RELEASED for status in statuses):
            status = STATUS_RELEASED
        elif any(status == STATUS_NEEDS_REVIEW for status in statuses):
            status = STATUS_NEEDS_REVIEW
        elif any(status == STATUS_FAILED for status in statuses):
            status = STATUS_FAILED
        elif any(status == STATUS_PROCESSING for status in statuses):
            status = STATUS_PROCESSING
        else:
            status = statuses[0] if statuses else STATUS_QUEUED
        reason = next(
            (_run_outcome_reason(run) for run in reversed(runs) if _run_outcome_reason(run)),
            "",
        )
        outcomes.append(
            _group_outcome(
                recipient=record["recipient"],
                roles=record["roles"],
                total=record["total"],
                status=status,
                reason=reason,
                blockers=[],
                runs=runs,
                payout_ids=record["payout_ids"],
            )
        )

    result = {"idempotency_token": token, "outcomes": outcomes, "replayed": False}
    # Persist the response snapshot on the first run so a replay returns the
    # same outcome (including any rejected groups) without sending again.
    if created_runs:
        first_run = PayoutRun.objects.filter(pk=created_runs[0]["run_id"]).first()
        if first_run is not None:
            pr = dict(first_run.provider_response or {})
            pr["execute_outcomes_snapshot"] = {"outcomes": outcomes}
            first_run.provider_response = pr
            first_run.save(update_fields=["provider_response", "updated_at"])
    return result


# ---------------------------------------------------------------------------
# callback handling for runs (called first from auto_payouts.process_b2c_callback)
# ---------------------------------------------------------------------------


def process_payout_run_b2c_callback(
    *,
    payload: dict,
    result: dict,
    kind: str,
    occ: str,
    cid: str,
    now=None,
) -> str | None:
    now = now or timezone.now()
    released_run: PayoutRun | None = None
    job_ids: list[int] = []
    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().filter(idempotency_key=occ).first()
        if run is None:
            return None
        if run.status == STATUS_RELEASED:
            return "duplicate"
        rows = list(
            P.objects.select_for_update(of=("self",)).filter(payout_run=run).order_by("id")
        )
        if run.b2c_conversation_id and cid != run.b2c_conversation_id:
            logger.warning(
                "B2C %s callback ConversationID mismatch for payout run %s ignored",
                kind,
                run.pk,
            )
            if run.status == STATUS_PROCESSING:
                _mark_run_needs_review_locked(
                    run,
                    rows,
                    reason="conversation_id_mismatch",
                    detail=f"Callback ConversationID {cid!r} does not match stored {run.b2c_conversation_id!r}.",
                    source=SOURCE_B2C_CALLBACK,
                    payload=payload,
                    provider_key="last_callback",
                    now=now,
                )
            return "needs_review"
        if run.status not in {STATUS_PROCESSING, STATUS_NEEDS_REVIEW}:
            return "ignored"
        if run.status == STATUS_NEEDS_REVIEW and not rows:
            # Rows are unlinked when a timeout/ambiguous callback parks a run
            # in needs_review; a late verified success may still reconcile
            # them while they are still in needs_review.
            snapshot_ids = (run.provider_response or {}).get("payout_ids") or []
            if snapshot_ids:
                rows = list(
                    P.objects.select_for_update(of=("self",))
                    .filter(
                        id__in=snapshot_ids,
                        status=P.STATUS_NEEDS_REVIEW,
                        payout_run__isnull=True,
                    )
                    .order_by("id")
                )
                for row in rows:
                    row.payout_run = run
                    row.save(update_fields=["payout_run", "updated_at"])
        if kind == "timeout":
            if run.status != STATUS_PROCESSING:
                return "ignored"
            _mark_run_needs_review_locked(
                run,
                rows,
                reason=auto_payouts.REVIEW_QUEUE_TIMEOUT,
                detail=auto_payouts.WAITING_REASON_TEXT.get(auto_payouts.REVIEW_QUEUE_TIMEOUT, ""),
                source=SOURCE_B2C_CALLBACK,
                payload=payload,
                provider_key="timeout",
                now=now,
            )
            return STATUS_NEEDS_REVIEW
        code = str(result.get("ResultCode", "")).strip()
        if code == "0":
            params = auto_payouts._result_parameters(result)
            receipt = str(
                params.get("TransactionReceipt") or result.get("TransactionID") or ""
            ).strip()
            try:
                paid = Decimal(str(params.get("TransactionAmount")))
            except (InvalidOperation, TypeError, ValueError):
                paid = None
            if not receipt or paid is None or _dec(paid) != _dec(run.total_amount):
                logger.error(
                    "B2C success callback for payout run %s rejected: receipt=%r amount=%r expected=%s",
                    run.pk,
                    receipt,
                    params.get("TransactionAmount"),
                    run.total_amount,
                )
                if run.status == STATUS_PROCESSING:
                    _mark_run_needs_review_locked(
                        run,
                        rows,
                        reason="amount_or_receipt_mismatch",
                        detail=(
                            f"B2C result receipt={receipt!r} amount={params.get('TransactionAmount')!r}; "
                            f"expected {run.total_amount}."
                        ),
                        source=SOURCE_B2C_CALLBACK,
                        payload=payload,
                        provider_key="last_callback",
                        now=now,
                    )
                return STATUS_NEEDS_REVIEW

            for row in rows:
                if row.status in {P.STATUS_PROCESSING, P.STATUS_NEEDS_REVIEW}:
                    transition(
                        row,
                        P.STATUS_RELEASED,
                        source=SOURCE_B2C_CALLBACK,
                        reason="b2c_success",
                        receipt=receipt,
                        amount=str(row.amount),
                        batch_total=str(run.total_amount),
                        conversation_id=cid or None,
                        payout_run_id=run.id,
                    )
                if row.status in {P.STATUS_RELEASED, P.STATUS_PROCESSING, P.STATUS_NEEDS_REVIEW}:
                    row.payout_run = run
                    row.b2c_transaction_id = receipt[:64]
                    row.transfer_reference = receipt[:100]
                    row.release_reference = row.release_reference or f"B2C-{receipt}"[:100]
                    row.released_at = now
                    row.disbursement_mode = P.DISBURSEMENT_AUTOMATIC
                    row.waiting_reason = ""
                    row.waiting_detail = ""
                    row.failure_reason = ""
                    row.failed_at = None
                    row.provider_response = {
                        **(row.provider_response or {}),
                        "result": payload,
                        "payout_run_id": run.id,
                    }
                    row.save()
            pr = dict(run.provider_response or {})
            pr["result"] = payload
            pr["receipt"] = receipt
            run.status = STATUS_RELEASED
            run.receipt = receipt[:64]
            run.b2c_conversation_id = run.b2c_conversation_id or cid[:64]
            run.provider_response = pr
            run.completed_at = now
            run.save()
            released_run = run
            job_ids = sorted({row.managed_job_id for row in rows})
        else:
            if run.status != STATUS_PROCESSING:
                return "ignored"
            reason = f"b2c_result_{code}: {result.get('ResultDesc') or ''}"[:500]
            outcome = _mark_run_failed_locked(
                run,
                rows,
                reason=reason,
                detail=reason,
                source=SOURCE_B2C_CALLBACK,
                payload=payload,
                now=now,
            )
            return outcome

    if released_run is not None:
        for job_id in job_ids:
            auto_payouts._maybe_mark_job_released(job_id, now=now)
        _notify_run_released(released_run)
        return STATUS_RELEASED
    return "ignored"


# ---------------------------------------------------------------------------
# mark paid externally
# ---------------------------------------------------------------------------


def mark_paid_externally(payout_ids, reference, admin, *, now=None) -> dict:
    reference = str(reference or "").strip()
    if not reference:
        raise PayoutRunError("A transfer reference is required.", code="reference_required")
    ids = sorted(set(_coerce_ids(payout_ids)))
    if not ids:
        raise PayoutRunError("Select at least one payout.", code="payout_ids_required")
    now = now or timezone.now()
    marked: list[dict] = []
    released_jobs: list[int] = []
    with transaction.atomic():
        job_ids = sorted(set(P.objects.filter(id__in=ids).values_list("managed_job_id", flat=True)))
        jobs = {
            job.id: job
            for job in ManagedJob.objects.select_for_update(of=("self",))
            .filter(id__in=job_ids)
            .order_by("id")
        }
        rows = list(
            P.objects.select_for_update(of=("self",))
            .filter(id__in=ids)
            .order_by("id")
            .select_related("managed_job", "recipient", "payout_run")
        )
        found_ids = {row.id for row in rows}
        missing = sorted(set(ids) - found_ids)
        if missing:
            raise PayoutRunError(
                f"Payout(s) not found: {', '.join(str(value) for value in missing)}.",
                code="payout_not_found",
            )
        blockers: list[str] = []
        for row in rows:
            if row.status == P.STATUS_PROCESSING:
                blockers.append(f"Payout #{row.id} is processing through B2C.")
            elif row.status == P.STATUS_NEEDS_REVIEW:
                blockers.append(f"Payout #{row.id} needs admin review.")
            elif row.status == P.STATUS_CANCELLED:
                blockers.append(f"Payout #{row.id} was cancelled.")
            elif row.status == P.STATUS_RELEASED:
                blockers.append(f"Payout #{row.id} is already released.")
            elif row.payout_run_id:
                blockers.append(f"Payout #{row.id} is already in payout run #{row.payout_run_id}.")
        if blockers:
            raise PayoutRunError("; ".join(blockers), code="payout_not_releasable")
        for row in rows:
            previous = row.status
            transition(
                row,
                P.STATUS_RELEASED,
                source=SOURCE_MANUAL,
                actor=admin,
                reason=f"marked paid externally: {reference}"[:500],
                amount=str(row.amount),
                reference=reference,
                previous=previous,
            )
            row.disbursement_mode = P.DISBURSEMENT_MANUAL
            row.transfer_reference = reference[:100]
            row.release_reference = row.release_reference or f"EXTERNAL-{reference}"[:100]
            row.released_at = row.released_at or now
            row.released_by = admin
            row.failure_reason = ""
            row.failed_at = None
            row.waiting_reason = ""
            row.waiting_detail = ""
            row.next_attempt_at = None
            row.save()
            try:
                from api.admin_audit import record_admin_audit

                record_admin_audit(
                    user=admin,
                    obj=row,
                    action="payout_mark_paid_external",
                    reason=reference,
                    metadata={
                        "payout_id": row.id,
                        "job_id": row.managed_job_id,
                        "reference": reference,
                        "amount": str(row.amount),
                        "previous_status": previous,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Admin audit write failed for external payout %s: %s", row.id, exc)
            marked.append(
                {
                    "id": row.id,
                    "payout_id": row.id,
                    "job_id": row.managed_job_id,
                    "job_reference": getattr(row.managed_job, "managed_reference", "") or "",
                    "recipient_role": row.recipient_role,
                    "role": row.recipient_role,
                    "recipient_id": row.recipient_id,
                    "amount": _amount_str(row.amount),
                    "status": row.status,
                    "transfer_reference": row.transfer_reference,
                    "released_at": row.released_at.isoformat() if row.released_at else None,
                    "payout_run_id": row.payout_run_id,
                }
            )

        affected_jobs = sorted({row.managed_job_id for row in rows})
        for job_id in affected_jobs:
            job = jobs.get(job_id) or ManagedJob.objects.get(pk=job_id)
            if all_expected_payouts_released(job):
                if str(job.payment_status) != ManagedJobPaymentStatus.RELEASED:
                    job.payment_status = ManagedJobPaymentStatus.RELEASED
                    job.save(update_fields=["payment_status", "updated_at"])
                    released_jobs.append(job.id)
                job_rows = list(P.objects.filter(managed_job=job))
                record_job_status_event(
                    managed_job=job,
                    event_type=EVENT_PAYOUT_RELEASED,
                    actor=admin,
                    summary="Manual payout marked paid externally.",
                    metadata={
                        "payout_ids": [row.id for row in job_rows],
                        "recipient_roles": sorted({row.recipient_role for row in job_rows}),
                        "release_mode": "manual_external",
                        "transfer_reference": reference,
                    },
                )
                try:
                    from api.admin_audit import record_admin_audit

                    record_admin_audit(
                        user=admin,
                        obj=job,
                        action="payout_mark_paid_external",
                        reason=reference,
                        metadata={
                            "job_id": job.id,
                            "payout_ids": [row.id for row in job_rows],
                            "reference": reference,
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Admin audit write failed for external job %s: %s", job.id, exc)
    return {
        "count": len(marked),
        "marked": len(marked),
        "reference": reference,
        "results": marked,
        "payouts": marked,
        "jobs_released": released_jobs,
    }


# ---------------------------------------------------------------------------
# run detail / notification
# ---------------------------------------------------------------------------


def serialize_payout_run(run: PayoutRun) -> dict:
    rp = _recipient_payload(run.recipient)
    rows = list(
        run.payouts.select_related("managed_job", "recipient", "recipient__profile").order_by("id")
    )
    return {
        "id": run.id,
        "run_id": run.id,
        "status": run.status,
        "recipient_id": run.recipient_id,
        "recipient_name": rp["name"],
        "recipient_phone": rp["phone_masked"],
        "phone_status": rp["phone_status"],
        "recipient": rp,
        "recipient_role_snapshot": run.recipient_role_snapshot,
        "roles": [role for role in (run.recipient_role_snapshot or "").split(",") if role],
        "currency": run.currency,
        "total_amount": _amount_str(run.total_amount),
        "receipt": run.receipt or "",
        "b2c_conversation_id": run.b2c_conversation_id or "",
        "idempotency_key": run.idempotency_key,
        "provider_response": run.provider_response or {},
        "initiated_by": {
            "id": run.initiated_by_id,
            "name": (
                getattr(run.initiated_by, "name", "") or getattr(run.initiated_by, "email", "")
                if run.initiated_by_id
                else ""
            ),
        }
        if run.initiated_by_id
        else None,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "payouts": [
            {
                "id": row.id,
                "payout_id": row.id,
                "job_id": row.managed_job_id,
                "job_code": getattr(row.managed_job, "managed_reference", "") or f"MJ-{row.managed_job_id}",
                "role": row.recipient_role,
                "recipient_role": row.recipient_role,
                "name": getattr(row.recipient, "name", "") if row.recipient_id else "",
                "amount": _amount_str(row.amount),
                "status": row.status,
                "run_id": row.payout_run_id,
                "receipt": row.b2c_transaction_id
                or (run.receipt if run.status == STATUS_RELEASED else "")
                or "",
            }
            for row in rows
        ],
    }


def _notify_run_released(run: PayoutRun) -> None:
    """Informational in-app notice per released run. Never breaks the payout."""
    try:
        recipient = run.recipient
        if recipient is None:
            return
        amount = _dec(run.total_amount)
        display = (
            f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
        )
        message = f"Payout of KSh {display} sent"
        roles = [role for role in (run.recipient_role_snapshot or "").split(",") if role]
        role = "manager" if "manager" in roles else ("printer" if "shop" in roles else None)
        notify_fn = (
            notify
            if notify is not _ORIGINAL_NOTIFY
            else getattr(notification_services, "notify", notify)
        )
        with transaction.atomic():
            notify_fn(
                recipient=recipient,
                notification_type=Notification.JOB_STATUS_UPDATED,
                message=message,
                object_type="payout_run",
                object_id=run.id,
                actor=run.initiated_by,
                template_key="payout_run_released",
                params={
                    "amount": str(amount),
                    "currency": run.currency or "KES",
                    "run_id": run.id,
                },
                priority=Notification.PRIORITY_INFORMATIONAL,
                idempotency_key=f"payout_run_released:payout_run:{run.id}:{recipient.id}",
                role=role,
                send_email_notification=False,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Payout run %s recipient notification failed: %s", getattr(run, "id", None), exc)


__all__ = [
    "PayoutRunError",
    "build_payout_run_preview",
    "execute_payout_run",
    "process_payout_run_b2c_callback",
    "mark_paid_externally",
    "serialize_payout_run",
    "custody_release_blockers",
    "recipient_phone_info",
    "payout_run_mode",
    "fee_estimate_configured",
    "min_amount",
    "per_txn_cap",
    "daily_cap",
]
