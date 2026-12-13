"""Seven-stage, role-aware workflow projection.

The production status model is deliberately richer than the five canonical
stages.  This module projects the existing status, payment, artwork and printer
workflow rows onto the seven user-facing stages the product now uses:

    Quote -> Artwork -> Payment -> Production -> Finishing -> QC -> Delivery

It is a read-only projection.  It does not introduce new status values, mutate
a job, or replace the five-stage projection in ``jobs.stage_mapping``.  The
five-stage projection remains available for existing consumers while the UI
migrates.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.utils import timezone

from jobs.action_resolver import resolve_next_step
from jobs.choices import (
    JobAssignmentStatus,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)

WORKFLOW_STAGE_KEYS: tuple[str, ...] = (
    "quote",
    "artwork",
    "payment",
    "production",
    "finishing",
    "qc",
    "delivery",
)

WORKFLOW_STAGE_LABELS: dict[str, str] = {
    "quote": "Quote",
    "artwork": "Artwork",
    "payment": "Payment",
    "production": "Production",
    "finishing": "Finishing",
    "qc": "Quality check",
    "delivery": "Delivery",
}

WORKFLOW_STAGE_INDEX: dict[str, int] = {
    key: index for index, key in enumerate(WORKFLOW_STAGE_KEYS, start=1)
}

PAID_PAYMENT_STATUSES = frozenset(
    {
        ManagedJobPaymentStatus.CONFIRMED,
        ManagedJobPaymentStatus.RELEASE_READY,
        ManagedJobPaymentStatus.PAYOUT_ON_HOLD,
        ManagedJobPaymentStatus.RELEASED,
    }
)

TERMINAL_STATUSES = frozenset(
    {
        ManagedJobStatus.COMPLETED,
        ManagedJobStatus.DELIVERED,
    }
)

POST_PRODUCTION_STATUSES = frozenset(
    {
        ManagedJobStatus.FINISHING,
        ManagedJobStatus.READY,
        ManagedJobStatus.DELIVERED,
        ManagedJobStatus.COMPLETED,
    }
)

POST_FINISHING_STATUSES = frozenset(
    {
        ManagedJobStatus.READY,
        ManagedJobStatus.DELIVERED,
        ManagedJobStatus.COMPLETED,
    }
)


def _text(value: Any) -> str:
    return str(value or "").strip().lower()


def _active_assignment(job: Any):
    try:
        return (
            job.assignments.filter(reassigned_from__isnull=True)
            .exclude(
                status__in=[
                    JobAssignmentStatus.REJECTED,
                    JobAssignmentStatus.CANCELLED,
                ]
            )
            .order_by("-id")
            .first()
        )
    except Exception:  # pragma: no cover - projection must never crash a read
        return None


def _artwork_satisfied(job: Any) -> bool:
    try:
        from jobs.artwork_workflow import artwork_satisfied

        return bool(artwork_satisfied(job))
    except Exception:  # pragma: no cover
        return bool(getattr(job, "artwork_uploaded", False))


def _artwork_claim_state(job: Any) -> str:
    metadata = getattr(job, "workflow_metadata", None)
    if not isinstance(metadata, dict):
        return "none"
    payload = metadata.get("artwork_workflow")
    if not isinstance(payload, dict):
        return "none"
    return _text(payload.get("claim_state")) or "none"


def _artwork_confirmation_state(job: Any) -> str:
    metadata = getattr(job, "workflow_metadata", None)
    if not isinstance(metadata, dict):
        return "not_required"
    payload = metadata.get("artwork_confirmation")
    if not isinstance(payload, dict):
        return "not_required"
    return _text(payload.get("state")) or "not_required"


def _printer_stage(job: Any) -> str:
    """The printer's real stage from its own append-only advance events."""
    progress = _printer_progress(job)
    return _text(progress.get("current_stage"))


def _payment_status(job: Any) -> str:
    return _text(getattr(job, "payment_status", ""))


