"""What the manager can do when a job goes wrong after payment.

The printer can report an issue, but only the manager decides how the job goes
on: production continues, the work is printed again, or a parcel that did not
arrive goes out once more. A dispute is a different thing and stays with Printy.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from jobs.audit_services import record_job_status_event
from jobs.choices import ManagedJobExceptionStatus, ManagedJobStatus
from jobs.models import ManagedJob

PRINT_AGAIN_STATUSES = {ManagedJobStatus.FINISHING, ManagedJobStatus.READY}

# action: (history event, notification)
EVENTS = {
    "continue": ("production_resumed", "production_resumed"),
    "print_again": ("sent_back_to_print", "sent_back_to_print"),
    "delivery_failed": ("delivery_failed", "delivery_failed"),
    "deliver_again": ("delivery_rearranged", "delivery_rearranged"),
}


def _snapshot(value) -> dict:
    return value if isinstance(value, dict) else {}


def _active_assignment(job: ManagedJob):
    return job.assignments.filter(reassigned_from__isnull=True).order_by("-id").first()


def open_problem(job: ManagedJob, *, viewer_role: str) -> dict | None:
    """The problem to show on the job card. A buyer only sees one with their delivery."""
    stored = _snapshot(_snapshot(job.operational_snapshot).get("problem"))
    if job.exception_status == ManagedJobExceptionStatus.DELIVERY_ISSUE and job.status == ManagedJobStatus.DELIVERED:
        return {"kind": "delivery", "note": str(stored.get("note") or ""), "at": stored.get("at")}
    if viewer_role == "buyer":
        # The one mid-production surprise a buyer must act on themselves: their
        # manager sent the artwork back for changes. Without this the buyer
        # card reads "awaiting manager approval" forever and never shows the
        # manager's note or the upload action.
        try:
            from jobs.artwork_workflow import get_artwork_workflow_payload

            payload = get_artwork_workflow_payload(job)
        except Exception:
            payload = {}
        if str(payload.get("review_state") or "") == "changes_requested":
            return {
                "kind": "artwork_changes",
                "note": str(payload.get("review_note") or ""),
                "at": payload.get("reviewed_at"),
            }
        return None
    if job.exception_status == ManagedJobExceptionStatus.PRODUCTION_ISSUE:
        reported = _snapshot(getattr(_active_assignment(job), "operational_snapshot", None))
        return {
            "kind": "production",
            "note": str(reported.get("issue_note") or ""),
            "at": reported.get("issue_reported_at"),
        }
    if stored.get("kind") == "print_again" and job.status in {
        ManagedJobStatus.ASSIGNED,
        ManagedJobStatus.IN_PRODUCTION,
        ManagedJobStatus.FINISHING,
    }:
        return {"kind": "print_again", "note": str(stored.get("note") or ""), "at": stored.get("at")}
    return None


@transaction.atomic
def handle_problem(*, job_id: int, action: str, actor, note: str = "") -> ManagedJob:
    job = ManagedJob.objects.select_for_update(of=("self",)).get(pk=job_id)
    if job.dispute_open or job.status == ManagedJobStatus.DISPUTED:
        raise ValueError("A dispute is open on this job. Printy decides how it goes on.")
    issue = job.exception_status

    if action == "continue":
        if issue != ManagedJobExceptionStatus.PRODUCTION_ISSUE:
            raise ValueError("There is no production issue open on this job.")
        summary = "The manager looked at the issue. Production continues."
    elif action == "print_again":
        if job.status not in PRINT_AGAIN_STATUSES:
            raise ValueError("Only printed work that has not been sent yet can go back to be printed again.")
        if not note:
            raise ValueError("Say what has to be corrected.")
        summary = "The manager sent the work back to be printed again."
    elif action == "delivery_failed":
        if job.status != ManagedJobStatus.DELIVERED:
            raise ValueError("Only a parcel that is on its way can be recorded as not delivered.")
        if issue == ManagedJobExceptionStatus.DELIVERY_ISSUE:
            raise ValueError("This delivery is already recorded as unsuccessful.")
        if not note:
            raise ValueError("Say what happened with the delivery.")
        summary = "The delivery did not succeed."
    elif action == "deliver_again":
        if job.status != ManagedJobStatus.DELIVERED or issue != ManagedJobExceptionStatus.DELIVERY_ISSUE:
            raise ValueError("There is no unsuccessful delivery on this job.")
        summary = "A new delivery is arranged. The handover code stays the same."
    else:
        raise ValueError("Unknown action.")

    now = timezone.now()
    if action in {"print_again", "delivery_failed"}:
        job.operational_snapshot = {
            **_snapshot(job.operational_snapshot),
            "problem": {"kind": action, "note": note, "at": now.isoformat()},
        }
    if action == "delivery_failed":
        job.exception_status = ManagedJobExceptionStatus.DELIVERY_ISSUE
        job.delivery_issue_flag = True
    else:
        if issue == ManagedJobExceptionStatus.PRODUCTION_ISSUE:
            # Reporting the issue asked for a review. This is that review.
            job.ops_review_required = False
        job.exception_status = ManagedJobExceptionStatus.CLEAR
        job.production_issue_flag = False
        job.delivery_issue_flag = False
    job.save(
        update_fields=[
            "operational_snapshot",
            "exception_status",
            "delivery_issue_flag",
            "production_issue_flag",
            "ops_review_required",
            "updated_at",
        ]
    )
    from notifications.fanout import emit_event, resolve_actions

    if action == "print_again":
        from jobs.printer_workflow import send_back_to_print

        send_back_to_print(job=job, assignment=_active_assignment(job), actor=actor, note=note)
        resolve_actions(job, ["pass_qc", "coordinate_delivery", "record_dispatch"])

    event_type, notification = EVENTS[action]
    record_job_status_event(
        managed_job=job, actor=actor, event_type=event_type, summary=summary, metadata={"note": note}
    )
    emit_event(
        notification, managed_job=job, actor=actor, extra={"cycle": f"{notification}:{job.id}:{now.isoformat()}"}
    )
    return job
