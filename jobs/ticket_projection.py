"""One server-computed "ticket" projection for jobs and quote requests.

P10 (C04): every endpoint that describes a job or quote request returns the same
``ticket`` shape, built by this module. The UI never computes ownership, stage or
progress. Existing response fields remain; callers ADD ``ticket``.

Rules:
- Exactly five customer-facing stages everywhere (quote, payment, artwork,
  production, delivery). The internal workflow still tracks seven steps;
  finishing and QC roll into Production and are exposed as Production
  overlays, never as customer stages.
- Timestamps are real or null. No invented timestamps.
- Progress is server-computed. D10 default (approved): promised clock starts when
  payment is confirmed AND artwork is approved. Before start, mode="stage".
  While buyer owns the next move, overdue accrual is paused (waiting_since set).
- Role masking is unchanged (buyers never see printer identity/cost/margin).
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
from typing import Any

from django.utils import timezone

from jobs.action_resolver import resolve_next_step
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.quote_next_step import resolve_quote_next_step
from jobs.workflow_projection import (
    WORKFLOW_STAGE_KEYS,
    WORKFLOW_STAGE_LABELS,
    _artwork_satisfied,
    _current_stage_key as _workflow_current_stage_key,
    _payment_done,
    _printer_stage,
    _text,
)

# D10 default (approved): clock starts when payment confirmed AND artwork approved.
CLOCK_START_RULE = "paid_and_artwork_approved"  # D10

PAID_PAYMENT_STATUSES = frozenset(
    {
        ManagedJobPaymentStatus.CONFIRMED,
        ManagedJobPaymentStatus.RELEASE_READY,
        ManagedJobPaymentStatus.PAYOUT_ON_HOLD,
        ManagedJobPaymentStatus.RELEASED,
    }
)

# Map 7-stage keys to legacy 5-stage event keys so we can read real event timestamps.
STAGE_EVENT_KEYS: dict[str, tuple[str, ...]] = {
    "quote": ("quote_accepted", "quote"),
    "artwork": ("artwork_approval", "artwork"),
    "payment": ("payment",),
    "production": ("production",),
    "finishing": ("finishing", "production"),
    "qc": ("qc", "quality_check"),
    "delivery": ("delivery",),
}

# Customer-facing stage model (Job Ticket): exactly five stages. The internal
# 7-stage workflow (quote, artwork, payment, production, finishing, qc,
# delivery) is collapsed at emission; evidence always wins over position
# (payment/artwork can complete out of order, see _stage_states).
CUSTOMER_STAGE_KEYS: tuple[str, ...] = ("quote", "payment", "artwork", "production", "delivery")
LEGACY_STAGE_TO_CUSTOMER: dict[str, str] = {
    "quote": "quote",
    "artwork": "artwork",
    "payment": "payment",
    "production": "production",
    "finishing": "production",
    "qc": "production",
    "delivery": "delivery",
}
CUSTOMER_STAGE_MEMBERS: dict[str, tuple[str, ...]] = {
    "quote": ("quote",),
    "payment": ("payment",),
    "artwork": ("artwork",),
    "production": ("production", "finishing", "qc"),
    "delivery": ("delivery",),
}

DONE_STATUSES = {
    "completed": "done",
    "done": "done",
    "current": "current",
    "in_progress": "current",
    "overdue": "current",
    "pending": "upcoming",
    "upcoming": "upcoming",
}


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, dt_timezone.utc)
        return value.astimezone(dt_timezone.utc).isoformat()
    return str(value)


def _dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return timezone.make_aware(value, dt_timezone.utc)
        return value.astimezone(dt_timezone.utc)
    return None


def _seconds(a: datetime | None, b: datetime | None) -> int | None:
    if a is None or b is None:
        return None
    delta = int((b - a).total_seconds())
    return max(delta, 0)


def _safe_role_label(role: str | None) -> str:
    role = (role or "").strip().lower()
    if role in ("buyer", "client", "customer"):
        return "buyer"
    if role in ("manager", "partner", "broker", "printy"):
        return "manager"
    if role in ("printer", "shop", "production", "printshop"):
        return "printer"
    if role in ("admin", "ops", "super_admin"):
        return "admin"
    if role in ("public", "anonymous", ""):
        return "public"
    if role in ("none", "nobody", "system"):
        return "none"
    return "public"


def _is_buyer_owner(owner_role: str | None, next_step: dict | None = None) -> bool:
    role = _safe_role_label(owner_role)
    if role == "buyer":
        return True
    if next_step and _safe_role_label(next_step.get("owner_role")) == "buyer":
        return True
    return False


def _event_map(events: list[Any] | None) -> dict[str, dict[str, datetime]]:
    """Return {stage_key: {'entered_at': dt, 'exited_at': dt}} from real events."""
    out: dict[str, dict[str, datetime]] = {}
    for event in events or []:
        stage = str(getattr(event, "stage", "") or "").strip()
        name = str(getattr(event, "event", "") or "").strip()
        occurred = _dt(getattr(event, "occurred_at", None))
        if not stage or occurred is None:
            continue
        bucket = out.setdefault(stage, {})
        if name in {"stage_started"}:
            existing = bucket.get("entered_at")
            if existing is None or occurred < existing:
                bucket["entered_at"] = occurred
        if name in {"stage_completed", "handoff"}:
            existing = bucket.get("exited_at")
            if existing is None or occurred > existing:
                bucket["exited_at"] = occurred
    return out


def _first_event_dt(event_map: dict[str, dict[str, datetime]], keys: tuple[str, ...], which: str) -> datetime | None:
    for key in keys:
        val = event_map.get(key, {}).get(which)
        if val is not None:
            return val
    return None


def _artwork_approved_at(job: Any, events: list[Any] | None) -> datetime | None:
    # Real timestamp only: look for explicit artwork approval events.
    for event in events or []:
        name = str(getattr(event, "event", "") or "")
        stage = str(getattr(event, "stage", "") or "")
        occurred = _dt(getattr(event, "occurred_at", None))
        if occurred is None:
            continue
        if name in {"artwork_approved", "handoff"} and stage in {"artwork_approval", "artwork"}:
            return occurred
    # Workflow metadata may carry a real timestamp (best-effort, only if present).
    meta = getattr(job, "workflow_metadata", None)
    if isinstance(meta, dict):
        aw = meta.get("artwork_workflow")
        if isinstance(aw, dict):
            for key in ("approved_at", "manager_approved_at", "reviewed_at"):
                raw = aw.get(key)
                if raw:
                    try:
                        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                        return _dt(dt)
                    except Exception:
                        pass
    return None


def _quote_request_for_job(job: Any):
    return getattr(job, "source_quote_request", None)


def _printer_progress_for(job: Any) -> dict[str, Any]:
    """The printer's own event-derived progress, once per ticket build."""
    if job is None:
        return {}
    try:
        from jobs.printer_workflow import build_printer_progress

        assignment = (
            job.assignments.filter(reassigned_from__isnull=True)
            .exclude(status__in=["rejected", "cancelled"])
            .order_by("-id")
            .first()
        )
        if assignment is None:
            return {}
        return build_printer_progress(assignment)
    except Exception:  # pragma: no cover - projection must never crash a read
        return {}


