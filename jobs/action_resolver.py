"""Single source of truth for "who has the ball" on a managed job.

Law 6.4 / 10.1: every job exposes exactly one current owner and one next
action. This module is the only place that derives them; views and serializers
only project the result per role. It reuses the existing ManagedJob status
machine (no parallel status system) and the existing timing/ownership helpers.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from jobs.choices import JobAssignmentStatus, ManagedJobStatus
from jobs.models import ManagedJob
from jobs.artwork_workflow import artwork_satisfied, artwork_payment_block_reason
from jobs.stage_mapping import canonical_stage_for_job, stage_label as canonical_stage_label

BUYER = "buyer"
MANAGER = "manager"
PRINTER = "printer"
NONE = "none"

STATUS_LABELS = {
    ManagedJobStatus.DRAFT: "Draft",
    ManagedJobStatus.QUOTED: "Quote sent",
    ManagedJobStatus.AWAITING_PAYMENT: "Awaiting payment",
    ManagedJobStatus.PAYMENT_CONFIRMED: "Payment confirmed",
    ManagedJobStatus.ASSIGNED: "Assigned",
    ManagedJobStatus.IN_PRODUCTION: "In production",
    ManagedJobStatus.FINISHING: "Finishing",
    ManagedJobStatus.READY: "Ready",
    ManagedJobStatus.DELIVERED: "Delivered",
    ManagedJobStatus.COMPLETED: "Completed",
    ManagedJobStatus.DISPUTED: "Disputed",
    ManagedJobStatus.CANCELLED: "Cancelled",
}

# Who is responsible for the job in each explicit state.
_STATUS_OWNER = {
    ManagedJobStatus.DRAFT: BUYER,
    ManagedJobStatus.QUOTED: BUYER,
    ManagedJobStatus.AWAITING_PAYMENT: BUYER,
    ManagedJobStatus.PAYMENT_CONFIRMED: MANAGER,
    ManagedJobStatus.ASSIGNED: MANAGER,
    ManagedJobStatus.IN_PRODUCTION: PRINTER,
    ManagedJobStatus.FINISHING: PRINTER,
    ManagedJobStatus.READY: MANAGER,
    ManagedJobStatus.DELIVERED: BUYER,
    ManagedJobStatus.COMPLETED: NONE,
    ManagedJobStatus.DISPUTED: NONE,
    ManagedJobStatus.CANCELLED: NONE,
}

# The artwork step transfers responsibility: once artwork is satisfied, the
# manager owns the approval/forward step; once a claim is pending, the manager
# owns the acceptance step too.
def _active_assignment(job: ManagedJob):
    cache = getattr(job, "_prefetched_objects_cache", None)
    if isinstance(cache, dict) and "assignments" in cache:
        active = [
            row
            for row in cache["assignments"]
            if getattr(row, "reassigned_from_id", None) is None
            and row.status
            not in [JobAssignmentStatus.REJECTED, JobAssignmentStatus.CANCELLED]
        ]
        return max(active, key=lambda row: int(getattr(row, "id", 0) or 0)) if active else None
    return (
        job.assignments.filter(reassigned_from__isnull=True)
        .exclude(status__in=[JobAssignmentStatus.REJECTED, JobAssignmentStatus.CANCELLED])
        .order_by("-id")
        .first()
    )


def _artwork_workflow_state(job: ManagedJob) -> dict:
    """Existing artwork workflow fields without adding a query or model."""
    meta = getattr(job, "workflow_metadata", None)
    raw = meta.get("artwork_workflow") if isinstance(meta, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    file_present = _artwork_file_present(job)
    source = str(raw.get("source") or "").strip()
    if source not in {"buyer_upload", "manager_holds"}:
        source = "buyer_upload" if file_present else ""
    review_state = str(raw.get("review_state") or "pending").strip().lower()
    if review_state not in {"pending", "approved", "changes_requested"}:
        review_state = "pending"
    claim_state = str(raw.get("claim_state") or "none").strip().lower()
    if claim_state not in {"none", "claimed", "accepted", "declined"}:
        claim_state = "none"
    return {
        "source": source or None,
        "claim_state": claim_state,
        "review_state": review_state,
        "file_present": file_present,
        "raw": raw,
    }


def _status_owner(job: ManagedJob) -> str:
    status = getattr(job, "status", None)
    owner = _STATUS_OWNER.get(status, NONE)
    if status in (ManagedJobStatus.PAYMENT_CONFIRMED, ManagedJobStatus.ASSIGNED):
        if not _artwork_satisfied(job):
            # Law 7.2: manager owns the artwork step while a buyer claim or
            # an uploaded file is awaiting their review; otherwise the buyer
            # must upload/replace/claim the artwork.
            artwork = _artwork_workflow_state(job)
            if artwork["claim_state"] == "claimed":
                return MANAGER
            if artwork["file_present"] and artwork["review_state"] != "changes_requested":
                return MANAGER
            return BUYER
        confirmation_state = _artwork_confirmation_state(job)
        if confirmation_state in ("requested", "rejected"):
            return BUYER  # buyer must approve/re-upload
        if status == ManagedJobStatus.ASSIGNED:
            assignment = _active_assignment(job)
            if job.assigned_shop_id and assignment and assignment.status in {
                JobAssignmentStatus.PENDING,
                JobAssignmentStatus.ACCEPTED,
                JobAssignmentStatus.IN_PRODUCTION,
                JobAssignmentStatus.FINISHING,
            }:
                # Dispatch transferred the ball: the shop must accept/print.
                return PRINTER
        return MANAGER  # manager checks/forwards or dispatches
    if status == ManagedJobStatus.FINISHING and _waits_for_quality_check(job):
        return MANAGER  # the work is finished; the manager inspects it
    if status == ManagedJobStatus.READY and getattr(job, "physical_dispatched_at", None):
        # Physical dispatch is recorded but the job is not delivered: the
        # buyer now owns receipt confirmation with the handover code.
        return BUYER
    return owner


def _artwork_satisfied(job: ManagedJob) -> bool:
    try:
        from jobs.artwork_workflow import artwork_satisfied

        return bool(artwork_satisfied(job))
    except Exception:  # pragma: no cover
        return bool(getattr(job, "artwork_uploaded", False))


def _artwork_confirmation_state(job: ManagedJob) -> str:
    meta = getattr(job, "workflow_metadata", None)
    if not isinstance(meta, dict):
        return "not_required"
    payload = meta.get("artwork_confirmation")
    if not isinstance(payload, dict):
        return "not_required"
    return str(payload.get("state") or "not_required")


def _artwork_satisfied_flag(job: ManagedJob) -> bool:
    return bool(getattr(job, "artwork_uploaded", False)) or _artwork_satisfied(job)


def _assignment_id(job: ManagedJob):
    assignment = _active_assignment(job)
    return getattr(assignment, "id", None)


def _printer_next_action(job: ManagedJob) -> dict:
    """The printer workflow's real next step, if this job has an active assignment."""
    assignment = _active_assignment(job)
    if assignment is None:
        return {}
    try:
        from jobs.printer_workflow import build_printer_progress

        return build_printer_progress(assignment).get("next_action") or {}
    except Exception:  # pragma: no cover - projection must never crash
        return {}


