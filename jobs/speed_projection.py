"""Buyer-safe speed carry-through and manager quality-check projection.

Both helpers are read-only projections of existing rows:
- ``job_speed_payload`` carries the frozen speed choice (label/time only, never
  cost, uplift or margin) from the accepted quote/request to the job card and
  the buyer tracking page.
- ``job_quality_check_payload`` exposes the manager quality gate (state,
  who it waits on, blockers, whether the manager can approve) so every role's
  card shows the same server-computed gate.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.printer_workflow import QUALITY_CHECK, build_printer_progress

PAID_PAYMENT_STATUSES = {
    ManagedJobPaymentStatus.CONFIRMED,
    ManagedJobPaymentStatus.RELEASE_READY,
    ManagedJobPaymentStatus.PAYOUT_ON_HOLD,
    ManagedJobPaymentStatus.RELEASED,
}

PRE_PRODUCTION_STATUSES = {
    ManagedJobStatus.DRAFT,
    ManagedJobStatus.QUOTED,
    ManagedJobStatus.AWAITING_PAYMENT,
    ManagedJobStatus.PAYMENT_CONFIRMED,
}

QC_STATE_LABELS = {
    "not_required": "No manager check on this job",
    "not_started": "Quality check starts after printing",
    "waiting_for_printer": "Printer is still working",
    "waiting_for_manager": "Waiting for the manager's quality check",
    "passed": "Quality check passed",
}


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _public_speed(raw: dict[str, Any]) -> dict[str, Any] | None:
    key = str(raw.get("key") or "").strip().lower()
    if not key:
        return None
    return {
        "key": key,
        "label": raw.get("label") or key.title(),
        "turnaround_hours": raw.get("turnaround_hours"),
        "ready_by": _iso(raw.get("ready_by")),
        "ready_label": raw.get("ready_label") or "",
        "is_estimate": True,
    }


def job_speed_payload(job) -> dict[str, Any] | None:
    """The frozen speed choice on a job: label and timeline only, never money."""
    from quotes.speed_offer import buyer_speed_from_snapshot

    quote = getattr(job, "source_quote", None)
    if quote is not None:
        speed = buyer_speed_from_snapshot(getattr(quote, "response_snapshot", None))
        if speed and speed.get("key"):
            return {
                "key": str(speed["key"]).strip().lower(),
                "label": speed.get("label") or str(speed["key"]).title(),
                "turnaround_hours": speed.get("turnaround_hours"),
                "ready_by": _iso(speed.get("ready_by")),
                "ready_label": speed.get("ready_label") or "",
                "is_estimate": True,
            }

    request = getattr(job, "source_quote_request", None)
    if request is None and quote is not None:
        request = getattr(quote, "quote_request", None)
    snapshot = getattr(request, "speed_snapshot", None) if request is not None else None
    if isinstance(snapshot, dict) and snapshot:
        tier = snapshot.get("tier") if isinstance(snapshot.get("tier"), dict) else {}
        return _public_speed(
            {
                "key": tier.get("key") or snapshot.get("key") or getattr(request, "speed_tier", ""),
                "label": tier.get("label") or snapshot.get("label"),
                "turnaround_hours": snapshot.get("turnaround_hours"),
                "ready_by": snapshot.get("ready_by"),
                "ready_label": snapshot.get("ready_label"),
            }
        )

    key = str(
        getattr(job, "speed_tier", "") or getattr(request, "speed_tier", "") or ""
    ).strip().lower()
    if not key:
        return None
    try:
        from services.pricing.speed_config import buyer_speed_label

        label = buyer_speed_label(key)
    except Exception:  # pragma: no cover - label fallback must never fail the card
        label = key.title()
    return _public_speed({"key": key, "label": label})


def _active_assignment(job):
    from jobs.choices import JobAssignmentStatus
    from jobs.models import JobAssignment

    return (
        JobAssignment.objects.filter(managed_job=job, reassigned_from__isnull=True)
        .exclude(status__in=[JobAssignmentStatus.REJECTED, JobAssignmentStatus.CANCELLED])
        .order_by("-id")
        .first()
    )


def job_quality_check_payload(
    job,
    *,
    viewer_role: str = "manager",
    problem: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Server-computed manager quality gate for one job.

    Without a manager on the job the printer checks its own work (state
    ``not_required``). With a manager, work can only leave production after the
    manager approves the quality check (:func:`approve_quality_check`).
    """
    if getattr(job, "broker_id", None) is None:
        return {
            "required": False,
            "state": "not_required",
            "label": QC_STATE_LABELS["not_required"],
            "waiting_on": "none",
            "printer_finished": None,
            "manager_approved": None,
            "passed_at": None,
            "blockers": [],
            "action_code": None,
            "can_approve": False,
        }

    assignment = _active_assignment(job)
    printer_finished = False
    manager_approved = False
    passed_at = None
    current_stage = ""

    if assignment is not None:
        assignment.managed_job = job
        progress = build_printer_progress(assignment)
        stages = progress.get("stages") or []
        qc_stage = next((stage for stage in stages if stage.get("key") == QUALITY_CHECK), None)
        current_stage = str(progress.get("current_stage") or "")
        qc_state = str((qc_stage or {}).get("state") or "")
        printer_finished = qc_state in {"current", "in_progress", "done"}
        manager_approved = qc_state == "done"
        passed_at = (qc_stage or {}).get("completed_at") if manager_approved else None

    status = str(getattr(job, "status", "") or "")
    paid = str(getattr(job, "payment_status", "") or "") in PAID_PAYMENT_STATUSES
    problem = problem if problem is not None else {}
    issue_open = bool(problem and problem.get("kind") == "production")

    blockers: list[dict[str, str]] = []
    if issue_open:
        blockers.append(
            {
                "code": "production_issue_open",
                "label": "A production issue is open. Decide it before approving the quality check.",
            }
        )

    if manager_approved:
        state = "passed"
        waiting_on = "none"
    elif current_stage == QUALITY_CHECK or (printer_finished and not manager_approved):
        state = "waiting_for_manager"
        waiting_on = "manager"
        if not issue_open:
            blockers.append(
                {
                    "code": "quality_check_pending",
                    "label": "The manager has not approved the finished work yet.",
                }
            )
    elif not paid or status in PRE_PRODUCTION_STATUSES or assignment is None:
        state = "not_started"
        waiting_on = "none" if status in {ManagedJobStatus.CANCELLED, ManagedJobStatus.DISPUTED} else "printer"
    elif status in {ManagedJobStatus.CANCELLED}:
        state = "not_started"
        waiting_on = "none"
    else:
        state = "waiting_for_printer"
        waiting_on = "printer"

    if status == ManagedJobStatus.DISPUTED:
        blockers.append(
            {
                "code": "dispute_open",
                "label": "A dispute is open on this job. Quality approval is paused.",
            }
        )

    can_approve = (
        viewer_role in {"manager", "admin"}
        and state == "waiting_for_manager"
        and not issue_open
        and status != ManagedJobStatus.DISPUTED
    )
    return {
        "required": True,
        "state": state,
        "label": QC_STATE_LABELS[state],
        "waiting_on": waiting_on,
        "printer_finished": printer_finished,
        "manager_approved": manager_approved,
        "passed_at": passed_at,
        "blockers": blockers,
        "action_code": "pass_qc" if can_approve else None,
        "can_approve": can_approve,
    }