def _has_assignment(job: Any) -> bool:
    return _active_assignment(job) is not None


def _payment_done(job: Any) -> bool:
    status = _text(getattr(job, "status", ""))
    if status in {ManagedJobStatus.DRAFT, ManagedJobStatus.QUOTED}:
        return False
    return _payment_status(job) in PAID_PAYMENT_STATUSES or status in {
        ManagedJobStatus.PAYMENT_CONFIRMED,
        ManagedJobStatus.ASSIGNED,
        ManagedJobStatus.IN_PRODUCTION,
        ManagedJobStatus.FINISHING,
        ManagedJobStatus.READY,
        ManagedJobStatus.DELIVERED,
        ManagedJobStatus.COMPLETED,
    }


def _current_stage_key(
    *,
    job: Any,
    status: str,
    artwork_satisfied: bool,
    printer_stage: str,
) -> str:
    """Pick the stage that best explains the server's current state.

    Each stage's done/current state is also computed independently below, so a
    legacy or unusual record can still render a coherent rail.
    """
    if status == ManagedJobStatus.DRAFT or status == ManagedJobStatus.QUOTED:
        return "quote"
    if status == ManagedJobStatus.AWAITING_PAYMENT:
        return "payment" if artwork_satisfied else "artwork"
    if status in {ManagedJobStatus.PAYMENT_CONFIRMED, ManagedJobStatus.ASSIGNED}:
        return "production"
    if status == ManagedJobStatus.IN_PRODUCTION:
        return "production"
    if status == ManagedJobStatus.FINISHING:
        if printer_stage == "quality_check":
            return "qc"
        if printer_stage == "ready_for_dispatch":
            return "delivery"
        return "finishing"
    if status == ManagedJobStatus.READY:
        return "delivery"
    if status in {ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED}:
        return "delivery"
    if status in {ManagedJobStatus.DISPUTED, ManagedJobStatus.CANCELLED}:
        # Terminal exception states still show the last real stage.  The
        # substate carries "Disputed" / "Cancelled".
        if getattr(job, "delivered_at", None) or getattr(job, "ready_at", None):
            return "delivery"
        if getattr(job, "production_started_at", None):
            return "production"
        if getattr(job, "payment_confirmed_at", None):
            return "production"
        if getattr(job, "accepted_at", None):
            return "artwork"
        return "quote"
    return "quote"


def _stage_done(
    stage_key: str,
    *,
    job: Any,
    status: str,
    artwork_satisfied: bool,
    payment_done: bool,
    printer_stage: str,
) -> bool:
    if status == ManagedJobStatus.COMPLETED:
        return True

    accepted = bool(getattr(job, "accepted_at", None)) or status not in {
        ManagedJobStatus.DRAFT,
        ManagedJobStatus.QUOTED,
        ManagedJobStatus.CANCELLED,
    }
    if stage_key == "quote":
        return accepted and status != ManagedJobStatus.DRAFT
    if stage_key == "artwork":
        # Payment cannot be confirmed without artwork; treating payment as
        # artwork-satisfied keeps the rail monotonic for legacy/imported rows.
        return artwork_satisfied or payment_done
    if stage_key == "payment":
        return payment_done
    if stage_key == "production":
        return status in POST_PRODUCTION_STATUSES or printer_stage in {
            "quality_check",
            "ready_for_dispatch",
        }
    if stage_key == "finishing":
        return status in POST_FINISHING_STATUSES or printer_stage in {
            "quality_check",
            "ready_for_dispatch",
        }
    if stage_key == "qc":
        return status in {
            ManagedJobStatus.READY,
            ManagedJobStatus.DELIVERED,
            ManagedJobStatus.COMPLETED,
        } or printer_stage == "ready_for_dispatch"
    if stage_key == "delivery":
        return status in TERMINAL_STATUSES
    return False