def _waits_for_quality_check(job: ManagedJob) -> bool:
    from jobs.printer_workflow import waits_for_manager

    return waits_for_manager(job, str(_printer_next_action(job).get("stage_key") or ""))


def _role_for_owner(owner: str, viewer_role: str) -> str:
    owner = (owner or "").strip().lower()
    if viewer_role == BUYER:
        # The buyer's contract is with their manager, never the production shop.
        if owner in (MANAGER, PRINTER):
            return MANAGER
        if owner == BUYER:
            return BUYER
        return NONE
    if owner in (BUYER, MANAGER, PRINTER):
        return owner
    return NONE


def _artwork_file_present(job: ManagedJob) -> bool:
    try:
        from jobs.choices import JobFileStatus, JobFileType

        cache = getattr(job, "_prefetched_objects_cache", None)
        if isinstance(cache, dict) and "job_files" in cache:
            return any(
                row.file_type in [JobFileType.ARTWORK, JobFileType.CUSTOMER_UPLOAD]
                and row.status != JobFileStatus.REPLACED
                for row in cache["job_files"]
            )
        return job.job_files.filter(
            file_type__in=[JobFileType.ARTWORK, JobFileType.CUSTOMER_UPLOAD],
        ).exclude(status=JobFileStatus.REPLACED).exists()
    except Exception:
        return False