def _printer_stage_time(progress: dict[str, Any], key: str, field: str) -> datetime | None:
    for stage in progress.get("stages") or []:
        if str(stage.get("key") or "") == key:
            return _dt(stage.get(field))
    return None


def _first_printer_stage_time(progress: dict[str, Any], prefix: str, field: str) -> datetime | None:
    values = [
        _dt(stage.get(field))
        for stage in progress.get("stages") or []
        if str(stage.get("key") or "").startswith(prefix)
    ]
    real = [value for value in values if value is not None]
    return min(real) if real else None



def _job_for_request(quote_request: Any):
    if quote_request is None:
        return None
    try:
        cache = getattr(quote_request, "_prefetched_objects_cache", {}) or {}
        if "managed_jobs" in cache:
            jobs = list(quote_request.managed_jobs.all())
            if not jobs:
                return None
            return sorted(jobs, key=lambda j: getattr(j, "id", 0) or 0, reverse=True)[0]
        return quote_request.managed_jobs.order_by("-id").first()
    except Exception:
        return None


def _clock_started_at(job: Any, events: list[Any] | None) -> datetime | None:
    """D10: start when payment confirmed AND artwork approved. Real timestamp or null.

    We only return a real start timestamp when it can be proven from real
    timestamps. If the start moment cannot be proven, return None so the ticket
    falls back to stage-based progress (no invented timestamps).
    """
    payment_confirmed_at = _dt(getattr(job, "payment_confirmed_at", None))
    if payment_confirmed_at is None:
        return None

    artwork_at = _artwork_approved_at(job, events)
    artwork_required = bool(getattr(job, "artwork_required", False))
    artwork_satisfied = _artwork_satisfied(job)

    # Case 1: explicit real artwork approval timestamp exists.
    # D10: start is the later of payment confirmation and artwork approval.
    if artwork_at is not None and (artwork_required or artwork_satisfied):
        return max(payment_confirmed_at, artwork_at)

    # Case 2: no artwork required. The artwork gate is vacuously satisfied, so
    # the D10 start is payment confirmation (a real timestamp).
    if not artwork_required and not artwork_satisfied:
        # No artwork file/claim to approve; gate does not apply.
        return payment_confirmed_at
    if not artwork_required and artwork_satisfied:
        # Artwork not required but an approval exists/satisfied; still start at
        # payment confirmation unless a real approval timestamp says later.
        return payment_confirmed_at

    # Case 3: artwork required and satisfied, but no real approval timestamp.
    # We cannot prove whether approval happened before or after payment, so we
    # cannot compute the exact D10 start moment without guessing. Return None.
    # (Stage-based progress is used instead.)
    return None


