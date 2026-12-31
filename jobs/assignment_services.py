"""Assignment action helpers for managed production workflow."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils import timezone

from jobs.audit_services import (
    EVENT_ASSIGNMENT_STATUS_CHANGED,
    EVENT_ISSUE_RAISED,
    record_job_status_event,
)
from jobs.choices import (
    JobAssignmentStatus,
    ManagedJobAssignmentStatus,
    ManagedJobExceptionStatus,
    ManagedJobStatus,
)
from jobs.models import JobAssignment, JobEvent, ManagedJob
from jobs.payment_services import initialize_settlement_for_managed_job
from jobs.timing_services import (
    assert_due_date_for_production,
    record_job_event,
    sync_job_timing,
)
from notifications.models import Notification
from notifications.services import notify_quote_event
from production.models import ProductionOrder


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sync_production_order_status(*, assignment: JobAssignment, status: str) -> None:
    production_order = assignment.production_order
    if production_order is None:
        return

    update_fields = ["updated_at"]
    if status == JobAssignmentStatus.ACCEPTED and production_order.status != ProductionOrder.PENDING:
        production_order.status = ProductionOrder.PENDING
        update_fields.append("status")
    elif status == JobAssignmentStatus.IN_PRODUCTION and production_order.status != ProductionOrder.IN_PROGRESS:
        production_order.status = ProductionOrder.IN_PROGRESS
        update_fields.append("status")
    elif status == JobAssignmentStatus.FINISHING and production_order.status != ProductionOrder.IN_PROGRESS:
        production_order.status = ProductionOrder.IN_PROGRESS
        update_fields.append("status")
    elif status == JobAssignmentStatus.READY and production_order.status != ProductionOrder.READY:
        production_order.status = ProductionOrder.READY
        update_fields.append("status")
    elif status == JobAssignmentStatus.COMPLETED:
        if production_order.status != ProductionOrder.COMPLETED:
            production_order.status = ProductionOrder.COMPLETED
            update_fields.append("status")
        if production_order.completed_at is None:
            production_order.completed_at = timezone.now()
            update_fields.append("completed_at")
    elif status == JobAssignmentStatus.REJECTED and production_order.status != ProductionOrder.PENDING:
        production_order.status = ProductionOrder.PENDING
        update_fields.append("status")
    elif status == JobAssignmentStatus.CANCELLED and production_order.status != ProductionOrder.CANCELLED:
        production_order.status = ProductionOrder.CANCELLED
        update_fields.append("status")

    if len(update_fields) > 1:
        production_order.save(update_fields=update_fields)


def _ensure_current_status(*, assignment: JobAssignment, allowed: set[str], action: str) -> None:
    if assignment.status not in allowed:
        allowed_labels = ", ".join(sorted(allowed))
        raise ValueError(f"Cannot {action} from '{assignment.status}'. Allowed states: {allowed_labels}.")
    _ensure_no_dispute(assignment.managed_job)


def _ensure_no_dispute(managed_job: ManagedJob) -> None:
    """An open dispute pauses the job. A step here would also overwrite ``disputed``."""
    if managed_job.dispute_open or managed_job.status == ManagedJobStatus.DISPUTED:
        raise ValueError("A dispute is open on this job. Printy decides how it goes on.")


def _notify_progress(*, assignment: JobAssignment, actor, message: str) -> None:
    managed_job = assignment.managed_job
    recipients = [managed_job.broker, managed_job.client]
    for recipient in recipients:
        if recipient and getattr(recipient, "id", None) != getattr(actor, "id", None):
            notify_quote_event(
                recipient=recipient,
                notification_type=Notification.JOB_STATUS_UPDATED,
                message=message,
                object_type="managed_job",
                object_id=managed_job.id,
                actor=actor,
            )


def _transition_assignment(
    *,
    assignment: JobAssignment,
    actor=None,
    status: str,
    managed_status: str,
    managed_assignment_status: str,
    summary: str,
    note: str = "",
    exception_status: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> JobAssignment:
    update_fields = ["status", "updated_at"]
    assignment.status = status
    snapshot = {
        **_as_dict(assignment.operational_snapshot),
        "last_action_note": note,
        "last_action_status": status,
        "last_action_at": timezone.now().isoformat(),
    }
    assignment.operational_snapshot = snapshot
    update_fields.append("operational_snapshot")
    if status == JobAssignmentStatus.ACCEPTED and assignment.accepted_at is None:
        assignment.accepted_at = timezone.now()
        update_fields.append("accepted_at")
    if status == JobAssignmentStatus.REJECTED:
        assignment.rejected_at = timezone.now()
        update_fields.append("rejected_at")
    assignment.save(update_fields=update_fields)

    managed_job = assignment.managed_job
    managed_update_fields = ["status", "assignment_status", "updated_at"]
    managed_job.status = managed_status
    managed_job.assignment_status = managed_assignment_status
    if exception_status and managed_job.exception_status != exception_status:
        managed_job.exception_status = exception_status
        managed_update_fields.append("exception_status")
    if status == JobAssignmentStatus.ACCEPTED and managed_job.assigned_at is None:
        managed_job.assigned_at = timezone.now()
        managed_update_fields.append("assigned_at")
    if status == JobAssignmentStatus.IN_PRODUCTION and managed_job.production_started_at is None:
        managed_job.production_started_at = timezone.now()
        managed_update_fields.append("production_started_at")
    if status == JobAssignmentStatus.READY and managed_job.ready_at is None:
        managed_job.ready_at = timezone.now()
        managed_update_fields.append("ready_at")
    if status == JobAssignmentStatus.COMPLETED and managed_job.completed_at is None:
        managed_job.completed_at = timezone.now()
        managed_update_fields.append("completed_at")
    managed_job.save(update_fields=managed_update_fields)

    _sync_production_order_status(assignment=assignment, status=status)
    record_job_status_event(
        managed_job=managed_job,
        assignment=assignment,
        actor=actor,
        event_type=EVENT_ASSIGNMENT_STATUS_CHANGED,
        summary=summary,
        metadata={"status": status, "note": note, **(metadata or {})},
    )
    # Law 6.3/6.4: every transition appends an immutable job event and refreshes
    # the current stage/owner so "who has the ball" is always accurate.
    sync_job_timing(managed_job)
    stage_event = JobEvent.HANDOFF if status in {
        JobAssignmentStatus.ACCEPTED,
        JobAssignmentStatus.READY,
    } else JobEvent.STAGE_STARTED
    record_job_event(
        managed_job=managed_job,
        stage=managed_job.current_stage,
        event=stage_event,
        actor=actor,
        actor_role=managed_job.stage_owner,
        source=JobEvent.SOURCE_PRINTER,
        metadata={"status": status, "note": note, "summary": summary, **(metadata or {})},
    )
    return assignment


@transaction.atomic
def accept_assignment(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    _ensure_current_status(assignment=assignment, allowed={JobAssignmentStatus.PENDING}, action="accept assignment")
    assignment = _transition_assignment(
        assignment=assignment,
        actor=actor,
        status=JobAssignmentStatus.ACCEPTED,
        managed_status=ManagedJobStatus.ASSIGNED,
        managed_assignment_status=ManagedJobAssignmentStatus.ASSIGNED,
        summary="Assignment accepted.",
        note=note,
    )
    _notify_progress(assignment=assignment, actor=actor, message=f"{assignment.managed_job.managed_reference or 'Managed job'} was accepted by production.")
    from notifications.fanout import emit_event, resolve_actions

    emit_event(
        "printer_accepted",
        managed_job=assignment.managed_job,
        actor=actor,
        extra={"assignment_id": assignment.id, "cycle": f"accept:{assignment.id}"},
    )
    resolve_actions(assignment.managed_job, ["accept_job"], user=actor)
    return assignment


@transaction.atomic
def reject_assignment(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    _ensure_current_status(
        assignment=assignment,
        allowed={JobAssignmentStatus.PENDING, JobAssignmentStatus.ACCEPTED},
        action="reject assignment",
    )
    assignment = _transition_assignment(
        assignment=assignment,
        actor=actor,
        status=JobAssignmentStatus.REJECTED,
        managed_status=ManagedJobStatus.PAYMENT_CONFIRMED,
        managed_assignment_status=ManagedJobAssignmentStatus.REASSIGNMENT_REQUIRED,
        exception_status=ManagedJobExceptionStatus.OPS_REVIEW,
        summary="Assignment rejected.",
        note=note,
    )
    # The job goes back to the manager's dispatch queue. Clearing the dispatch
    # stamp and the shop link is what makes the "Assign a printer" step active
    # again; the rejected assignment row and its event log stay as evidence.
    managed_job = assignment.managed_job
    managed_job.dispatched_at = None
    managed_job.dispatched_by = None
    managed_job.assigned_shop = None
    managed_job.save(update_fields=["dispatched_at", "dispatched_by", "assigned_shop", "updated_at"])
    from notifications.fanout import emit_event, resolve_actions

    emit_event(
        "printer_rejected",
        managed_job=managed_job,
        actor=actor,
        extra={"assignment_id": assignment.id, "cycle": f"reject:{assignment.id}"},
    )
    resolve_actions(managed_job, ["accept_job"], user=actor)
    return assignment


@transaction.atomic
def mark_assignment_in_production(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    _ensure_current_status(assignment=assignment, allowed={JobAssignmentStatus.ACCEPTED}, action="start printing")
    # Law 6.2: no job enters production without a due date.
    assert_due_date_for_production(assignment.managed_job)
    from jobs.artwork_workflow import artwork_blocks_production

    blocked = artwork_blocks_production(assignment.managed_job)
    if blocked:
        raise ValueError(blocked)
    assignment = _transition_assignment(
        assignment=assignment,
        actor=actor,
        status=JobAssignmentStatus.IN_PRODUCTION,
        managed_status=ManagedJobStatus.IN_PRODUCTION,
        managed_assignment_status=ManagedJobAssignmentStatus.ASSIGNED,
        summary="Assignment moved into production.",
        note=note,
    )
    from notifications.fanout import emit_event, resolve_actions

    emit_event(
        "printing_started",
        managed_job=assignment.managed_job,
        actor=actor,
        extra={"assignment_id": assignment.id, "cycle": f"inprod:{assignment.id}"},
    )
    resolve_actions(assignment.managed_job, ["start_printing", "advance_production"], user=actor)
    return assignment


@transaction.atomic
def mark_assignment_finishing(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    _ensure_current_status(assignment=assignment, allowed={JobAssignmentStatus.IN_PRODUCTION}, action="start finishing")
    assignment = _transition_assignment(
        assignment=assignment,
        actor=actor,
        status=JobAssignmentStatus.FINISHING,
        managed_status=ManagedJobStatus.FINISHING,
        managed_assignment_status=ManagedJobAssignmentStatus.ASSIGNED,
        summary="Assignment moved into finishing.",
        note=note,
        metadata={"finishing_started_at": timezone.now().isoformat()},
    )
    assignment.operational_snapshot = {
        **_as_dict(assignment.operational_snapshot),
        "finishing_started_at": timezone.now().isoformat(),
    }
    assignment.save(update_fields=["operational_snapshot", "updated_at"])
    _notify_progress(assignment=assignment, actor=actor, message=f"{assignment.managed_job.managed_reference or 'Managed job'} moved into finishing.")
    return assignment


@transaction.atomic
def mark_assignment_ready(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    _ensure_current_status(
        assignment=assignment,
        allowed={JobAssignmentStatus.IN_PRODUCTION, JobAssignmentStatus.FINISHING},
        action="mark assignment ready",
    )
    from jobs.printer_workflow import quality_check_passed

    job = assignment.managed_job
    # The shop cannot approve its own work on a job that has a manager.
    if (
        job.broker_id
        and getattr(actor, "id", None) == assignment.assigned_shop.owner_id
        and actor.id != job.broker_id
        and not quality_check_passed(assignment)
    ):
        raise ValueError("The print manager approves the quality check before this job is ready.")
    assignment = _transition_assignment(
        assignment=assignment,
        actor=actor,
        status=JobAssignmentStatus.READY,
        managed_status=ManagedJobStatus.READY,
        managed_assignment_status=ManagedJobAssignmentStatus.ASSIGNED,
        summary="Assignment marked ready.",
        note=note,
    )
    from notifications.fanout import emit_event, resolve_actions

    emit_event(
        "ready",
        managed_job=assignment.managed_job,
        actor=actor,
        extra={"assignment_id": assignment.id, "cycle": f"ready:{assignment.id}"},
    )
    resolve_actions(assignment.managed_job, ["mark_dispatched", "record_dispatch"], user=actor)
    return assignment


@transaction.atomic
def mark_assignment_completed(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    _ensure_current_status(assignment=assignment, allowed={JobAssignmentStatus.READY}, action="complete assignment")
    # Prompt 7: only the buyer's handover confirmation (or a platform-admin
    # dispute resolution) completes a managed job. The assignment follows the
    # job; it can no longer complete the job by itself (e.g. the shop's
    # /job-assignments/<id>/mark-completed/ on a job that was never delivered).
    if not ManagedJob.objects.filter(pk=assignment.managed_job_id, status=ManagedJobStatus.COMPLETED).exists():
        raise ValueError(
            "The buyer completes this job by entering the handover code when they receive it. "
            "Mark it dispatched with a handover code instead."
        )
    assignment = _transition_assignment(
        assignment=assignment,
        actor=actor,
        status=JobAssignmentStatus.COMPLETED,
        managed_status=ManagedJobStatus.COMPLETED,
        managed_assignment_status=ManagedJobAssignmentStatus.ASSIGNED,
        summary="Assignment marked completed.",
        note=note,
    )
    managed_job = assignment.managed_job
    initialize_settlement_for_managed_job(managed_job=managed_job)
    # Completion fan-out is emitted once by delivery_services after the job is
    # fully completed (this helper only closes an already-completed job).
    return assignment


@transaction.atomic
def report_assignment_issue(*, assignment: JobAssignment, actor=None, note: str = "") -> JobAssignment:
    managed_job = assignment.managed_job
    _ensure_no_dispute(managed_job)
    assignment.operational_snapshot = {
        **_as_dict(assignment.operational_snapshot),
        "issue_note": note,
        "issue_reported_at": timezone.now().isoformat(),
    }
    assignment.save(update_fields=["operational_snapshot", "updated_at"])
    managed_job.exception_status = ManagedJobExceptionStatus.PRODUCTION_ISSUE
    managed_job.ops_review_required = True
    managed_job.production_issue_flag = True
    managed_job.save(update_fields=["exception_status", "ops_review_required", "production_issue_flag", "updated_at"])
    record_job_status_event(
        managed_job=managed_job,
        assignment=assignment,
        actor=actor,
        event_type=EVENT_ISSUE_RAISED,
        summary="Production issue reported.",
        metadata={"note": note, "status": assignment.status},
    )
    from notifications.fanout import emit_event

    emit_event(
        "issue_reported",
        managed_job=managed_job,
        actor=actor,
        extra={"assignment_id": assignment.id, "cycle": f"issue:{assignment.id}:{timezone.now().isoformat()}"},
    )
    return assignment