def _next_action_key(stage_key: str, owner_role: str, job: ManagedJob, viewer_role: str) -> str:
    if owner_role == NONE or owner_role != viewer_role:
        return "none"
    if (
        owner_role == PRINTER
        and viewer_role == PRINTER
        and stage_key in (
            ManagedJobStatus.ASSIGNED,
            ManagedJobStatus.IN_PRODUCTION,
            ManagedJobStatus.FINISHING,
        )
    ):
        # printer_workflow.py is the authority for the printer's real stage
        # and action. The assignment status says "accepted" for the whole run,
        # so it cannot decide between artwork check, printing, finishing and
        # QC on its own. The action field distinguishes "Start printing" from
        # the in-progress "Printing done" step.
        printer_action = _printer_next_action(job)
        printer_stage = str(printer_action.get("stage_key") or "")
        printer_step = str(printer_action.get("action") or "").lower()
        if printer_stage == "accept":
            return "accept_job"
        if printer_stage == "printing":
            return "advance_production" if printer_step == "completed" else "start_printing"
        if printer_stage.startswith("finishing:"):
            return "advance_production"
        if printer_stage == "quality_check":
            return "pass_qc"  # only on a job without a manager
        if printer_stage == "ready_for_dispatch":
            # Trace: record_dispatch is the dispatch-only action — it records
            # the parcel handover (and the handover code that travels with
            # it) WITHOUT marking the job delivered; the buyer completes the
            # job by entering that code. The legacy mark_dispatched action
            # (which also marks delivered) remains accepted by the card
            # endpoint for older callers, but is no longer offered.
            return "record_dispatch"
        if printer_stage == "artwork_check":
            return "advance_production"
        if printer_stage and printer_step != "none":
            return "advance_production"
        if stage_key in (ManagedJobStatus.IN_PRODUCTION, ManagedJobStatus.FINISHING):
            return "advance_production"
        return "none"
    if stage_key in (ManagedJobStatus.DRAFT, ManagedJobStatus.QUOTED, ManagedJobStatus.AWAITING_PAYMENT):
        return "accept_quote" if owner_role == BUYER else "prepare_quote"
    if stage_key in (ManagedJobStatus.PAYMENT_CONFIRMED, ManagedJobStatus.ASSIGNED):
        if owner_role == BUYER:
            if not _artwork_satisfied_flag(job):
                # Buyer ownership here means no file is awaiting manager
                # review and no claim is pending: upload/replace is required.
                return "upload_artwork"
            if _artwork_confirmation_state(job) == "requested":
                return "approve_artwork"
            if _artwork_confirmation_state(job) == "rejected":
                return "upload_artwork"
            return "none"
        if owner_role == MANAGER:
            if not _artwork_satisfied_flag(job):
                artwork = _artwork_workflow_state(job)
                if artwork["claim_state"] == "claimed":
                    # Accept/decline claim is a detail action; attention adds
                    # the role-scoped reason for it.
                    return "none"
                if artwork["file_present"] and artwork["review_state"] != "changes_requested":
                    return "review_artwork"
                return "none"
            if _artwork_confirmation_state(job) in ("requested", "rejected"):
                return "none"  # waiting on the buyer
            assignment = _active_assignment(job)
            if assignment is not None:
                return "none"  # dispatch already handed the job to the printer
            if getattr(job, "assignment_status", None) == "reassignment_required":
                return "reassign_job"
            return "dispatch_job"
        if owner_role == PRINTER:
            return "none"
        return "none"
    if stage_key in (ManagedJobStatus.IN_PRODUCTION, ManagedJobStatus.FINISHING):
        if owner_role == PRINTER:
            return "advance_production"
        if owner_role == MANAGER:
            return "pass_qc"
        return "none"
    if stage_key == ManagedJobStatus.READY:
        if owner_role == BUYER:
            # Prompt 7: the buyer can only confirm receipt after dispatch,
            # with the handover code that travels with the parcel. Ownership
            # reaches the buyer once physical dispatch is recorded.
            return "confirm_delivery" if getattr(job, "physical_dispatched_at", None) else "none"
        if owner_role == PRINTER:
            return "record_dispatch"
        if owner_role == MANAGER:
            return "record_dispatch"
        return "none"
    if stage_key == ManagedJobStatus.DELIVERED:
        if owner_role == BUYER:
            return "confirm_delivery"
        return "none"
    return "none"