def _derive_stage_timestamps(
    *,
    stage_key: str,
    stage_state: str,
    job: Any,
    quote_request: Any,
    event_map: dict[str, dict[str, datetime]],
    now: datetime,
    printer_progress: dict[str, Any] | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Return real (entered_at, exited_at) or (None, None). Never invented."""
    status = _text(getattr(job, "status", "")) if job is not None else ""
    qr = quote_request
    quote = getattr(job, "source_quote", None) if job is not None else None

    # Event-sourced timestamps first (real).
    ev_keys = STAGE_EVENT_KEYS.get(stage_key, (stage_key,))
    entered_at = _first_event_dt(event_map, ev_keys, "entered_at")
    exited_at = _first_event_dt(event_map, ev_keys, "exited_at")

    accepted_at = _dt(getattr(job, "accepted_at", None)) if job is not None else None
    if accepted_at is None and quote is not None:
        accepted_at = _dt(getattr(quote, "accepted_at", None))
    if accepted_at is None and qr is not None:
        # QuoteRequest may not have accepted_at; keep null.
        accepted_at = None
    payment_confirmed_at = _dt(getattr(job, "payment_confirmed_at", None)) if job is not None else None
    production_started_at = _dt(getattr(job, "production_started_at", None)) if job is not None else None
    dispatched_at = _dt(getattr(job, "dispatched_at", None)) if job is not None else None
    ready_at = _dt(getattr(job, "ready_at", None)) if job is not None else None
    delivered_at = _dt(getattr(job, "delivered_at", None)) if job is not None else None
    completed_at = _dt(getattr(job, "completed_at", None)) if job is not None else None
    created_at = _dt(getattr(qr, "created_at", None)) if qr is not None else None
    if created_at is None and job is not None:
        created_at = _dt(getattr(job, "created_at", None))

    if stage_key == "quote":
        if entered_at is None:
            if quote is not None and _dt(getattr(quote, "sent_at", None)):
                entered_at = _dt(getattr(quote, "sent_at", None))
            elif created_at is not None:
                entered_at = created_at
        if exited_at is None:
            exited_at = accepted_at
    elif stage_key == "artwork":
        if entered_at is None:
            entered_at = accepted_at
        if exited_at is None:
            exited_at = _artwork_approved_at(job, None)  # metadata only; no events list here
    elif stage_key == "payment":
        if entered_at is None:
            entered_at = accepted_at
        if exited_at is None:
            exited_at = payment_confirmed_at
    elif stage_key == "production":
        if entered_at is None:
            entered_at = payment_confirmed_at or production_started_at or dispatched_at
            if entered_at is None:
                entered_at = _printer_stage_time(printer_progress or {}, "printing", "started_at")
        if exited_at is None:
            exited_at = _first_printer_stage_time(printer_progress or {}, "finishing:", "started_at")
            if exited_at is None:
                exited_at = _printer_stage_time(printer_progress or {}, "quality_check", "started_at")
    elif stage_key == "finishing":
        if entered_at is None:
            entered_at = _first_printer_stage_time(printer_progress or {}, "finishing:", "started_at")
        if exited_at is None:
            exited_at = _printer_stage_time(printer_progress or {}, "quality_check", "started_at")
    elif stage_key == "qc":
        if entered_at is None:
            entered_at = _printer_stage_time(printer_progress or {}, "quality_check", "started_at")
        if exited_at is None:
            exited_at = _printer_stage_time(printer_progress or {}, "ready_for_dispatch", "started_at") or ready_at
    elif stage_key == "delivery":
        if entered_at is None:
            entered_at = (
                _dt(getattr(job, "physical_dispatched_at", None)) if job is not None else None
            ) or (
                _printer_stage_time(printer_progress or {}, "ready_for_dispatch", "started_at")
                or ready_at
                or dispatched_at
            )
        if exited_at is None:
            exited_at = delivered_at or (completed_at if status == ManagedJobStatus.COMPLETED else None)

    # Never return impossible ordering; keep real values but don't fabricate.
    if entered_at is not None and exited_at is not None and exited_at < entered_at:
        # Keep both real values? They are real but inconsistent; prefer nulling exit.
        exited_at = None
    return entered_at, exited_at

def _waiting_since(job: Any, next_step: dict | None, now: datetime) -> datetime | None:
    """Best real timestamp for when the current owner started waiting. No invention."""
    if job is None:
        return None
    # Prefer latest job event / state transition timestamp.
    try:
        events = job.job_events.all().order_by("-occurred_at")
        latest = events.first()
        if latest is not None:
            dt = _dt(getattr(latest, "occurred_at", None))
            if dt is not None:
                return dt
    except Exception:
        pass
    # Fallback to real status timestamps.
    for attr in ("updated_at", "ready_at", "production_started_at", "dispatched_at", "payment_confirmed_at", "accepted_at", "created_at"):
        dt = _dt(getattr(job, attr, None))
        if dt is not None:
            return dt
    return None


def _owner_for_viewer(raw_owner: str, viewer_role: str) -> str:
    owner = _safe_role_label(raw_owner)
    viewer = _safe_role_label(viewer_role)
    if viewer in {"buyer", "public"}:
        # Buyer/public never see printer identity as owner (law 31 / existing behavior).
        if owner == "printer":
            return "manager"
        return owner
    return owner


def _label_for_owner(role: str, *, is_mine: bool) -> str:
    if is_mine:
        return "You"
    return {
        "buyer": "Buyer",
        "manager": "Manager",
        "printer": "Printer",
        "none": "No one",
    }.get(role, role.title() or "No one")


def _next_action_for_ticket(next_step: dict | None, *, viewer_role: str, job: Any, quote_request: Any) -> dict[str, Any]:
    step = next_step or {}
    action = step.get("next_action") or {}
    label = str(action.get("label") or step.get("waiting_label") or "No action needed")
    target = action.get("target")
    if not isinstance(target, str):
        target = None
    # Public/signed-out track must not expose internal targets.
    if _safe_role_label(viewer_role) in {"public"}:
        target = None
    return {
        "label": label,
        "target": target,
        "code": str(action.get("key") or "none"),
        "key": str(action.get("key") or "none"),
        "actor": str(step.get("owner_role") or "none"),
    }


def _resolve_due_at(job: Any, quote_request: Any) -> datetime | None:
    if job is not None:
        due = _dt(getattr(job, "due_date", None))
        if due is not None:
            return due
        qr = _quote_request_for_job(job)
        if qr is not None:
            return _dt(getattr(qr, "due_date", None))
    if quote_request is not None:
        return _dt(getattr(quote_request, "due_date", None))
    return None


def _stage_states(
    *,
    job: Any,
    quote_request: Any,
    status: str,
    current_key: str,
    artwork_satisfied: bool,
    payment_done: bool,
    printer_stage: str,
) -> dict[str, str]:
    """Compute truthful per-stage state (done/current/upcoming).

    Position is the default, but artwork/payment can be out of order (payment
    confirmed before artwork approved). Truth wins over position.
    """
    keys = list(WORKFLOW_STAGE_KEYS)
    if current_key not in keys:
        current_key = "quote"
    is_completed = status == ManagedJobStatus.COMPLETED
    is_cancelled = status == ManagedJobStatus.CANCELLED
    is_disputed = status == ManagedJobStatus.DISPUTED
    is_terminal = is_completed or is_cancelled or is_disputed

    quote = getattr(job, "source_quote", None) if job is not None else None
    accepted_at = _dt(getattr(job, "accepted_at", None)) if job is not None else None
    if accepted_at is None and quote is not None:
        accepted_at = _dt(getattr(quote, "accepted_at", None))
    qr_status = _text(getattr(quote_request, "status", "")) if quote_request is not None else ""

    # Evidence-based done flags.
    done_map: dict[str, bool] = {}
    done_map["quote"] = bool(accepted_at) or status not in {
        ManagedJobStatus.DRAFT, ManagedJobStatus.QUOTED, ""
    } or qr_status in {"accepted", "closed", "completed"}
    # Artwork is "done" when satisfied, or when not required and we've moved past it.
    artwork_required = bool(getattr(job, "artwork_required", False)) if job is not None else False
    done_map["artwork"] = bool(artwork_satisfied) or (
        (not artwork_required) and status in {
            ManagedJobStatus.PAYMENT_CONFIRMED, ManagedJobStatus.ASSIGNED,
            ManagedJobStatus.IN_PRODUCTION, ManagedJobStatus.FINISHING,
            ManagedJobStatus.READY, ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED,
        }
    )
    done_map["payment"] = bool(payment_done)

    # Production/finishing/qc/delivery from status/printer stage.
    post_production = status in {
        ManagedJobStatus.FINISHING, ManagedJobStatus.READY, ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED,
    }
    post_finishing = status in {ManagedJobStatus.READY, ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED}
    post_qc = status in {ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED} or (
        status == ManagedJobStatus.READY
    )
    delivered_or_done = status in {ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED}
    # Printer stage refines mid-production states.
    ps = _text(printer_stage)
    done_map["production"] = post_production or ps in {"finishing", "quality_check", "ready_for_dispatch"}
    done_map["finishing"] = post_finishing or ps in {"quality_check", "ready_for_dispatch"}
    done_map["qc"] = delivered_or_done or (status == ManagedJobStatus.READY) or ps in {"ready_for_dispatch"}
    done_map["delivery"] = delivered_or_done

    if is_completed:
        return {k: "done" for k in keys}

    # For cancelled/disputed, preserve done-where-true, mark current_key as current, rest upcoming.
    if is_cancelled or is_disputed:
        out: dict[str, str] = {}
        cur_idx = keys.index(current_key)
        for k in keys:
            if done_map.get(k):
                out[k] = "done"
            elif k == current_key:
                out[k] = "current"
            elif keys.index(k) < cur_idx:
                # before current but not evidenced done - still mark done to avoid regression
                out[k] = "done"
            else:
                out[k] = "upcoming"
        # ensure current_key not marked done if it's the terminal point
        out[current_key] = "current"
        return out

    # Normal case: current is the first not-done stage in order, except we must
    # respect post-production status-driven current_key for production+ stages.
    # Also handle artwork/payment out-of-order: both can be done independently.
    out = {}
    # Determine the first not-done stage by position.
    first_not_done = None
    for k in keys:
        if not done_map.get(k):
            first_not_done = k
            break

    # If everything before production is done, trust the status-driven current_key
    # for production/finishing/qc/delivery.
    pre_production_done = done_map.get("quote") and done_map.get("artwork") and done_map.get("payment")
    if pre_production_done:
        effective_current = current_key if keys.index(current_key) >= keys.index("production") else "production"
    else:
        # Pick the earliest not-done among pre-production stages as current.
        # If a later pre-production stage is done but an earlier one isn't (out of order),
        # the earlier not-done is current.
        for k in ("quote", "artwork", "payment"):
            if not done_map.get(k):
                effective_current = k
                break
        else:
            effective_current = current_key

    # Special case: payment done but artwork not done while status is PAYMENT_CONFIRMED/ASSIGNED.
    # effective_current will be "artwork" (correct). payment stays done.

    for k in keys:
        if done_map.get(k) and k != effective_current:
            out[k] = "done"
        elif k == effective_current:
            # If it's actually done (shouldn't happen) mark done.
            out[k] = "done" if done_map.get(k) and is_completed else "current"
        else:
            # after current in normal flow
            if keys.index(k) < keys.index(effective_current):
                out[k] = "done" if done_map.get(k) else "current"
            else:
                out[k] = "upcoming"
    # Ensure no stage after a current upcoming is marked done except out-of-order payment/artwork.
    # (payment done before artwork is handled by done_map.)
    return out


def _progress(
    *,
    stages: list[dict[str, Any]],
    current_key: str,
    started_at: datetime | None,
    due_at: datetime | None,
    now: datetime,
    is_completed: bool,
    buyer_owns_move: bool,
) -> dict[str, Any]:
    keys = list(WORKFLOW_STAGE_KEYS)
    cur_idx = keys.index(current_key) if current_key in keys else 0
    stage_percent = int(round(((cur_idx) / max(len(keys) - 1, 1)) * 100))

    if is_completed:
        return {
            "mode": "time" if (started_at is not None and due_at is not None) else "stage",
            "percent": 100,
            "elapsed_seconds": _seconds(started_at, due_at) if (started_at and due_at) else None,
            "remaining_seconds": 0,
            "overdue_seconds": _seconds(due_at, now) if (due_at and now > due_at) else 0,
            "paused": False,
        }

    if started_at is not None and due_at is not None and due_at > started_at:
        total = (due_at - started_at).total_seconds()
        elapsed = (now - started_at).total_seconds()
        percent = int(round(max(0.0, min(elapsed / total, 1.0)) * 100))
        remaining_seconds = int((due_at - now).total_seconds())
        overdue_seconds = int((now - due_at).total_seconds()) if now > due_at else 0
        # D10: while buyer owns the next move, do not accrue overdue blame.
        if buyer_owns_move and overdue_seconds > 0:
            overdue_seconds = 0
            remaining_seconds = max(remaining_seconds, 0)
        return {
            "mode": "time",
            "percent": min(max(percent, 0), 100),
            "elapsed_seconds": max(int(elapsed), 0),
            "remaining_seconds": max(remaining_seconds, 0),
            "overdue_seconds": max(overdue_seconds, 0),
            "paused": bool(buyer_owns_move),
        }

    # No confirmed start+due: stage-based progress.
    # Count done stages + current as partial.
    done_count = sum(1 for s in stages if s["state"] == "done")
    current_bonus = 0.5 if any(s["state"] == "current" for s in stages) else 0.0
    percent = int(round(((done_count + current_bonus) / max(len(stages), 1)) * 100))
    percent = min(max(percent, stage_percent), 100)
    return {
        "mode": "stage",
        "percent": percent,
        "elapsed_seconds": None,
        "remaining_seconds": None,
        "overdue_seconds": 0,
        "paused": bool(buyer_owns_move),
    }


def _customer_stage_state(member_states: list[str]) -> str:
    """Collapse member states truthfully: done only when every member is done."""
    if member_states and all(state == "done" for state in member_states):
        return "done"
    if any(state == "current" for state in member_states):
        return "current"
    if any(state == "done" for state in member_states):
        return "current"
    return "upcoming"


def _collapse_customer_stages(stages: list[dict[str, Any]] | None):
    """Map internal 7-stage dicts to the customer five plus Production overlays."""
    by_key = {str(stage.get("key")): stage for stage in (stages or [])}
    customer: list[dict[str, Any]] = []
    for key in CUSTOMER_STAGE_KEYS:
        members = [by_key[name] for name in CUSTOMER_STAGE_MEMBERS[key] if name in by_key]
        if not members:
            continue
        state = _customer_stage_state(
            [str(member.get("state") or "upcoming") for member in members]
        )
        entered_values = sorted(
            str(member["entered_at"]) for member in members if member.get("entered_at")
        )
        exited_values = sorted(
            str(member["exited_at"]) for member in members if member.get("exited_at")
        )
        entered_at = entered_values[0] if entered_values else None
        exited_at = exited_values[-1] if (exited_values and state == "done") else None
        customer.append(
            {
                "key": key,
                "label": WORKFLOW_STAGE_LABELS.get(str(members[0].get("key")), key.title()),
                "state": state,
                "entered_at": entered_at,
                "exited_at": exited_at,
                "duration_seconds": _seconds(_dt(entered_at), _dt(exited_at)),
            }
        )
    overlays = {
        "finishing": by_key.get("finishing"),
        "qc": by_key.get("qc"),
    }
    return customer, overlays


def _apply_customer_stages(ticket: dict[str, Any]) -> dict[str, Any]:
    """Collapse a built internal 7-stage ticket dict to the customer five stages."""
    if not isinstance(ticket, dict):
        return ticket
    customer, overlays = _collapse_customer_stages(ticket.get("stages") or [])
    if not customer:
        return ticket
    ticket = dict(ticket)
    ticket["stages"] = customer
    ticket["stage_count"] = len(customer)
    current = next((stage["key"] for stage in customer if stage["state"] == "current"), None)
    if current is None:
        current = LEGACY_STAGE_TO_CUSTOMER.get(
            str(ticket.get("current_stage_key") or ""), "quote"
        )
    ticket["current_stage_key"] = current
    ticket["stage_index"] = (
        CUSTOMER_STAGE_KEYS.index(current) + 1 if current in CUSTOMER_STAGE_KEYS else 1
    )
    ticket["overlays"] = overlays
    progress = dict(ticket.get("progress") or {})
    if progress.get("mode") == "stage":
        done_count = sum(1 for stage in customer if stage["state"] == "done")
        current_bonus = 0.5 if any(stage["state"] == "current" for stage in customer) else 0.0
        percent = int(round(((done_count + current_bonus) / max(len(customer), 1)) * 100))
        progress["percent"] = min(max(percent, 0), 100)
        ticket["progress"] = progress
    return ticket


def build_ticket(
    job_or_request: Any,
    *,
    viewer_role: str = "buyer",
    viewer_user: Any = None,
    now: datetime | None = None,
    events: list[Any] | None = None,
) -> dict[str, Any]:
    """Build the Job Ticket for a ManagedJob or QuoteRequest.

    Exactly five customer stages (quote, payment, artwork, production,
    delivery); the internal seven-step workflow is collapsed with finishing/QC
    as Production overlays.
    """
    now = _dt(now) or timezone.now()
    viewer_role = _safe_role_label(viewer_role)

    # Resolve job/request.
    job = None
    quote_request = None
    if hasattr(job_or_request, "source_quote_request_id") or hasattr(job_or_request, "managed_reference"):
        # Looks like a ManagedJob.
        job = job_or_request
        quote_request = _quote_request_for_job(job)
    else:
        # A QuoteRequest ticket always uses the quote resolver; it must not
        # silently become a job ticket and change owner/action.
        quote_request = job_or_request
        job = None

    if job is not None:
        return _apply_customer_stages(
            _build_job_ticket(job, quote_request=quote_request, viewer_role=viewer_role, viewer_user=viewer_user, now=now, events=events)
        )
    return _apply_customer_stages(
        _build_quote_request_ticket(quote_request, viewer_role=viewer_role, viewer_user=viewer_user, now=now)
    )


def _build_job_ticket(
    job: Any,
    *,
    quote_request: Any,
    viewer_role: str,
    viewer_user: Any,
    now: datetime,
    events: list[Any] | None,
) -> dict[str, Any]:
    # Resolve next step for owner/next_action (server truth).
    resolver_role = "manager" if viewer_role == "admin" else ("buyer" if viewer_role == "public" else viewer_role)
    try:
        next_step = resolve_next_step(job, resolver_role)
    except Exception:
        next_step = {}

    status = _text(getattr(job, "status", ""))
    is_completed = status == ManagedJobStatus.COMPLETED
    is_cancelled = status == ManagedJobStatus.CANCELLED
    is_disputed = status == ManagedJobStatus.DISPUTED
    artwork_satisfied = _artwork_satisfied(job)
    payment_done = _payment_done(job)
    printer_progress = _printer_progress_for(job)
    printer_stage = _text(printer_progress.get("current_stage")) or _printer_stage(job)
    current_key = _workflow_current_stage_key(
        job=job,
        status=status,
        artwork_satisfied=artwork_satisfied,
        printer_stage=printer_stage,
    )
    if current_key not in WORKFLOW_STAGE_KEYS:
        current_key = "quote"
    # P10 contradiction fix: a pre-production job that still needs artwork must not
    # be shown as "production" current. (The legacy workflow_projection returns
    # "production" for PAYMENT_CONFIRMED/ASSIGNED without checking artwork.)
    if (
        status in {ManagedJobStatus.PAYMENT_CONFIRMED, ManagedJobStatus.ASSIGNED}
        and bool(getattr(job, "artwork_required", False))
        and not artwork_satisfied
    ):
        current_key = "artwork"

    # Real event map.
    if events is None:
        try:
            cache = getattr(job, "_prefetched_objects_cache", {}) or {}
            if "job_events" in cache:
                events = sorted(
                    list(job.job_events.all()),
                    key=lambda e: ((getattr(e, "occurred_at", None) or now), getattr(e, "id", 0) or 0),
                )
            else:
                events = list(job.job_events.order_by("occurred_at", "id"))
        except Exception:
            events = []
    event_map = _event_map(events)

    due_at = _resolve_due_at(job, quote_request)
    started_at = _clock_started_at(job, events)
    buyer_owns_move = _is_buyer_owner(str((next_step or {}).get("owner_role") or ""), next_step)
    if viewer_role == "public":
        # Public signed-out track uses buyer-safe owner labels; treat "manager" proxy for printer as not buyer.
        buyer_owns_move = _safe_role_label((next_step or {}).get("owner_role")) == "buyer"

    raw_owner = str((next_step or {}).get("owner_role") or "none")
    owner_role = _owner_for_viewer(raw_owner, viewer_role)
    # is_mine is meaningful only for the actual end-user roles.
    if viewer_role in {"buyer", "manager", "printer"}:
        is_mine = bool((next_step or {}).get("is_mine"))
    else:
        is_mine = False

    stage_states = _stage_states(
        job=job,
        quote_request=quote_request,
        status=status,
        current_key=current_key,
        artwork_satisfied=artwork_satisfied,
        payment_done=payment_done,
        printer_stage=printer_stage,
    )
    # Keep current_key consistent with the actual current stage.
    for k in WORKFLOW_STAGE_KEYS:
        if stage_states.get(k) == "current":
            current_key = k
            break

    stages: list[dict[str, Any]] = []
    for key in WORKFLOW_STAGE_KEYS:
        state = stage_states.get(key, "upcoming")
        entered_at, exited_at = _derive_stage_timestamps(
            stage_key=key,
            stage_state=state,
            job=job,
            quote_request=quote_request,
            event_map=event_map,
            now=now,
            printer_progress=printer_progress,
        )
        # If stage is done and we have no real entered/exited, leave null (no invention).
        # If stage is current, do not set exited_at.
        if state == "current":
            exited_at = None
        # If stage is upcoming, no timestamps.
        if state == "upcoming":
            entered_at = None
            exited_at = None
        duration_seconds = _seconds(entered_at, exited_at)
        stages.append(
            {
                "key": key,
                "label": WORKFLOW_STAGE_LABELS[key],
                "state": state,
                "entered_at": _iso(entered_at),
                "exited_at": _iso(exited_at),
                "duration_seconds": duration_seconds,
            }
        )

    progress = _progress(
        stages=stages,
        current_key=current_key,
        started_at=started_at,
        due_at=due_at,
        now=now,
        is_completed=is_completed,
        buyer_owns_move=buyer_owns_move,
    )

    # Overdue level: D10 pauses buyer-owned waiting (do not blame/escalate).
    overdue_seconds = int(progress.get("overdue_seconds") or 0)
    if is_completed:
        overdue_level = "done"
    elif is_cancelled:
        overdue_level = "cancelled"
    elif overdue_seconds > 0 and not buyer_owns_move:
        overdue_level = "overdue"
    elif buyer_owns_move and due_at is not None and now > due_at and not is_completed:
        # Past due but waiting on buyer — paused per D10.
        overdue_level = "waiting_on_buyer"
    elif overdue_seconds > 0:
        overdue_level = "overdue"
    else:
        overdue_level = "on_track"

    waiting_since = None
    if buyer_owns_move and not is_completed:
        waiting_since = _waiting_since(job, next_step, now)

    from jobs.attention import build_attention

    attention = build_attention(job, viewer_role, next_step)

    return {
        "stage_count": 7,
        "current_stage_key": current_key,
        "stage_index": list(WORKFLOW_STAGE_KEYS).index(current_key) + 1,
        "stages": stages,
        "started_at": _iso(started_at),
        "due_at": _iso(due_at),
        "server_now": _iso(now),
        "progress": progress,
        "owner": {
            "role": owner_role,
            "label": _label_for_owner(owner_role, is_mine=is_mine),
            "is_mine": is_mine,
        },
        "next_action": _next_action_for_ticket(next_step, viewer_role=viewer_role, job=job, quote_request=quote_request),
        "waiting_since": _iso(waiting_since),
        "overdue_level": overdue_level,
        "clock_rule": CLOCK_START_RULE,
        "attention": attention,
    }


def _build_quote_request_ticket(
    quote_request: Any,
    *,
    viewer_role: str,
    viewer_user: Any,
    now: datetime,
) -> dict[str, Any]:
    """Pre-job quote request: Quote is current, rest upcoming (P10 rule)."""
    if quote_request is None:
        # Degenerate empty ticket.
        stages = [
            {"key": k, "label": WORKFLOW_STAGE_LABELS[k], "state": "current" if k == "quote" else "upcoming", "entered_at": None, "exited_at": None, "duration_seconds": None}
            for k in WORKFLOW_STAGE_KEYS
        ]
        return {
            "stage_count": 7,
            "current_stage_key": "quote",
            "stage_index": 1,
            "stages": stages,
            "started_at": None,
            "due_at": None,
            "server_now": _iso(now),
            "progress": {"mode": "stage", "percent": 0, "elapsed_seconds": None, "remaining_seconds": None, "overdue_seconds": 0, "paused": False},
            "owner": {"role": "none", "label": "No one", "is_mine": False},
            "next_action": {"label": "No action needed", "target": None},
            "waiting_since": None,
            "overdue_level": "on_track",
            "clock_rule": CLOCK_START_RULE,
        }

    status = _text(getattr(quote_request, "status", ""))
    # Quote request lifecycle is pre-job. Quote is current; rest upcoming.
    # If request is terminal (rejected/cancelled/expired) we still show quote current
    # (no job stages progressed) with overdue_level reflecting terminal state.
    current_key = "quote"
    created_at = _dt(getattr(quote_request, "created_at", None))
    # A quote card always reports the quote authority's owner/action, even
    # after a managed job exists; the job has its own job ticket.

    is_terminal = status in {"rejected", "cancelled", "expired", "declined"}
    # P10 rule: pre-job quote requests map to Quote current/rest upcoming.
    current_key = "quote"
    stages = []
    for key in WORKFLOW_STAGE_KEYS:
        if key == "quote":
            state = "current"
            entered_at = created_at
            # Terminal requests get a real exit timestamp only if we have one.
            exited_at = _dt(getattr(quote_request, "updated_at", None)) if is_terminal else None
        else:
            state = "upcoming"
            entered_at = None
            exited_at = None
        stages.append({
            "key": key,
            "label": WORKFLOW_STAGE_LABELS[key],
            "state": state,
            "entered_at": _iso(entered_at),
            "exited_at": _iso(exited_at),
            "duration_seconds": _seconds(entered_at, exited_at),
        })

    # Owner/next action for a quote request comes from the single quote
    # authority, so ticket.owner/next_action never disagree with next_step.
    step = resolve_quote_next_step(
        quote_request=quote_request,
        viewer_role=viewer_role,
    )
    raw_owner = str(step.get("owner_role") or "none")
    owner_role = _owner_for_viewer(raw_owner, viewer_role)
    is_mine = bool(step.get("is_mine"))
    if viewer_role == "public":
        # Public quote link: don't expose internal "mine" concept or target.
        is_mine = False
        owner_role = _owner_for_viewer(raw_owner, viewer_role)
        if owner_role == "printer":
            owner_role = "manager"
    action = step.get("next_action") or {}
    next_label = str(action.get("label") or "No action needed")
    next_code = str(action.get("key") or "none")
    next_target = action.get("target") if viewer_role != "public" else None
    from jobs.attention import build_attention

    attention = build_attention(quote_request, viewer_role, step)

    # Progress: stage-based (no D10 clock for pre-job quote requests).
    done_count = sum(1 for s in stages if s["state"] == "done")
    current_bonus = 0.5 if any(s["state"] == "current" for s in stages) else 0.0
    pct = int(round(((done_count + current_bonus) / 7) * 100))
    return {
        "stage_count": 7,
        "current_stage_key": current_key,
        "stage_index": list(WORKFLOW_STAGE_KEYS).index(current_key) + 1,
        "stages": stages,
        "started_at": None,
        "due_at": _iso(_dt(getattr(quote_request, "due_date", None))),
        "server_now": _iso(now),
        "progress": {"mode": "stage", "percent": min(max(pct, 0), 100), "elapsed_seconds": None, "remaining_seconds": None, "overdue_seconds": 0, "paused": False},
        "owner": {
            "role": owner_role,
            "label": _label_for_owner(owner_role, is_mine=is_mine),
            "is_mine": is_mine,
        },
        "next_action": {
            "label": next_label,
            "target": next_target,
            "code": next_code,
            "key": next_code,
            "actor": raw_owner,
        },
        "attention": attention,
        "waiting_since": _iso(step.get("waiting_since")) if owner_role == "buyer" and not is_terminal else None,
        "overdue_level": "cancelled" if status in {"cancelled", "rejected", "declined", "expired"} else "on_track",
        "clock_rule": CLOCK_START_RULE,
    }
