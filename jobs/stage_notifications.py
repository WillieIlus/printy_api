"""Stage-owner notifications for managed jobs (NextStepCard STEP 3)."""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from jobs.choices import ManagedJobExceptionStatus, ManagedJobStatus
from jobs.models import ManagedJob
from notifications.models import Notification
from quotes.models import EmailOutbox


REMIND_AFTER = timedelta(hours=12)
ESCALATE_AFTER = timedelta(hours=24)
# A job that stood still for longer than this is not waiting, it is abandoned.
# It also keeps the first run on a server from writing to everybody at once.
STOP_AFTER = timedelta(days=7)
REMINDER_KINDS = ("reminder-12h", "escalation-24h")

ACTION_REQUIRED_STAGES = {"artwork_approval", "delivery", "ready"}


def _recipient(job: ManagedJob, owner_role: str):
    owner_role = (owner_role or "").strip().lower()
    if owner_role == "buyer":
        return getattr(job, "client", None)
    if owner_role == "manager":
        return getattr(job, "broker", None)
    if owner_role == "printer":
        return getattr(getattr(job, "assigned_shop", None), "owner", None)
    return None


def _idempotency_key(job: ManagedJob, stage: str, owner_role: str, kind: str = "entry") -> str:
    return f"managed-job:{job.id}:stage:{stage}:owner:{owner_role}:{kind}"


def _whatsapp_hook(job: ManagedJob, recipient, owner_role: str, stage: str, kind: str) -> None:
    """Integration point for WhatsApp/SMS. No-op until a provider is wired."""
    return None


def notify_stage_owner(
    *,
    managed_job: ManagedJob,
    stage: str,
    owner_role: str,
    actor=None,
    note: str = "",
) -> dict[str, int]:
    """Show the new owner in the app that it is their turn. The email for these
    moments is sent by ``notifications.fanout``."""
    recipient = _recipient(managed_job, owner_role)
    if recipient is None:
        return {"notification": 0}
    key = _idempotency_key(managed_job, stage, owner_role, "entry")
    priority = (
        Notification.PRIORITY_ACTION_REQUIRED
        if stage in ACTION_REQUIRED_STAGES or owner_role in {"buyer", "manager", "printer"}
        else Notification.PRIORITY_INFORMATIONAL
    )
    workflow = {}
    try:
        from jobs.workflow_projection import build_workflow

        viewer_role = owner_role if owner_role in {"buyer", "manager", "printer"} else "manager"
        workflow = build_workflow(managed_job, viewer_role=viewer_role)
    except Exception:
        workflow = {}
    workflow_stage = str((workflow.get("current") or {}).get("label") or stage)
    action_label = str((workflow.get("next_action") or {}).get("label") or "")
    message = note or (
        f"{managed_job.managed_reference}: {workflow_stage}"
        + (f" - {action_label}." if action_label and action_label != "No action needed" else ".")
    )
    notification_created = 0
    try:
        _, created = Notification.objects.get_or_create(
            user=recipient,
            idempotency_key=key,
            defaults={
                "actor": actor,
                "notification_type": Notification.JOB_STATUS_UPDATED,
                "object_type": "managed_job",
                "object_id": managed_job.id,
                "message": message,
                "template_key": "stage_owner_entry",
                "params": {
                    "stage": stage,
                    "workflow_stage": (workflow.get("current") or {}).get("key"),
                    "workflow_substate": (workflow.get("current") or {}).get("substate"),
                    "owner_role": owner_role,
                    "job_id": managed_job.id,
                },
                "priority": priority,
            },
        )
        notification_created = 1 if created else 0
    except Exception:  # pragma: no cover - unique constraint race
        notification_created = 0

    _whatsapp_hook(managed_job, recipient, owner_role, stage, "entry")
    return {"notification": notification_created}


def _owner_role_for_status(status: str) -> str:
    status = (status or "").strip().lower()
    if status in ("draft", "quoted", "awaiting_payment", "payment_confirmed"):
        return "buyer"
    if status in ("assigned",):
        return "manager"
    if status in ("in_production", "finishing", "ready"):
        return "printer"
    if status in ("delivered",):
        return "buyer"
    return ""


def _owner_role_for(managed_job: ManagedJob) -> str:
    try:
        from jobs.action_resolver import resolve_next_step

        return str(resolve_next_step(managed_job, "manager").get("owner_role") or "")
    except Exception:  # pragma: no cover - resolver must never block reminders
        return _owner_role_for_status(str(getattr(managed_job, "status", "") or ""))