def _next_action_label(key: str, status: str | None = None, viewer_role: str = "") -> str:
    if key == "none":
        if viewer_role == BUYER and status in (
            ManagedJobStatus.ASSIGNED,
            ManagedJobStatus.IN_PRODUCTION,
            ManagedJobStatus.FINISHING,
            ManagedJobStatus.READY,
        ):
            return "Your manager is running production"
        if viewer_role == MANAGER and status in (
            ManagedJobStatus.PAYMENT_CONFIRMED,
        ):
            return "Waiting on the buyer"
        if viewer_role == MANAGER and status in (
            ManagedJobStatus.ASSIGNED,
            ManagedJobStatus.IN_PRODUCTION,
            ManagedJobStatus.FINISHING,
        ):
            return "Waiting on the printer"
        if viewer_role == PRINTER and status in (
            ManagedJobStatus.DRAFT,
            ManagedJobStatus.QUOTED,
            ManagedJobStatus.AWAITING_PAYMENT,
        ):
            return "Waiting on the buyer"
        if viewer_role == PRINTER and status == ManagedJobStatus.FINISHING:
            return "Waiting for the manager's quality check"
        return "No action needed"
    return {
        "accept_quote": "Accept the quote and pay",
        "prepare_quote": "Prepare and send the quote",
        "upload_artwork": "Upload your artwork",
        "approve_artwork": "Approve the artwork",
        "review_artwork": "Approve the artwork",
        "dispatch_job": "Assign a production printer",
        "reassign_job": "Reassign a production printer",
        "accept_job": "Accept the job",
        "start_printing": "Start printing",
        "advance_production": "Advance the production stage",
        "pass_qc": "Approve the quality check",
        "confirm_delivery": "I received it",
        "coordinate_delivery": "Coordinate delivery",
        "mark_dispatched": "Mark dispatched",
        "record_dispatch": "Mark dispatched",
    }.get(key, "No action needed")


def _target_route(key: str, job: ManagedJob, viewer_role: str) -> str | None:
    job_id = job.id
    request_id = getattr(job, "source_quote_request_id", None)
    assignment_id = _assignment_id(job)
    if key == "accept_quote":
        return f"/app/buyer/orders/{request_id}?type=request" if request_id else "/app/buyer"
    if key in ("upload_artwork", "approve_artwork", "confirm_delivery"):
        return f"/app/buyer/orders/{job_id}"
    if key == "record_dispatch":
        if viewer_role == PRINTER:
            return f"/app/printer/jobs/{assignment_id}" if assignment_id else "/app/printer"
        return f"/app/manager/jobs/{job_id}"
    if key in (
        "prepare_quote",
        "review_artwork",
        "dispatch_job",
        "reassign_job",
        "coordinate_delivery",
    ) or (key == "pass_qc" and viewer_role == MANAGER):
        return f"/app/manager/jobs/{job_id}"
    if key in ("accept_job", "start_printing", "advance_production", "pass_qc", "mark_dispatched"):
        return f"/app/printer/jobs/{assignment_id}" if assignment_id else "/app/printer"
    return None


def _overdue_level(due_at, now) -> str:
    if due_at is None:
        return "none"
    remaining = (due_at - now).total_seconds() / 60.0
    if remaining <= 0:
        return "late"
    if remaining <= 24 * 60:
        return "warn"
    return "none"


_ACTION_EXPLANATIONS = {
    "accept_quote": "Review the manager-approved quote, then accept it to unlock payment.",
    "prepare_quote": "Your itemised quote is ready to send. It locks once sent.",
    "upload_artwork": "Attach your print-ready file, or tick that your manager already has it.",
    "approve_artwork": "Check bleed, resolution and colour, then approve or request changes.",
    "review_artwork": "Check bleed, resolution and colour, then approve or request changes.",
    "dispatch_job": "Choose the production shop and dispatch the job.",
    "reassign_job": "Choose a new production shop and dispatch the job again.",
    "accept_job": "A production request is waiting for your shop.",
    "start_printing": "Everything is checked — put the job on press.",
    "advance_production": "Mark the next production stage as complete.",
    "pass_qc": "Compare the finished work with the artwork and the order, then approve it or send it back.",
    "confirm_delivery": "Got your print? Enter the handover code that came with it to complete the job.",
    "coordinate_delivery": "Hand to the rider or courier, add the handover code and mark it dispatched.",
    "mark_dispatched": "Add the handover code that goes with the parcel, then mark it dispatched.",
    "record_dispatch": "Hand the finished parcel to the rider or courier. This records dispatch only — the buyer confirms receipt with the handover code to complete the job.",
}


def _waiting_label(owner_role: str, viewer_role: str) -> str:
    if owner_role == viewer_role and owner_role != NONE:
        return "Waiting on you"
    if owner_role == BUYER:
        return "Waiting on the buyer"
    if owner_role == MANAGER:
        return "Waiting on your manager" if viewer_role == BUYER else "Waiting on the manager"
    if owner_role == PRINTER:
        return "Waiting on the printer"
    return "Waiting on Printy"


