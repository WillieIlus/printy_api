"""Delivery and client-completion service actions for the managed workflow.

These are the canonical handlers for Blocker #2/#3: unified delivery tracking
(mark-delivered) and client accept-on-finish (confirm-completion). Ownership is
governed by TRANSITION_OWNER_RULES in jobs.workflow (DELIVERED -> ops/shop,
COMPLETED -> ops/client).
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from jobs.assignment_services import mark_assignment_completed
from jobs.audit_services import (
    EVENT_JOB_COMPLETED,
    EVENT_JOB_DELIVERED,
    EVENT_PHYSICAL_DISPATCH,
    record_job_status_event,
)
from jobs.choices import (
    JobAssignmentStatus,
    ManagedJobExceptionStatus,
    ManagedJobStatus,
)
from jobs.handover import (
    MAX_FAILED_ATTEMPTS,
    HandoverCodeError,
    generate_handover_code,
    handover_codes_match,
    validate_new_handover_code,
)
from jobs.models import JobAssignment, ManagedJob
from jobs.notify_services import notify_managed_job_recipients
from jobs.payment_services import initialize_settlement_for_managed_job
from production.models import ProductionOrder


def _active_assignment(managed_job: ManagedJob) -> JobAssignment | None:
    return managed_job.assignments.filter(reassigned_from__isnull=True).order_by("-id").first()


def _sync_production_order_delivery(*, managed_job: ManagedJob, delivered: bool = False, completed: bool = False) -> None:
    assignment = _active_assignment(managed_job)
    production_order = assignment.production_order if assignment else None
    if production_order is None:
        production_order = getattr(managed_job, "source_production_order", None)
    if production_order is None:
        return
    update_fields = ["updated_at"]
    if delivered and production_order.delivery_status != ProductionOrder.DELIVERY_DELIVERED:
        production_order.delivery_status = ProductionOrder.DELIVERY_DELIVERED
        update_fields.append("delivery_status")
    if (delivered or completed) and production_order.delivered_at is None:
        production_order.delivered_at = timezone.now()
        update_fields.append("delivered_at")
    if completed and production_order.status in {ProductionOrder.READY, ProductionOrder.IN_PROGRESS}:
        production_order.status = ProductionOrder.COMPLETED
        production_order.completed_at = timezone.now()
        update_fields.extend(["status", "completed_at"])
    if len(update_fields) > 1:
        production_order.save(update_fields=update_fields)


def _manager_dispatch_authorisation(
    managed_job: ManagedJob, assignment: JobAssignment | None
) -> tuple[bool, str]:
    """Formalised dispatch authority for a managed job.

    The manager owns the customer relationship: with a manager on the job,
    physical dispatch requires evidence of that manager's QC approval —
    either the job reached ``ready`` (only reachable via manager QC in the
    printer workflow) or the active assignment shows manager QC passed.
    Jobs approved before these audit events existed pass on the same
    evidence. Without a manager there is no manager gate. Returns
    ``(authorised, evidence)``; the evidence is written to the append-only
    audit trail at physical dispatch. Dispatch never marks a job delivered
    to the buyer or completed — buyer receipt confirmation stays separate.
    """
    if not managed_job.broker_id:
        return True, "no_manager_on_job"
    if managed_job.status == ManagedJobStatus.READY:
        return True, "manager_qc_ready"
    from jobs.printer_workflow import quality_check_passed

    if quality_check_passed(assignment):
        return True, "manager_qc_passed"
    return False, "missing_manager_qc"


def _delivery_message(managed_job: ManagedJob) -> str:
    return f"Order {managed_job.managed_reference or 'MJ'} has been delivered."


def _completion_message(managed_job: ManagedJob, *, confirmed_by_label: str) -> str:
    return f"Order {managed_job.managed_reference or 'MJ'} was accepted as complete by the {confirmed_by_label}."


@transaction.atomic
def mark_managed_job_delivered(*, managed_job: ManagedJob, actor=None, note: str = "", handover_code=None) -> ManagedJob:
    """Record dispatch/delivery of a finished managed job ("mark dispatched").

    Allowed owners: OPS_ACTOR, SHOP_ACTOR, PARTNER_ACTOR. Precondition statuses:
    in_production, finishing, ready (delivered/completed are idempotent no-ops,
    and never change the recorded handover code). A job with a manager also needs
    that manager's quality approval, whoever sends it.

    Handover-code contract: the caller may provide a code, but if it does not
    (the current UI does not), the server generates one at dispatch. The code
    is stored on the job, shown to the buyer/printer/manager on the job card and
    buyer tracking, and the buyer must enter it to confirm receipt.
    """
    if managed_job.status in {ManagedJobStatus.DELIVERED, ManagedJobStatus.COMPLETED, ManagedJobStatus.CANCELLED, ManagedJobStatus.DISPUTED}:
        return managed_job
    if managed_job.status not in {
        ManagedJobStatus.IN_PRODUCTION,
        ManagedJobStatus.FINISHING,
        ManagedJobStatus.READY,
    }:
        raise ValueError(
            f"Cannot mark delivery from '{managed_job.status}'. Allowed states: in_production, finishing, ready."
        )
    _dispatch_authorised, _authorisation_evidence = _manager_dispatch_authorisation(
        managed_job, _active_assignment(managed_job)
    )
    if managed_job.broker_id and not _dispatch_authorised:
        raise ValueError("The print manager has to approve the quality check before this job can be sent.")
    _code_supplied = bool(str(handover_code or "").strip())
    _code_existing = bool(managed_job.handover_code) and not _code_supplied
    if _code_supplied:
        code = validate_new_handover_code(handover_code)
    elif _code_existing:
        # A dispatch-only record already put this code with the parcel; the
        # legacy step must not silently replace it.
        code = managed_job.handover_code
    else:
        code = generate_handover_code()

    _first_physical_dispatch = managed_job.physical_dispatched_at is None
    managed_job.status = ManagedJobStatus.DELIVERED
    managed_job.delivered_at = timezone.now()
    update_fields = ["status", "delivered_at", "updated_at"]
    if not _code_existing:
        managed_job.handover_code = code
        managed_job.handover_code_set_at = managed_job.delivered_at
        managed_job.handover_code_set_by = actor if getattr(actor, "pk", None) else None
        managed_job.handover_failed_attempts = 0
        update_fields += [
            "handover_code",
            "handover_code_set_at",
            "handover_code_set_by",
            "handover_failed_attempts",
        ]
    if _first_physical_dispatch:
        # The legacy step is also a physical dispatch: stamp it so the field
        # stays authoritative whichever path recorded the dispatch.
        managed_job.physical_dispatched_at = managed_job.delivered_at
        managed_job.physical_dispatched_by = actor if getattr(actor, "pk", None) else None
        update_fields += ["physical_dispatched_at", "physical_dispatched_by"]
    if note:
        managed_job.operational_snapshot = {
            **managed_job.operational_snapshot,
            "delivery_note": note,
            "delivered_at": managed_job.delivered_at.isoformat(),
        }
        update_fields.append("operational_snapshot")
    managed_job.save(update_fields=update_fields)

    _sync_production_order_delivery(managed_job=managed_job, delivered=True)
    record_job_status_event(
        managed_job=managed_job,
        actor=actor,
        event_type=EVENT_JOB_DELIVERED,
        summary=_delivery_message(managed_job),
        metadata={"status": managed_job.status, "delivered_at": managed_job.delivered_at.isoformat(), "note": note},
    )
    # Physical dispatch is its own attributable fact, distinct from the
    # manager's QC approval/dispatch authorisation above. The handover code
    # value is a private buyer receipt credential and is never written here.
    # Recorded once: if the dispatch-only action already recorded it, this
    # legacy step must not duplicate the audit event.
    if _first_physical_dispatch:
        record_job_status_event(
            managed_job=managed_job,
            actor=actor,
            event_type=EVENT_PHYSICAL_DISPATCH,
            summary="Job physically dispatched.",
            metadata={
                "status": managed_job.status,
                "authorisation_evidence": _authorisation_evidence,
                "handover_code_present": bool(code),
            },
        )
    from jobs.order_events import record_order_event

    actor_id = getattr(actor, "id", None)
    actor_role = (
        "printer"
        if actor_id and managed_job.assigned_shop_id and managed_job.assigned_shop.owner_id == actor_id
        else "manager"
        if actor_id and managed_job.broker_id == actor_id
        else "system"
    )
    record_order_event(
        event_type="dispatched",
        actor=actor,
        actor_role=actor_role,
        managed_job=managed_job,
        recipient_roles=("buyer",),
        payload={"status": managed_job.status, "delivered_at": managed_job.delivered_at.isoformat()},
    )
    from notifications.fanout import emit_event, resolve_actions

    emit_event(
        "delivered",
        managed_job=managed_job,
        actor=actor,
        extra={"cycle": f"delivered:{managed_job.handover_code or ''}:{managed_job.delivered_at.isoformat() if managed_job.delivered_at else ''}"},
    )
    resolve_actions(managed_job, ["coordinate_delivery", "mark_dispatched"], user=actor)
    return managed_job


@transaction.atomic
def record_managed_job_physical_dispatch(*, managed_job: ManagedJob, actor=None, note: str = "", handover_code=None) -> ManagedJob:
    """Record physical dispatch only — the finished parcel was handed over.

    This is the Job Ticket dispatch-only action. Unlike
    ``mark_managed_job_delivered`` it does NOT mark the job delivered and
    does not complete anything: status and ``delivered_at`` are unchanged,
    and the buyer still completes the job by entering the handover code
    (``confirm_managed_job_completed`` accepts the job once physical
    dispatch is recorded).

    Authority: with a manager on the job, dispatch requires the manager's
    QC approval / dispatch authorisation evidence (see
    ``_manager_dispatch_authorisation``); the evidence is written to the
    append-only audit trail. The handover code travels with the parcel: a
    caller-supplied code wins, an existing code is reused, otherwise the
    server generates one — its value is never written to audit metadata.

    Idempotent: recording dispatch twice (or after the legacy
    mark-dispatched step already dispatched the job) returns the job
    unchanged and never changes the recorded handover code.
    """
    if managed_job.physical_dispatched_at or managed_job.status in {
        ManagedJobStatus.DELIVERED,
        ManagedJobStatus.COMPLETED,
        ManagedJobStatus.CANCELLED,
        ManagedJobStatus.DISPUTED,
    }:
        return managed_job
    if managed_job.status not in {
        ManagedJobStatus.IN_PRODUCTION,
        ManagedJobStatus.FINISHING,
        ManagedJobStatus.READY,
    }:
        raise ValueError(
            f"Cannot record dispatch from '{managed_job.status}'. Allowed states: in_production, finishing, ready "
            "(the quality check must be approved first)."
        )
    _dispatch_authorised, _authorisation_evidence = _manager_dispatch_authorisation(
        managed_job, _active_assignment(managed_job)
    )
    if managed_job.broker_id and not _dispatch_authorised:
        raise ValueError("The print manager has to approve the quality check before this job can be sent.")

    now = timezone.now()
    managed_job.physical_dispatched_at = now
    managed_job.physical_dispatched_by = actor if getattr(actor, "pk", None) else None
    update_fields = ["physical_dispatched_at", "physical_dispatched_by", "updated_at"]
    if str(handover_code or "").strip():
        managed_job.handover_code = validate_new_handover_code(handover_code)
    elif not managed_job.handover_code:
        managed_job.handover_code = generate_handover_code()
    # else: a code is already recorded with the parcel — keep it and its
    # original stamps; only stamp below when this call sets the code.
    if managed_job.handover_code and (
        str(handover_code or "").strip() or not managed_job.handover_code_set_at
    ):
        managed_job.handover_code_set_at = now
        managed_job.handover_code_set_by = managed_job.physical_dispatched_by
        managed_job.handover_failed_attempts = 0
        update_fields += [
            "handover_code",
            "handover_code_set_at",
            "handover_code_set_by",
            "handover_failed_attempts",
        ]
    if note:
        managed_job.operational_snapshot = {
            **managed_job.operational_snapshot,
            "dispatch_note": note,
            "physical_dispatched_at": now.isoformat(),
        }
        update_fields.append("operational_snapshot")
    managed_job.save(update_fields=update_fields)

    # Physical dispatch is its own attributable fact, distinct from the
    # manager's QC approval/dispatch authorisation and from delivery. The
    # handover code value is never written to the audit trail.
    record_job_status_event(
        managed_job=managed_job,
        actor=actor,
        event_type=EVENT_PHYSICAL_DISPATCH,
        summary="Job physically dispatched.",
        metadata={
            "status": managed_job.status,
            "authorisation_evidence": _authorisation_evidence,
            "handover_code_present": bool(managed_job.handover_code),
            "physical_dispatched_at": now.isoformat(),
            "note": note,
        },
    )
    from jobs.order_events import record_order_event

    actor_id = getattr(actor, "id", None)
    actor_role = (
        "printer"
        if actor_id and managed_job.assigned_shop_id and managed_job.assigned_shop.owner_id == actor_id
        else "manager"
        if actor_id and managed_job.broker_id == actor_id
        else "system"
    )
    record_order_event(
        event_type="dispatched",
        actor=actor,
        actor_role=actor_role,
        managed_job=managed_job,
        recipient_roles=("buyer",),
        payload={"status": managed_job.status, "physical_dispatched_at": now.isoformat()},
    )
    # No "delivered" fan-out here: dispatch is not delivery, and the buyer
    # receipt confirmation (with its notification) stays a separate step.
    from notifications.fanout import resolve_actions

    resolve_actions(managed_job, ["record_dispatch"], user=actor)
    return managed_job


def _receipt_confirmable(managed_job: ManagedJob) -> bool:
    """True when the buyer may confirm receipt: legacy-delivered, or ready
    with physical dispatch recorded via the dispatch-only action."""
    return managed_job.status == ManagedJobStatus.DELIVERED or (
        managed_job.status == ManagedJobStatus.READY
        and managed_job.physical_dispatched_at is not None
    )


def confirm_managed_job_completed(*, managed_job: ManagedJob, actor=None, note: str = "", handover_code=None) -> ManagedJob:
    """The buyer (or ops on the buyer's behalf) confirms receipt: "I received it".

    Allowed owners: OPS_ACTOR, CLIENT_ACTOR. Precondition status: delivered
    (the legacy mark-dispatched step), or ready with physical dispatch
    recorded (the dispatch-only action); completed is an idempotent no-op.
    The handover code recorded at dispatch must be entered (Prompt 7). A wrong
    code is counted and the job stays delivered; after MAX_FAILED_ATTEMPTS the
    code is locked. A job dispatched before handover codes existed (no code on
    record) can still be confirmed by the buyer, but is marked
    ``buyer_no_code`` so automatic payouts skip it.

    Not wrapped in one transaction on purpose: a wrong-code attempt is saved
    even though the call fails.
    """
    if managed_job.status == ManagedJobStatus.COMPLETED:
        return managed_job
    if not _receipt_confirmable(managed_job):
        raise ValueError(
            f"Cannot confirm completion from '{managed_job.status}'. Allowed states: delivered "
            "(dispatch must be recorded first)."
        )

    error = None
    with transaction.atomic():
        managed_job = ManagedJob.objects.select_for_update(of=("self",)).get(pk=managed_job.pk)
        if managed_job.status == ManagedJobStatus.COMPLETED:
            return managed_job
        if not _receipt_confirmable(managed_job):
            raise ValueError(f"Cannot confirm completion from '{managed_job.status}'. Allowed states: delivered, or ready after physical dispatch.")
        if managed_job.handover_code:
            if managed_job.handover_failed_attempts >= MAX_FAILED_ATTEMPTS:
                raise HandoverCodeError(
                    "Too many wrong handover codes. Contact Printy support to complete this job.",
                    code="handover_locked",
                )
            if not handover_codes_match(managed_job.handover_code, handover_code):
                managed_job.handover_failed_attempts += 1
                managed_job.save(update_fields=["handover_failed_attempts", "updated_at"])
                remaining = MAX_FAILED_ATTEMPTS - managed_job.handover_failed_attempts
                if remaining > 0:
                    tries = "1 try left." if remaining == 1 else f"{remaining} tries left."
                    detail = f"That handover code does not match. {tries} Check the code that came with your parcel."
                else:
                    detail = "That handover code does not match. The code is now locked; contact Printy support."
                error = HandoverCodeError(
                    detail,
                    code="handover_code_mismatch" if str(handover_code or "").strip() else "handover_code_required",
                )
            else:
                managed_job.completion_method = ManagedJob.COMPLETION_BUYER_HANDOVER
        else:
            managed_job.completion_method = ManagedJob.COMPLETION_BUYER_NO_CODE
        if error is None:
            _complete_after_handover(managed_job=managed_job, actor=actor, note=note)
    if error is not None:
        raise error
    return managed_job


def _complete_after_handover(*, managed_job: ManagedJob, actor, note: str) -> None:
    now = timezone.now()
    managed_job.handover_confirmed_at = now
    managed_job.handover_confirmed_by = actor if getattr(actor, "pk", None) else None
    managed_job.save(update_fields=["handover_confirmed_at", "handover_confirmed_by", "completion_method", "updated_at"])
    managed_job.status = ManagedJobStatus.COMPLETED
    managed_job.completed_at = now
    if managed_job.exception_status == ManagedJobExceptionStatus.DELIVERY_ISSUE:
        managed_job.exception_status = ManagedJobExceptionStatus.CLEAR
        managed_job.delivery_issue_flag = False
        managed_job.save(
            update_fields=["status", "completed_at", "exception_status", "delivery_issue_flag", "updated_at"]
        )
    else:
        managed_job.save(update_fields=["status", "completed_at", "updated_at"])

    _sync_production_order_delivery(managed_job=managed_job, delivered=True, completed=True)

    assignment = _active_assignment(managed_job)
    if assignment is not None and assignment.status == JobAssignmentStatus.READY:
        mark_assignment_completed(assignment=assignment, actor=actor, note=note)

    if note:
        managed_job.operational_snapshot = {
            **managed_job.operational_snapshot,
            "completion_note": note,
            "completed_at": managed_job.completed_at.isoformat(),
        }
        managed_job.save(update_fields=["operational_snapshot", "updated_at"])

    initialize_settlement_for_managed_job(managed_job=managed_job)
    record_job_status_event(
        managed_job=managed_job,
        actor=actor,
        event_type=EVENT_JOB_COMPLETED,
        summary=f"Job accepted as complete by the client.",
        metadata={
            "status": managed_job.status,
            "completed_at": managed_job.completed_at.isoformat(),
            "note": note,
            "completion_method": managed_job.completion_method,
        },
    )
    from notifications.fanout import emit_event, resolve_actions

    emit_event("completed", managed_job=managed_job, actor=actor)
    resolve_actions(managed_job, ["confirm_delivery"], user=actor)