def _waiting_for(job: ManagedJob) -> tuple[str, str]:
    """Who has to act, and what they have to do. Empty when nobody can act."""
    if job.dispute_open:
        return "", ""  # Printy decides, not one of the people on the job
    if job.exception_status == ManagedJobExceptionStatus.DELIVERY_ISSUE:
        return "manager", "Arrange a new delivery. The last one did not succeed."
    if job.exception_status == ManagedJobExceptionStatus.PRODUCTION_ISSUE:
        return "manager", "Decide on the issue that the printer reported."
    role = _owner_role_for(job)
    if role not in {"buyer", "manager", "printer"}:
        return "", ""
    from jobs.action_resolver import resolve_next_step
    from jobs.attention import build_attention

    step = resolve_next_step(job, role)
    reasons = build_attention(job, role, step)["reasons"]
    if not reasons:
        return "", ""
    label = str(reasons[0]["label"]).rstrip(".")
    explanation = str(step.get("explanation") or "") if step.get("is_mine") else ""
    return role, f"{label}. {explanation}".strip()


def _planned_end_of_work(job: ManagedJob, role: str):
    """Printing takes longer than 12 hours. A printer who is still within the
    planned time is working, not keeping anybody waiting."""
    if role != "printer" or job.status not in {ManagedJobStatus.IN_PRODUCTION, ManagedJobStatus.FINISHING}:
        return None
    from jobs.timing import job_timing

    planned = [moment for moment in (job_timing(managed_job=job)["stage_due_at"], job.due_date) if moment]
    return min(planned) if planned else None


def _job_link(job: ManagedJob, role: str) -> str:
    from notifications.rendering import _active_job_assignment_id, _detail_route

    path = _detail_route(role=role, job_id=job.id, assignment_id=_active_job_assignment_id(job.id, {}))
    return f"{str(getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')}{path or ''}"


def _queue_email(job: ManagedJob, *, recipient, role: str, kind: str, since, subject: str, body: str) -> int:
    if not recipient.email or not recipient.is_active:
        return 0
    # The start of the wait is in the key, so a job that comes back to somebody
    # (printed again, checked again) gets its own reminder.
    key = f"{_idempotency_key(job, job.status, role, kind)}:{since:%Y%m%dT%H%M%S}"
    if EmailOutbox.objects.filter(recipient=recipient, context__idempotency_key=key).exists():
        return 0
    EmailOutbox.objects.create(
        recipient=recipient,
        recipient_email=recipient.email,
        subject=subject,
        body=f"{body}\n\nOpen the job: {_job_link(job, role)}",
        status=EmailOutbox.Status.PENDING,
        quote_request=getattr(job, "source_quote_request", None),
        context={"idempotency_key": key, "stage": job.status, "owner_role": role, "kind": kind},
    )
    return 1


def ensure_stage_reminders(managed_job: ManagedJob, *, now=None) -> dict[str, int]:
    """Queue the reminder for whoever has to act, and tell the manager a day later.

    Safe to repeat: every wait gets one reminder and one escalation.
    """
    now = now or timezone.now()
    created = {"reminder": 0, "escalation": 0}
    since = managed_job.updated_at or managed_job.created_at or now
    if now - since < REMIND_AFTER:
        return created
    role, todo = _waiting_for(managed_job)
    planned_end = _planned_end_of_work(managed_job, role)
    overdue_work = planned_end is not None and planned_end > since
    if overdue_work:
        since = planned_end
    age = now - since
    if not REMIND_AFTER <= age <= STOP_AFTER:
        return created
    recipient = _recipient(managed_job, role)
    if recipient is None:
        return created
    reference = managed_job.managed_reference
    waiting = f"Job {reference} has been waiting for you for more than 12 hours."
    if overdue_work:
        waiting = f"The time planned for printing job {reference} is over, and it is not marked as finished yet."
    created["reminder"] = _queue_email(
        managed_job,
        recipient=recipient,
        role=role,
        kind="reminder-12h",
        since=since,
        subject=f"Printy: {reference} is waiting for you",
        body=f"{waiting}\n\nNext step: {todo}",
    )
    manager = managed_job.broker
    if age >= ESCALATE_AFTER and manager is not None and manager.id != recipient.id:
        who = "client" if role == "buyer" else "printer"
        created["escalation"] = _queue_email(
            managed_job,
            recipient=manager,
            role="manager",
            kind="escalation-24h",
            since=since,
            subject=f"Printy: {reference} has been waiting for the {who} for a day",
            body=(
                f"Job {reference} has been waiting for the {who} for more than 24 hours. "
                f"The {who} got a reminder. You may want to send them a message.\n\n"
                f"What they have to do: {todo}"
            ),
        )
    return created