def _phase_for_status(status: str | None) -> str:
    if status in (
        ManagedJobStatus.DRAFT,
        ManagedJobStatus.QUOTED,
        ManagedJobStatus.AWAITING_PAYMENT,
        ManagedJobStatus.PAYMENT_CONFIRMED,
    ):
        return "quote"
    if status in (ManagedJobStatus.COMPLETED, ManagedJobStatus.DELIVERED):
        return "outcome"
    return "production"


HANDOVER_CODE_ACTIONS = frozenset({"confirm_delivery"})


def _action_params(key: str, job: ManagedJob, owner_role: str) -> dict[str, Any]:
    """Small, non-sensitive parameter bag for the one primary action."""
    params: dict[str, Any] = {"job_id": job.id}
    request_id = getattr(job, "source_quote_request_id", None)
    assignment_id = _assignment_id(job)
    if key == "accept_quote" and request_id:
        params["request_id"] = request_id
    if key in {
        "accept_job",
        "start_printing",
        "advance_production",
        "pass_qc",
        "mark_dispatched",
        "record_dispatch",
    } and assignment_id:
        params["assignment_id"] = assignment_id
    if key == "pass_qc":
        params["printer_stage"] = "quality_check"
    if key in HANDOVER_CODE_ACTIONS:
        # The client must send ``handover_code`` with this action.
        params["requires_handover_code"] = True
    if owner_role:
        params["owner_role"] = owner_role
    return params


def resolve_next_step(job: ManagedJob, viewer_role: str) -> dict[str, Any]:
    """Return the single owner + next action for a job, role-aware."""
    now = timezone.now()
    status = getattr(job, "status", None)
    owner_role = _role_for_owner(_status_owner(job), viewer_role)
    key = _next_action_key(status, owner_role, job, viewer_role)
    # Terminal states: no further action for anyone except buyer confirming
    # delivery of a delivered job.
    if status in (ManagedJobStatus.COMPLETED, ManagedJobStatus.CANCELLED, ManagedJobStatus.DISPUTED):
        key = "none"
    if status == ManagedJobStatus.DELIVERED and viewer_role == BUYER:
        key = "confirm_delivery"
    is_mine = owner_role == viewer_role and owner_role != NONE and key != "none"
    completed = status == ManagedJobStatus.COMPLETED
    printer_action = _printer_next_action(job) if viewer_role == PRINTER else {}
    label = _next_action_label(key, status, viewer_role)
    if key != "none" and viewer_role == PRINTER:
        if key in ("mark_dispatched", "record_dispatch"):
            # The next physical step is dispatch, not just advancing a stage.
            label = _next_action_label(key, status, viewer_role)
        elif printer_action.get("label"):
            label = str(printer_action["label"])
    headline = ("Your job is complete." if viewer_role == BUYER else "Job completed") if completed else label
    explanation = (
        "Payout released per the escrow rules."
        if completed
        else _ACTION_EXPLANATIONS.get(key, "This step is waiting.")
    )
    reassurance = (
        "No payment here — your money stays in escrow until you confirm delivery"
        if viewer_role == BUYER
        else "Every step is timestamped and visible to the job's parties"
    )
    canonical_stage = canonical_stage_for_job(job)
    return {
        "current_stage": status,
        "stage_label": STATUS_LABELS.get(status, str(status or "")),
        "canonical_stage": canonical_stage,
        "canonical_stage_label": canonical_stage_label(canonical_stage),
        "owner_role": owner_role,
        "is_mine": is_mine,
        "next_action": {
            "key": key,
            "label": label,
            "target": _target_route(key, job, viewer_role),
            "actor": owner_role,
            "params": _action_params(key, job, owner_role),
        },
        "due_at": getattr(job, "due_date", None),
        "waiting_since": getattr(job, "updated_at", None) or getattr(job, "created_at", None),
        "overdue_level": _overdue_level(getattr(job, "due_date", None), now),
        "payment_confirmed": bool(getattr(job, "payment_confirmed", False)),
        "artwork_satisfied": _artwork_satisfied_flag(job),
        "artwork_confirmation_state": _artwork_confirmation_state(job),
        "headline": headline,
        "explanation": explanation,
        "reassurance": reassurance,
        "waiting_label": None if completed else _waiting_label(owner_role, viewer_role),
        "phase": _phase_for_status(status),
        "completed": completed,
    }
