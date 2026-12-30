"""Buyer-facing live tracking projection for paid, owned jobs."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from typing import Any, Iterable

from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from jobs.artwork_confirmation import get_artwork_confirmation_payload
from jobs.artwork_workflow import get_artwork_workflow_payload
from jobs.action_resolver import resolve_next_step
from jobs.attention import build_attention
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.file_services import managed_job_artwork_state
from jobs.finishing import finishing_labels
from jobs.job_codes import job_code
from jobs.models import ManagedJob
from jobs.speed_projection import job_speed_payload
from jobs.timing_config import STAGES_BY_KEY
from services.pricing.spec_title import build_job_title


# DEPRECATED (Stage 1A): legacy buyer seven-milestone timeline. New clients
# read the five-stage card thread instead.
BUYER_STAGES: tuple[tuple[str, str], ...] = (
    ("payment_received", "Payment received"),
    ("artwork_check", "Artwork check"),
    ("printing", "Printing"),
    ("finishing", "Finishing"),
    ("quality_check", "Quality check"),
    ("out_for_delivery", "Out for delivery"),
    ("delivered", "Delivered"),
)

PAID_PAYMENT_STATUSES = (
    ManagedJobPaymentStatus.CONFIRMED,
    ManagedJobPaymentStatus.RELEASE_READY,
    ManagedJobPaymentStatus.PAYOUT_ON_HOLD,
    ManagedJobPaymentStatus.RELEASED,
)

_DELIVERED_STATUSES = {ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED}
_PRODUCTION_STATUSES = {
    ManagedJobStatus.IN_PRODUCTION,
    ManagedJobStatus.FINISHING,
    ManagedJobStatus.READY,
    ManagedJobStatus.DELIVERED,
    ManagedJobStatus.COMPLETED,
}
_FINISHING_STATUSES = {
    ManagedJobStatus.FINISHING,
    ManagedJobStatus.READY,
    ManagedJobStatus.DELIVERED,
    ManagedJobStatus.COMPLETED,
}
_READY_STATUSES = {
    ManagedJobStatus.READY,
    ManagedJobStatus.DELIVERED,
    ManagedJobStatus.COMPLETED,
}


def tracked_jobs_queryset(*, user):
    """Every paid job of this buyer, finished ones included: a buyer can always open their own order."""
    return (
        ManagedJob.objects.filter(
            Q(client=user) | Q(client__isnull=True, created_by=user),
            payment_status__in=PAID_PAYMENT_STATUSES,
        )
        .exclude(status=ManagedJobStatus.CANCELLED)
        .select_related("source_quote_request", "source_quote")
        .prefetch_related(
            "assignments",
            "job_events",
            "job_files",
            "source_quote_request__items__finishings__finishing_rate",
        )
    )


def buyer_tracked_jobs(*, user, now: datetime | None = None, history: bool = False) -> list[dict[str, Any]]:
    """The buyer's running jobs. ``history`` adds the ones that ended more than a day ago.

    "Delivered" is recorded when the parcel leaves. Until the buyer has typed the
    handover code the job is still running, however long the parcel is on its way.
    """
    now = now or timezone.now()
    jobs = tracked_jobs_queryset(user=user)
    if not history:
        jobs = jobs.annotate(ended_at=Coalesce("delivered_at", "completed_at", "updated_at")).exclude(
            status=ManagedJobStatus.COMPLETED, ended_at__lt=now - timedelta(hours=24)
        )
    rows = [build_tracked_job(job, now=now) for job in jobs]
    rows.sort(
        key=lambda row: (
            0 if row["is_late"] else 1,
            row["_due_sort"],
            row["_job_id"],
        )
    )
    for row in rows:
        row.pop("_due_sort", None)
        row.pop("_delivered_sort", None)
        row.pop("_job_id", None)
    return rows


def build_tracked_job(job: ManagedJob, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or timezone.now()
    events = list(job.job_events.all())
    finishing_names = finishing_labels(job)
    finishing_starts, finishing_completions = _finishing_event_times(job, events)
    has_finishing_events = bool(finishing_starts or finishing_completions)
    if has_finishing_events:
        finishing_started_at = min(finishing_starts) if finishing_starts else None
        finishing_completed_at = max(finishing_completions) if finishing_completions else None
    else:
        # Legacy rows without printer events keep the ready_at fallback.
        finishing_started_at = job.ready_at
        finishing_completed_at = job.ready_at
    include_finishing = bool(finishing_names or has_finishing_events)
    milestones = _milestones(
        job=job,
        finishing_started_at=finishing_started_at,
        finishing_completed_at=finishing_completed_at,
        include_finishing=include_finishing,
    )
    stages = _buyer_stages(milestones=milestones, include_finishing=include_finishing)
    current_key = _current_key(milestones=milestones, include_finishing=include_finishing)
    current_label = dict(BUYER_STAGES)[current_key]
    finishing_stage = next((stage for stage in stages if stage["key"] == "finishing"), None)
    finishing_status = finishing_stage["status"] if finishing_stage else "upcoming"
    finishing_started = finishing_stage["started_at"] if finishing_stage else None
    finishing_completed = finishing_stage["completed_at"] if finishing_stage else None
    finishing_steps = [
        {
            "key": _slug(label),
            "name": label,
            "label": label,
            "status": finishing_status,
            "started_at": finishing_started,
            "completed_at": finishing_completed,
        }
        for label in finishing_names
    ]

    due_at = getattr(job, "due_date", None)
    overdue_minutes = 0
    is_late = bool(getattr(job, "is_late", False))
    if due_at is not None and now > due_at:
        is_late = True
        overdue_minutes = int((now - due_at).total_seconds() // 60)
    overdue_minutes = max(overdue_minutes, int(getattr(job, "lateness_minutes", 0) or 0))
    if not is_late:
        overdue_minutes = 0

    remaining = 0 if is_late else _remaining_sla_minutes(milestones)
    last_updated_at = _last_updated_at(job=job, stages=stages)
    artwork_state = managed_job_artwork_state(managed_job=job)

    # P10 (C04): one server-computed ticket (customer five stages). Legacy 7-milestone fields kept.
    try:
        from jobs.ticket_projection import build_ticket
        ticket = build_ticket(job, viewer_role="buyer", now=now, events=events)
    except Exception:
        ticket = None
    next_step = resolve_next_step(job, "buyer")

    return {
        "id": job.id,
        "job_code": job_code(job),
        "title": build_job_title(job, long_form=True),
        # DEPRECATED (P10/C04): use ticket.current_stage_key/stages. Kept for compatibility.
        "current_stage": current_label,
        "current_stage_key": current_key,
        "stage_note": _stage_note(
            current_key=current_key,
            finishing_labels=finishing_names,
            delivered=milestones["delivered"],
        ),
        "stage_number": _stage_number(current_key, stages),
        "stage_count": len(stages),
        "delivery_address": getattr(job, "delivery_address", "") or "",
        "handover_code": (
            str(job.handover_code)
            if str(getattr(job, "status", "") or "") in {"delivered", "completed"} and getattr(job, "handover_code", "")
            else ""
        ),
        "state": _buyer_state(is_late=is_late, delivered=milestones["delivered"]),
        "stages": stages,
        "finishing_steps": finishing_steps,
        "finishing_substeps": finishing_steps,
        "due_at": _iso(due_at),
        "estimated_remaining_minutes": int(remaining),
        "is_late": is_late,
        "overdue_minutes": overdue_minutes,
        "lateness_minutes": overdue_minutes,
        # The buyer can close the job once the printer has handed it over.
        # Ops and the manager can still confirm on the buyer's behalf, but the
        # buyer's own button is the canonical happy-path completion.
        "can_confirm_completion": job.status in {ManagedJobStatus.READY, ManagedJobStatus.DELIVERED},
        "last_updated_at": last_updated_at,
        # Artwork is the buyer's own workflow step after payment: the timeline
        # must be able to show the upload action and the approve/request-changes
        # decision without exposing internal job metadata.
        "artwork_uploaded": artwork_state["artwork_uploaded"],
        "artwork_required": artwork_state["artwork_required"],
        "artwork_missing": artwork_state["artwork_missing"],
        "artwork_changes_requested": artwork_state["artwork_changes_requested"],
        "artwork_review_note": artwork_state["artwork_review_note"],
        "artwork_reviewed_at": artwork_state["artwork_reviewed_at"],
        "artwork_status_label": artwork_state["artwork_status_label"],
        "artwork_confirmation": get_artwork_confirmation_payload(job),
        "artwork_workflow": get_artwork_workflow_payload(job),
        "dispute_open": job.dispute_open,
        "next_step": next_step,
        "attention": build_attention(job, "buyer", next_step),
        "short_title": build_job_title(job, long_form=False),
        # Chosen speed carried from the accepted quote (label/time only).
        "speed": job_speed_payload(job),
        "ticket": ticket,
        "_due_sort": due_at or datetime.max.replace(tzinfo=dt_timezone.utc),
        "_delivered_sort": _iso(milestones["delivered_at"]),
        "_job_id": job.id,
    }


def _milestones(
    *,
    job: ManagedJob,
    finishing_started_at: datetime | None,
    finishing_completed_at: datetime | None,
    include_finishing: bool,
) -> dict[str, Any]:
    status = job.status
    payment_received_at = job.payment_confirmed_at or job.accepted_at or job.created_at
    artwork_done_at = job.production_started_at
    artwork_done = bool(artwork_done_at) or status in _PRODUCTION_STATUSES
    printing_started_at = job.production_started_at
    printing_started = bool(printing_started_at) or status in _PRODUCTION_STATUSES
    if include_finishing:
        finishing_started = bool(finishing_started_at) or status in _FINISHING_STATUSES
        printing_done = finishing_started
        finishing_done_at = finishing_completed_at
        finishing_done = bool(finishing_done_at) or status in _READY_STATUSES
    else:
        finishing_started = False
        finishing_done_at = None
        finishing_done = bool(job.ready_at) or status in _READY_STATUSES
        printing_done = bool(job.ready_at) or status in _FINISHING_STATUSES or status in _READY_STATUSES
    qc_done_at = job.ready_at
    qc_done = bool(qc_done_at) or status in _READY_STATUSES
    delivered_at = job.delivered_at
    if delivered_at is None and status in _DELIVERED_STATUSES:
        delivered_at = job.completed_at or job.updated_at
    delivered = bool(delivered_at) or status in _DELIVERED_STATUSES
    return {
        "payment_received_at": payment_received_at,
        "artwork_done_at": artwork_done_at,
        "artwork_done": artwork_done,
        "printing_started_at": printing_started_at,
        "printing_started": printing_started,
        "printing_done": printing_done,
        "finishing_started_at": finishing_started_at,
        "finishing_started": finishing_started,
        "finishing_done_at": finishing_done_at,
        "finishing_done": finishing_done,
        "qc_done_at": qc_done_at,
        "qc_done": qc_done,
        "delivered_at": delivered_at,
        "completed_at": job.completed_at,
        "delivered": delivered,
        "completed": status == ManagedJobStatus.COMPLETED,
    }


def _remaining_sla_minutes(milestones: dict[str, Any]) -> int:
    production = STAGES_BY_KEY["production"].sla_working_hours
    production_step = production / 2
    remaining = Decimal("0")
    if not milestones["artwork_done"]:
        remaining += STAGES_BY_KEY["artwork_approval"].sla_working_hours
    if not milestones["printing_done"]:
        remaining += production_step
    if not milestones["finishing_done"]:
        remaining += production_step
    if not milestones["qc_done"]:
        remaining += STAGES_BY_KEY["qc"].sla_working_hours
    if not milestones["delivered"]:
        remaining += STAGES_BY_KEY["delivery"].sla_working_hours
    return int(remaining * 60)


def _last_updated_at(*, job: ManagedJob, stages: list[dict[str, Any]]) -> str:
    candidates = [job.updated_at]
    for stage in stages:
        for key in ("started_at", "completed_at"):
            value = _as_datetime(stage.get(key))
            if value is not None:
                candidates.append(value)
    latest = max((value for value in candidates if value is not None), default=timezone.now())
    return _iso(latest)


def _stage_note(*, current_key: str, finishing_labels: list[str], delivered: bool) -> str:
    """Plain words for the buyer, e.g. "Being laminated" (never shop identity)."""
    if delivered:
        return "Delivered"
    if current_key == "finishing":
        label = finishing_labels[0] if finishing_labels else ""
        lowered = label.lower()
        if "lamination" in lowered or "laminate" in lowered:
            return "Being laminated"
        if "cut" in lowered:
            return "Being cut"
        if "bind" in lowered or "saddle" in lowered or "stitch" in lowered:
            return "Being bound"
        if "fold" in lowered:
            return "Being folded"
        return "Finishing"
    return {
        "payment_received": "Payment received",
        "artwork_check": "Checking your artwork",
        "printing": "Printing",
        "quality_check": "Quality check",
        "out_for_delivery": "Out for delivery",
        "delivered": "Delivered",
    }.get(current_key, "In progress")


def _stage_number(current_key: str, stages: list[dict[str, Any]] | None = None) -> int:
    keys = [stage["key"] for stage in stages] if stages is not None else [key for key, _label in BUYER_STAGES]
    return keys.index(current_key) + 1 if current_key in keys else 1


def _buyer_state(*, is_late: bool, delivered: bool) -> str:
    if delivered:
        return "delivered"
    if is_late:
        return "late"
    return "on_track"


def _current_key(*, milestones: dict[str, Any], include_finishing: bool = True) -> str:
    if milestones["completed"]:
        return "delivered"
    if milestones["delivered"]:
        return "delivered"
    if milestones["qc_done"]:
        return "out_for_delivery"
    if include_finishing and milestones["finishing_started"]:
        return "finishing"
    if milestones["printing_started"]:
        if not include_finishing and milestones["printing_done"]:
            return "quality_check"
        return "printing"
    return "artwork_check"


def _buyer_stages(*, milestones: dict[str, Any], include_finishing: bool = True) -> list[dict[str, Any]]:
    current = _current_key(milestones=milestones, include_finishing=include_finishing)
    printing_started_at = milestones["printing_started_at"]
    finishing_started_at = milestones["finishing_started_at"]
    finishing_done_at = milestones["finishing_done_at"]
    ready_at = milestones["qc_done_at"]
    delivered_at = milestones["delivered_at"]
    rows: list[dict[str, Any]] = []

    def add(key: str, status: str, started_at=None, completed_at=None) -> None:
        rows.append(
            {
                "key": key,
                "label": dict(BUYER_STAGES)[key],
                "status": status,
                "started_at": _iso(started_at),
                "completed_at": _iso(completed_at),
            }
        )

    add("payment_received", "done", milestones["payment_received_at"], milestones["payment_received_at"])

    if milestones["artwork_done"]:
        add("artwork_check", "done", milestones["payment_received_at"], milestones["artwork_done_at"])
    else:
        add("artwork_check", "current" if current == "artwork_check" else "upcoming", milestones["payment_received_at"])

    if include_finishing:
        if milestones["finishing_started"] or milestones["finishing_done"]:
            add("printing", "done", printing_started_at, finishing_started_at or finishing_done_at)
        else:
            add("printing", "current" if current == "printing" else "upcoming", printing_started_at)

        if milestones["finishing_done"]:
            add("finishing", "done", finishing_started_at or finishing_done_at, finishing_done_at)
        else:
            add("finishing", "current" if current == "finishing" else "upcoming", finishing_started_at)
    else:
        if milestones["printing_done"]:
            add("printing", "done", printing_started_at, ready_at)
        else:
            add("printing", "current" if current == "printing" else "upcoming", printing_started_at)

    if milestones["qc_done"]:
        add("quality_check", "done", finishing_done_at or ready_at, ready_at)
    else:
        add("quality_check", "current" if current == "quality_check" else "upcoming")

    if milestones["delivered"]:
        add("out_for_delivery", "done", ready_at, delivered_at)
    else:
        add("out_for_delivery", "current" if current == "out_for_delivery" else "upcoming", ready_at)

    if milestones["completed"]:
        add("delivered", "done", delivered_at, milestones.get("completed_at"))
    elif milestones["delivered"]:
        add("delivered", "current", delivered_at)
    else:
        add("delivered", "upcoming")
    return rows


def _finishing_event_times(
    job: ManagedJob, events: Iterable[Any]
) -> tuple[list[datetime], list[datetime]]:
    """Earliest start and latest completion from printer finishing JobEvents."""
    event_list = list(events)
    reverted_ids: set[int] = set()
    for event in event_list:
        if getattr(event, "event", None) == "correction" and getattr(event, "references_id", None):
            metadata = event.metadata if isinstance(event.metadata, dict) else {}
            if metadata.get("revert"):
                reverted_ids.add(event.references_id)
    starts: list[datetime] = []
    completions: list[datetime] = []
    for event in event_list:
        if getattr(event, "id", None) in reverted_ids:
            continue
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        occurred_at = _as_datetime(getattr(event, "occurred_at", None))
        if occurred_at is None:
            continue
        printer_stage = str(metadata.get("printer_stage") or "")
        printer_action = str(metadata.get("printer_action") or "")
        if printer_stage.startswith("finishing:"):
            if printer_action == "completed" or getattr(event, "event", None) == "stage_completed":
                completions.append(occurred_at)
            elif printer_action == "started" or getattr(event, "event", None) == "stage_started":
                starts.append(occurred_at)
            continue
        # Legacy assignment-service events recorded finishing start metadata.
        legacy_start = _as_datetime(metadata.get("finishing_started_at"))
        if legacy_start is not None:
            starts.append(legacy_start)
    return starts, completions


def _finishing_started_at(job: ManagedJob, events: Iterable[Any]) -> datetime | None:
    starts, _completions = _finishing_event_times(job, events)
    return min(starts) if starts else None


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _as_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str) and value.strip():
        result = parse_datetime(value.strip())
    else:
        return None
    if result is None:
        return None
    if timezone.is_naive(result):
        return timezone.make_aware(result, dt_timezone.utc)
    return result


def _iso(value) -> str | None:
    parsed = _as_datetime(value)
    return parsed.isoformat() if parsed is not None else None