def _quote_substate(job: Any, status: str) -> str:
    if status == ManagedJobStatus.DRAFT:
        return "Draft"
    if status == ManagedJobStatus.QUOTED:
        return "Quote sent"
    if getattr(job, "accepted_at", None):
        return "Quote accepted"
    return "Awaiting quote"


def _artwork_substate(job: Any, *, artwork_satisfied: bool) -> str:
    if _artwork_confirmation_state(job) == "rejected":
        return "Artwork changes requested"
    review_state = ""
    try:
        from jobs.artwork_workflow import get_artwork_workflow_payload

        review_state = str(get_artwork_workflow_payload(job).get("review_state") or "")
    except Exception:
        review_state = ""
    if review_state == "changes_requested":
        return "Artwork changes requested"
    if artwork_satisfied:
        return "Artwork approved"
    if review_state == "pending":
        try:
            latest = (
                job.job_files.filter(file_type__in=["artwork", "customer_upload"])
                .exclude(status="replaced")
                .exists()
            )
        except Exception:
            latest = False
        if latest:
            return "Artwork under review"
    if _artwork_claim_state(job) == "claimed":
        return "Waiting for manager to confirm artwork"
    return "Awaiting artwork"


def _payment_substate(job: Any) -> str:
    status = _payment_status(job)
    if status == ManagedJobPaymentStatus.PENDING:
        return "Awaiting payment"
    if status == ManagedJobPaymentStatus.CONFIRMATION_PENDING:
        return "Confirming payment"
    if status in {
        ManagedJobPaymentStatus.CONFIRMED,
        ManagedJobPaymentStatus.RELEASE_READY,
        ManagedJobPaymentStatus.PAYOUT_ON_HOLD,
    }:
        return "Payment held"
    if status == ManagedJobPaymentStatus.RELEASED:
        return "Payment released"
    if status == ManagedJobPaymentStatus.REFUNDED:
        return "Payment refunded"
    return "Awaiting payment"


def _production_substate(job: Any, *, printer_stage: str) -> str:
    confirmation = _artwork_confirmation_state(job)
    if confirmation == "requested":
        return "Artwork approval"
    if confirmation == "rejected":
        return "Artwork changes requested"
    if _text(getattr(job, "status", "")) in {
        ManagedJobStatus.PAYMENT_CONFIRMED,
        ManagedJobStatus.ASSIGNED,
    } and not _has_assignment(job):
        return "Ready to dispatch"
    if printer_stage == "accept":
        return "Printer accepted"
    if printer_stage == "artwork_check":
        return "Artwork check"
    if printer_stage == "printing":
        return "Printing"
    if printer_stage.startswith("finishing:"):
        return _finishing_label(printer_stage)
    return "In production"


def _finishing_label(printer_stage: str) -> str:
    raw = printer_stage.removeprefix("finishing:")
    cleaned = raw.replace("-", " ").replace("_", " ").strip()
    return cleaned.title() if cleaned else "Finishing"


def _delivery_substate(job: Any, status: str) -> str:
    if status == ManagedJobStatus.COMPLETED:
        return "Completed"
    if status == ManagedJobStatus.DELIVERED:
        return "Delivered"
    if getattr(job, "delivered_at", None):
        return "Delivered"
    if getattr(job, "dispatched_at", None):
        return "Dispatched"
    return "Ready for dispatch"


def _substate_label(
    *,
    job: Any,
    stage_key: str,
    status: str,
    artwork_satisfied: bool,
    printer_stage: str,
) -> str:
    if status == ManagedJobStatus.CANCELLED:
        return "Cancelled"
    if status == ManagedJobStatus.DISPUTED or getattr(job, "dispute_open", False):
        return "Disputed"
    if stage_key == "quote":
        return _quote_substate(job, status)
    if stage_key == "artwork":
        return _artwork_substate(job, artwork_satisfied=artwork_satisfied)
    if stage_key == "payment":
        return _payment_substate(job)
    if stage_key == "production":
        return _production_substate(job, printer_stage=printer_stage)
    if stage_key == "finishing":
        return _finishing_label(printer_stage) if printer_stage.startswith("finishing:") else "Finishing"
    if stage_key == "qc":
        return "Quality check"
    if stage_key == "delivery":
        return _delivery_substate(job, status)
    return ""


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


def _as_datetime(value: Any) -> datetime | None:
    """Parse a recorded value into a datetime; never invent one."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _order_event_times(job: Any) -> dict[str, datetime]:
    """Earliest recorded OrderEvent for each type, in one query."""
    times: dict[str, datetime] = {}
    try:
        rows = job.order_events.order_by("created_at", "id").values_list("event_type", "created_at")
    except Exception:  # pragma: no cover - projection must never crash a read
        return times
    for event_type, created_at in rows:
        parsed = _as_datetime(created_at)
        if parsed is not None and event_type not in times:
            times[str(event_type)] = parsed
    return times


def _printer_progress(job: Any) -> dict[str, Any]:
    assignment = _active_assignment(job)
    if assignment is None:
        return {}
    try:
        from jobs.printer_workflow import build_printer_progress

        return build_printer_progress(assignment)
    except Exception:  # pragma: no cover - projection must never crash a read
        return {}


def _printer_progress_stage(progress: dict[str, Any], key: str) -> dict[str, Any] | None:
    for stage in progress.get("stages") or []:
        if str(stage.get("key") or "") == key:
            return stage
    return None


def _first_printer_time(progress: dict[str, Any], prefix: str, field: str) -> datetime | None:
    candidates: list[datetime] = []
    for stage in progress.get("stages") or []:
        key = str(stage.get("key") or "")
        if not key.startswith(prefix):
            continue
        value = _as_datetime(stage.get(field))
        if value is not None:
            candidates.append(value)
    return min(candidates) if candidates else None


def _stage_history(
    *,
    job: Any,
    status: str,
    printer_progress: dict[str, Any],
    order_times: dict[str, datetime],
    artwork_satisfied: bool,
) -> dict[str, tuple[datetime | None, datetime | None]]:
    """Actual entered/exited timestamps per canonical stage.

    Only recorded milestones and append-only events are used. SLA windows and
    updated_at are deliberately ignored, so a missing entry stays ``None``.
    """
    accepted = _as_datetime(getattr(job, "accepted_at", None))
    quote_request = getattr(job, "source_quote_request", None)
    quote_start = _as_datetime(getattr(quote_request, "created_at", None)) or _as_datetime(
        getattr(job, "created_at", None)
    )
    payment_done = _as_datetime(getattr(job, "payment_confirmed_at", None))
    assigned = _as_datetime(getattr(job, "assigned_at", None))
    dispatched = _as_datetime(getattr(job, "dispatched_at", None))
    ready = _as_datetime(getattr(job, "ready_at", None))
    delivered = _as_datetime(getattr(job, "delivered_at", None))
    completed = _as_datetime(getattr(job, "completed_at", None))

    confirmation = {}
    metadata = getattr(job, "workflow_metadata", None)
    if isinstance(metadata, dict) and isinstance(metadata.get("artwork_confirmation"), dict):
        confirmation = metadata["artwork_confirmation"]
    artwork_confirmed = _as_datetime(confirmation.get("responded_at"))
    if str(confirmation.get("state") or "") != "approved":
        artwork_confirmed = None
    artwork_exit = artwork_confirmed or order_times.get("artwork_approved")
    if artwork_exit is None and artwork_satisfied:
        # Payment cannot be confirmed before artwork, so this is the earliest
        # honest boundary when the artwork event was never recorded.
        artwork_exit = payment_done

    production_start = payment_done or assigned
    printing_done = _printer_progress_stage(printer_progress, "printing") or {}
    production_from_printer = _as_datetime(printing_done.get("started_at"))
    production_end = _first_printer_time(printer_progress, "finishing:", "started_at")
    if production_end is None:
        qc = _printer_progress_stage(printer_progress, "quality_check") or {}
        production_end = _as_datetime(qc.get("started_at"))
    finishing_start = _first_printer_time(printer_progress, "finishing:", "started_at")
    finishing_end = _as_datetime((_printer_progress_stage(printer_progress, "quality_check") or {}).get("started_at"))
    qc_start = finishing_end
    ready_stage = _printer_progress_stage(printer_progress, "ready_for_dispatch") or {}
    qc_end = _as_datetime(ready_stage.get("started_at"))
    delivery_start = qc_end or ready or dispatched
    delivery_end = completed or delivered

    return {
        "quote": (quote_start, accepted),
        "artwork": (accepted, artwork_exit),
        "payment": (artwork_exit or accepted, payment_done),
        "production": (production_start or production_from_printer, production_end),
        "finishing": (finishing_start, finishing_end),
        "qc": (qc_start, qc_end),
        "delivery": (delivery_start, delivery_end),
    }


def _duration_minutes(entered: datetime | None, exited: datetime | None) -> int | None:
    if entered is None or exited is None or exited < entered:
        return None
    return int((exited - entered).total_seconds() // 60)


def _progress_payload(
    *,
    job: Any,
    completed: bool,
    current_index: int,
    stage_count: int,
    now: datetime,
) -> dict[str, Any]:
    """Determinate time progress, with the server's stage position as fallback."""
    started = _as_datetime(getattr(job, "accepted_at", None)) or _as_datetime(
        getattr(job, "payment_confirmed_at", None)
    )
    due = _as_datetime(getattr(job, "due_date", None))
    late_minutes = max(0, int(getattr(job, "lateness_minutes", 0) or 0))

    if completed:
        if started is not None and due is not None and due > started:
            return {
                "mode": "time",
                "percent": 100,
                "started_at": _iso(started),
                "due_at": _iso(due),
                "elapsed_minutes": int((due - started).total_seconds() // 60),
                "remaining_minutes": 0,
                "total_minutes": int((due - started).total_seconds() // 60),
                "is_overdue": False,
                "late_minutes": 0,
            }
        return {
            "mode": "stage",
            "percent": 100,
            "started_at": None,
            "due_at": _iso(due),
            "elapsed_minutes": None,
            "remaining_minutes": 0,
            "total_minutes": None,
            "is_overdue": False,
            "late_minutes": 0,
        }

    if started is not None and due is not None and due > started:
        total = (due - started).total_seconds()
        elapsed = max(0.0, (now - started).total_seconds())
        percent = max(0, min(100, round((elapsed / total) * 100)))
        remaining = int((due - now).total_seconds() // 60)
        return {
            "mode": "time",
            "percent": percent,
            "started_at": _iso(started),
            "due_at": _iso(due),
            "elapsed_minutes": int(elapsed // 60),
            "remaining_minutes": remaining,
            "total_minutes": int(total // 60),
            "is_overdue": bool(getattr(job, "is_late", False)) or remaining < 0,
            "late_minutes": late_minutes,
        }

    percent = 0 if stage_count <= 0 else round(((max(1, current_index) - 1) / stage_count) * 100)
    return {
        "mode": "stage",
        "percent": max(0, min(100, percent)),
        "started_at": None,
        "due_at": _iso(due),
        "elapsed_minutes": None,
        "remaining_minutes": None,
        "total_minutes": None,
        "is_overdue": bool(getattr(job, "is_late", False)),
        "late_minutes": late_minutes,
    }


def build_workflow(job: Any, *, viewer_role: str) -> dict[str, Any]:
    """Return the seven-stage projection for one job and one viewer role."""
    now = timezone.now()
    status = _text(getattr(job, "status", ""))
    artwork_satisfied = _artwork_satisfied(job)
    payment_done = _payment_done(job)
    printer_progress = _printer_progress(job)
    printer_stage = _text(printer_progress.get("current_stage"))
    order_times = _order_event_times(job)
    history = _stage_history(
        job=job,
        status=status,
        printer_progress=printer_progress,
        order_times=order_times,
        artwork_satisfied=artwork_satisfied,
    )
    current_key = _current_stage_key(
        job=job,
        status=status,
        artwork_satisfied=artwork_satisfied,
        printer_stage=printer_stage,
    )

    resolver_role = "manager" if viewer_role == "admin" else viewer_role
    step = resolve_next_step(job, resolver_role)
    action = step.get("next_action") or {}
    owner_role = _text(step.get("owner_role")) or "none"
    is_action_needed = bool(step.get("is_mine")) and bool(action.get("key") and action.get("key") != "none")

    completed = status == ManagedJobStatus.COMPLETED
    cancelled = status == ManagedJobStatus.CANCELLED
    disputed = status == ManagedJobStatus.DISPUTED or bool(getattr(job, "dispute_open", False))

    stages: list[dict[str, Any]] = []
    current_seen = False
    for key in WORKFLOW_STAGE_KEYS:
        done = _stage_done(
            key,
            job=job,
            status=status,
            artwork_satisfied=artwork_satisfied,
            payment_done=payment_done,
            printer_stage=printer_stage,
        )
        if completed:
            state = "done"
        elif done:
            state = "done"
        elif not current_seen:
            state = "current"
            current_seen = True
        else:
            state = "upcoming"
        entered, exited = history.get(key, (None, None))
        started_at = entered if state in {"done", "current"} else None
        completed_at = exited if state == "done" else None
        if state == "done":
            taken = _duration_minutes(entered, exited)
        elif state == "current":
            taken = _duration_minutes(entered, now)
        else:
            taken = None
        stages.append(
            {
                "key": key,
                "label": WORKFLOW_STAGE_LABELS[key],
                "index": WORKFLOW_STAGE_INDEX[key],
                "state": state,
                "is_current": state == "current",
                "is_done": state == "done",
                "is_action_needed": state == "current" and is_action_needed,
                "entered_at": _iso(entered) if state in {"done", "current"} else None,
                "exited_at": _iso(exited) if state == "done" else None,
                "started_at": _iso(started_at),
                "completed_at": _iso(completed_at),
                "time_taken_minutes": taken,
            }
        )

    # If every stage is done but the job is only delivered (not completed),
    # keep Delivery as the current visual anchor rather than showing no current
    # stage.  Completed jobs legitimately have no current stage.
    if not any(stage["is_current"] for stage in stages) and not completed:
        for stage in stages:
            if stage["key"] == "delivery":
                stage["state"] = "current"
                stage["is_current"] = True
                stage["is_done"] = False
                stage["started_at"] = stage.get("entered_at")
                stage["completed_at"] = None
                stage["exited_at"] = None
                current_key = "delivery"
                break
    elif completed:
        current_key = "delivery"

    current_stage = next((stage for stage in stages if stage["is_current"]), None)
    if current_stage is not None:
        current_key = str(current_stage["key"])
        current_stage["substate"] = _substate_label(
            job=job,
            stage_key=current_key,
            status=status,
            artwork_satisfied=artwork_satisfied,
            printer_stage=printer_stage,
        )
    elif completed:
        for stage in stages:
            if stage["key"] == "delivery":
                stage["substate"] = "Completed"
                break

    stage_key = current_key if current_key in WORKFLOW_STAGE_INDEX else "quote"
    substate_label = _substate_label(
        job=job,
        stage_key=stage_key,
        status=status,
        artwork_satisfied=artwork_satisfied,
        printer_stage=printer_stage,
    )
    current_index = WORKFLOW_STAGE_INDEX.get(stage_key, 1)
    progress = _progress_payload(
        job=job,
        completed=completed,
        current_index=current_index,
        stage_count=len(WORKFLOW_STAGE_KEYS),
        now=now,
    )

    return {
        "stages": stages,
        "stage_count": len(WORKFLOW_STAGE_KEYS),
        "current_index": current_index,
        "current": {
            "key": stage_key,
            "index": current_index,
            "label": WORKFLOW_STAGE_LABELS[stage_key],
            "substate": substate_label,
            "state": "done" if completed else "current",
        },
        "completed": completed,
        "cancelled": cancelled,
        "disputed": disputed,
        "owner": {
            "role": owner_role,
            "label": str(step.get("waiting_label") or owner_role),
        },
        "is_mine": bool(step.get("is_mine")),
        "next_action": {
            "code": str(action.get("key") or "none"),
            "label": str(action.get("label") or "No action needed"),
            "target": action.get("target"),
            "actor": str(action.get("actor") or owner_role),
        },
        "is_action_needed": is_action_needed,
        "started_at": progress.get("started_at"),
        "due_at": _iso(getattr(job, "due_date", None)),
        "waiting_since": _iso(step.get("waiting_since")),
        "overdue_level": str(step.get("overdue_level") or "none"),
        "is_late": bool(getattr(job, "is_late", False)),
        "lateness_minutes": int(getattr(job, "lateness_minutes", 0) or 0),
        "progress": progress,
        "completed_at": _iso(getattr(job, "completed_at", None)),
    }


def build_quote_workflow(quote_request: Any, *, viewer_role: str) -> dict[str, Any]:
    """Seven-stage projection for a quote request that has no managed job yet.

    A quote request without a job is at the Quote stage. Existing stages stay
    upcoming, no fake completion is shown, and the timestamps come from the
    request itself.
    """
    created = _as_datetime(getattr(quote_request, "created_at", None))
    due = _as_datetime(getattr(quote_request, "due_date", None))
    stages = []
    for index, key in enumerate(WORKFLOW_STAGE_KEYS, start=1):
        state = "current" if key == "quote" else "upcoming"
        stages.append(
            {
                "key": key,
                "label": WORKFLOW_STAGE_LABELS[key],
                "index": index,
                "state": state,
                "is_current": state == "current",
                "is_done": False,
                "is_action_needed": False,
                "entered_at": _iso(created) if key == "quote" else None,
                "exited_at": None,
                "started_at": _iso(created) if key == "quote" else None,
                "completed_at": None,
                "time_taken_minutes": None,
            }
        )
    return {
        "stages": stages,
        "stage_count": len(WORKFLOW_STAGE_KEYS),
        "current_index": 1,
        "current": {
            "key": "quote",
            "index": 1,
            "label": WORKFLOW_STAGE_LABELS["quote"],
            "substate": "Quote",
            "state": "current",
        },
        "completed": False,
        "cancelled": False,
        "disputed": False,
        "owner": {"role": "manager", "label": "Waiting for the manager"},
        "is_mine": False,
        "next_action": {"code": "none", "label": "No action needed", "target": None, "actor": "manager"},
        "is_action_needed": False,
        "started_at": _iso(created),
        "due_at": _iso(due),
        "waiting_since": _iso(created),
        "overdue_level": "none",
        "is_late": False,
        "lateness_minutes": 0,
        "progress": {
            "mode": "stage",
            "percent": 0,
            "started_at": None,
            "due_at": _iso(due),
            "elapsed_minutes": None,
            "remaining_minutes": None,
            "total_minutes": None,
            "is_overdue": False,
            "late_minutes": 0,
        },
        "completed_at": None,
    }


__all__ = [
    "WORKFLOW_STAGE_KEYS",
    "WORKFLOW_STAGE_LABELS",
    "WORKFLOW_STAGE_INDEX",
    "build_workflow",
    "build_quote_workflow",
]
