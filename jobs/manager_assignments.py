"""Client manager choice, assignment and switching (law 52-58).

All state changes are server-side inside transaction.atomic with
select_for_update on the ManagedJob row. Client-supplied deadlines, amounts,
status and assigned_by are never trusted. Voided assignments and quotes are
retained forever (never deleted). M-Pesa / escrow / payout code is untouched.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import User, UserProfile
from accounts.services.client_visibility import (
    client_first_name,
    client_user_for_quote_request,
    is_paid_job,
    origin_manager_id_for_client,
)
from accounts.services.roles import CANONICAL_PARTNER_ROLE, resolve_user_roles
from accounts.services.system_accounts import is_system_account
from jobs.job_codes import job_code
from jobs.manager_response_stats import (
    max_switches_per_job,
    refresh_overdue_assignments,
    response_window_minutes,
)


class ManagerAssignmentError(Exception):
    """A domain error with a stable code and HTTP status for API views."""

    def __init__(self, code: str, detail: str, *, http_status: int = 409):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status


def _assignment_model():
    from jobs.models import JobManagerAssignment

    return JobManagerAssignment


def _active_statuses():
    return _assignment_model().ACTIVE_STATUSES


def _source_quote_request(job):
    quote_request = getattr(job, "source_quote_request", None)
    if quote_request is None:
        source_quote = getattr(job, "source_quote", None)
        quote_request = getattr(source_quote, "quote_request", None)
    return quote_request


def job_client_user(job):
    client = getattr(job, "client", None)
    if client is not None and getattr(client, "pk", None):
        return client
    return client_user_for_quote_request(_source_quote_request(job))


def is_manager_added_job(job) -> bool:
    """Law 57: a client a manager added directly (origin_manager set) is exempt."""
    client = job_client_user(job)
    if client is not None and origin_manager_id_for_client(client) is not None:
        return True
    quote_request = _source_quote_request(job)
    if quote_request is not None and getattr(quote_request, "created_by_manager_id", None):
        return True
    return False


def voided_manager_ids_for_job(job) -> set[int]:
    JobManagerAssignment = _assignment_model()
    return set(
        JobManagerAssignment.objects.filter(
            job=job,
            status__in=[
                JobManagerAssignment.Status.VOIDED,
                JobManagerAssignment.Status.SWITCHED_BY_CLIENT,
                JobManagerAssignment.Status.NO_RESPONSE,
                JobManagerAssignment.Status.DECLINED,
            ],
        ).values_list("manager_id", flat=True)
    )


def assignment_payload(assignment, *, now: datetime | None = None) -> dict[str, Any]:
    """Client-safe assignment state (no client contact or internal economics)."""
    if assignment is None:
        return {}
    now = now or timezone.now()
    manager_profile = (
        UserProfile.objects.filter(user_id=assignment.manager_id).only("public_id").first()
    )
    return {
        "id": assignment.pk,
        "job_id": assignment.job_id,
        "manager_id": assignment.manager_id,
        "manager_public_id": str(manager_profile.public_id) if manager_profile else "",
        "status": assignment.status,
        "assigned_at": assignment.assigned_at.isoformat() if assignment.assigned_at else None,
        "deadline_at": assignment.deadline_at.isoformat() if assignment.deadline_at else None,
        "responded_at": assignment.responded_at.isoformat() if assignment.responded_at else None,
        "response_seconds": assignment.response_seconds,
        "voided_at": assignment.voided_at.isoformat() if assignment.voided_at else None,
        "voided_reason": assignment.voided_reason,
        "assigned_by": assignment.assigned_by,
        "is_overdue": bool(
            assignment.status == _assignment_model().Status.PENDING
            and assignment.deadline_at is not None
            and assignment.deadline_at <= now
        ),
    }


def resolve_manager(target):
    """Resolve a manager user by internal id or public_id (UUID/string)."""
    if target is None or str(target).strip() == "":
        return None
    raw = str(target).strip()
    if raw.isdigit():
        return User.objects.filter(pk=int(raw)).first()
    profile = UserProfile.objects.select_related("user").filter(public_id=raw).first()
    if profile is not None:
        return profile.user
    return None


def _job_safe_summary(job) -> str:
    quote_request = _source_quote_request(job)
    if quote_request is not None:
        try:
            from quotes.manager_alerts import _job_summary

            summary = _job_summary(quote_request)
            if summary and summary != "Print job":
                return summary
        except Exception:
            pass
        snapshot = getattr(quote_request, "request_snapshot", None)
        if isinstance(snapshot, dict):
            nested = snapshot.get("request_snapshot")
            nested = nested if isinstance(nested, dict) else {}
            calc = snapshot.get("calculator_inputs")
            calc = calc if isinstance(calc, dict) else {}
            merged = {**snapshot, **calc, **nested}
            product = str(merged.get("product_type") or "").replace("_", " ").strip()
            quantity = merged.get("quantity")
            if product and quantity:
                return f"{quantity} x {product}"
            if product:
                return product
    title = str(getattr(job, "title", "") or "").strip()
    return title or "Print job"


def _manager_can_receive_alerts(manager) -> bool:
    """Respect the existing manager alert gates / preferences."""
    if manager is None or not getattr(manager, "pk", None):
        return False
    if not getattr(manager, "is_active", True):
        return False
    if is_system_account(manager):
        return False
    if CANONICAL_PARTNER_ROLE not in set(resolve_user_roles(manager)):
        return False
    profile = UserProfile.objects.filter(user_id=manager.pk).first()
    if profile is not None:
        if not getattr(profile, "accepts_new_jobs", True):
            return False
        if not getattr(profile, "broker_profile_active", True):
            return False
        # Forward-compatible preference flags (no-op today if absent).
        for attr in (
            "manager_assignment_alerts_enabled",
            "manager_email_alerts_enabled",
            "email_alerts_enabled",
        ):
            if getattr(profile, attr, None) is False:
                return False
    return bool(str(getattr(manager, "email", "") or "").strip())


def manager_desk_job_link(job) -> str:
    base = str(getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    path = f"/app/manager?job={job.pk}"
    return f"{base}{path}" if base else path


def _queue_outbox_email(
    *, manager, subject: str, body: str, job, idempotency_key: str, kind: str, extra_context=None
):
    from quotes.messaging import _auto_send_email_outbox_entry
    from quotes.models import EmailOutbox

    if not _manager_can_receive_alerts(manager):
        return None
    if EmailOutbox.objects.filter(context__idempotency_key=idempotency_key).exists():
        return None
    quote_request = _source_quote_request(job)
    context = {
        "idempotency_key": idempotency_key,
        "kind": kind,
        "job_id": job.pk,
    }
    if extra_context:
        context.update(extra_context)
    entry = EmailOutbox.objects.create(
        recipient=manager,
        recipient_email=manager.email,
        subject=subject,
        body=body,
        status=EmailOutbox.Status.PENDING,
        quote_request=quote_request,
        quote=getattr(job, "source_quote", None),
        context=context,
    )
    # Async/after-commit, never synchronous inside the request transaction.
    transaction.on_commit(lambda entry_id=entry.pk: _send_outbox_async(entry_id), robust=True)
    return entry


def _send_outbox_async(entry_id: int):
    from quotes.messaging import _auto_send_email_outbox_entry, _send_email_outbox_entry_in_thread
    from quotes.models import EmailOutbox

    if getattr(settings, "EMAIL_OUTBOX_SEND_ASYNC", False):
        _send_email_outbox_entry_in_thread(entry_id)
        return
    entry = EmailOutbox.objects.filter(pk=entry_id).first()
    if entry is not None:
        _auto_send_email_outbox_entry(entry)


def notify_new_manager_assignment(assignment) -> None:
    job = assignment.job
    manager = assignment.manager
    code = job_code(job)
    summary = _job_safe_summary(job)
    deadline = assignment.deadline_at.isoformat() if assignment.deadline_at else ""
    link = manager_desk_job_link(job)
    subject = f"New job request: {code}"
    body = (
        "Printy has assigned a new job request to you.\n\n"
        f"Job: {code}\n"
        f"Summary: {summary}\n"
        f"Respond by: {deadline}\n\n"
        f"Open it in your manager desk: {link}\n"
    )
    _queue_outbox_email(
        manager=manager,
        subject=subject,
        body=body,
        job=job,
        idempotency_key=f"manager-assignment-request:{assignment.pk}:email",
        kind="manager_assignment_request",
        extra_context={"assignment_id": assignment.pk, "deadline_at": deadline},
    )


def notify_voided_manager(assignment) -> None:
    if assignment.voided_reason != "no_response":
        return
    job = assignment.job
    code = job_code(job)
    subject = f"Response window missed for job {code}"
    body = (
        f"You missed the response window for job {code}, the client moved to "
        "another manager.\n"
    )
    _queue_outbox_email(
        manager=assignment.manager,
        subject=subject,
        body=body,
        job=job,
        idempotency_key=f"manager-assignment-voided:{assignment.pk}:email",
        kind="manager_assignment_voided",
        extra_context={"assignment_id": assignment.pk},
    )


@transaction.atomic
def _create_assignment(
    *,
    job,
    manager,
    assigned_by: str,
    now: datetime,
    deadline_at: datetime | None = None,
):
    JobManagerAssignment = _assignment_model()
    if deadline_at is None:
        deadline_at = now + timedelta(minutes=response_window_minutes())
    assignment = JobManagerAssignment.objects.create(
        job=job,
        manager=manager,
        status=JobManagerAssignment.Status.PENDING,
        assigned_at=now,
        deadline_at=deadline_at,
        assigned_by=assigned_by,
    )
    quote_request = _source_quote_request(job)
    job.broker = manager
    update_fields = ["broker", "updated_at"]
    job.save(update_fields=update_fields)
    if quote_request is not None and quote_request.assigned_manager_id != manager.pk:
        quote_request.assigned_manager = manager
        update_fields = ["assigned_manager", "updated_at"]
        from quotes.choices import QuoteStatus

        if quote_request.status == QuoteStatus.REJECTED:
            quote_request.status = QuoteStatus.SUBMITTED
            update_fields.append("status")
        quote_request.save(update_fields=update_fields)
    UserProfile.objects.filter(user_id=manager.pk).update(last_assigned_at=now, updated_at=now)
    notify_new_manager_assignment(assignment)
    return assignment


def assign_manager(
    *,
    job,
    manager,
    assigned_by: str,
    now: datetime | None = None,
    exclude_manager_ids=None,
):
    """Directly assign one manager to a job (only when no active assignment)."""
    from accounts.services.manager_recommendation import ranked_manager_entries_for_job

    now = now or timezone.now()
    JobManagerAssignment = _assignment_model()
    with transaction.atomic():
        locked_job = _lock_job(job)
        active = JobManagerAssignment.objects.select_for_update().filter(
            job=locked_job, status__in=_active_statuses()
        ).first()
        if active is not None:
            if active.manager_id == getattr(manager, "pk", None):
                return active, False
            raise ManagerAssignmentError(
                "active_assignment_exists",
                "This job already has an active manager assignment.",
                http_status=409,
            )
        refresh_overdue_assignments(job=locked_job, now=now)
        excluded = set(voided_manager_ids_for_job(locked_job))
        if exclude_manager_ids:
            excluded.update(int(v) for v in exclude_manager_ids if v is not None)
        entries = ranked_manager_entries_for_job(
            job=locked_job, now=now, exclude_manager_ids=excluded
        )
        eligible_ids = {entry["manager"].pk for entry in entries}
        if manager is None or manager.pk not in eligible_ids:
            raise ManagerAssignmentError(
                "manager_not_eligible",
                "This manager is not verified or eligible for this job.",
                http_status=400,
            )
        try:
            assignment = _create_assignment(
                job=locked_job,
                manager=manager,
                assigned_by=assigned_by,
                now=now,
            )
        except IntegrityError:
            existing = JobManagerAssignment.objects.filter(
                job=locked_job, status__in=_active_statuses()
            ).first()
            if existing is not None and existing.manager_id == manager.pk:
                return existing, False
            raise ManagerAssignmentError(
                "active_assignment_exists",
                "This job already has an active manager assignment.",
                http_status=409,
            )
        return assignment, True


def choose_for_me(*, job, now: datetime | None = None):
    """Assign the top-ranked eligible manager (assigned_by=printy_auto)."""
    from accounts.services.manager_recommendation import pick_manager_for_job

    now = now or timezone.now()
    JobManagerAssignment = _assignment_model()
    with transaction.atomic():
        locked_job = _lock_job(job)
        active = JobManagerAssignment.objects.select_for_update().filter(
            job=locked_job, status__in=_active_statuses()
        ).first()
        if active is not None:
            return active, False
        refresh_overdue_assignments(job=locked_job, now=now)
        excluded = voided_manager_ids_for_job(locked_job)
        manager = pick_manager_for_job(
            job=locked_job, now=now, exclude_manager_ids=excluded
        )
        if manager is None:
            raise ManagerAssignmentError(
                "no_eligible_manager",
                "No verified manager is available for this job right now.",
                http_status=409,
            )
        try:
            assignment = _create_assignment(
                job=locked_job,
                manager=manager,
                assigned_by=JobManagerAssignment.AssignedBy.PRINTY_AUTO,
                now=now,
            )
        except IntegrityError:
            existing = JobManagerAssignment.objects.filter(
                job=locked_job, status__in=_active_statuses()
            ).first()
            if existing is not None:
                return existing, False
            raise
        return assignment, True


def _lock_job(job):
    from jobs.models import ManagedJob

    return (
        ManagedJob.objects.select_for_update(of=("self",))
        .select_related(
            "client",
            "client__profile",
            "source_quote_request",
            "source_quote",
            "source_quote__quote_request",
        )
        .get(pk=job.pk)
    )


def _void_previous_manager_quotes(*, job, old_manager, now: datetime) -> list[int]:
    """Void (never delete) every draft/sent quote from the previous manager."""
    from quotes.models import (
        ManagerCalculatorQuote,
        ManagerCalculatorQuoteAuditLog,
        Quote,
        QuoteOfferStatus,
    )

    quote_request = _source_quote_request(job)
    voided_quote_ids: list[int] = []
    quote_filter = Q()
    if quote_request is not None:
        quote_filter |= Q(quote_request=quote_request)
    if getattr(job, "source_quote_id", None):
        quote_filter |= Q(pk=job.source_quote_id)
    quotes = Quote.objects.none()
    if quote_filter:
        quotes = (
            Quote.objects.filter(quote_filter)
            .filter(
                Q(created_by_id=old_manager.pk)
                | Q(shop__owner_id=old_manager.pk)
                | Q(manager_calculator_quote__manager_id=old_manager.pk)
                | Q(quote_request__assigned_manager_id=old_manager.pk)
            )
            .distinct()
        )
    active_quote_statuses = {
        QuoteOfferStatus.PENDING,
        QuoteOfferStatus.MODIFIED,
        QuoteOfferStatus.SENT,
        QuoteOfferStatus.REVISED,
    }
    for quote in quotes:
        voided_quote_ids.append(quote.pk)
        if quote.status == QuoteOfferStatus.ACCEPTED:
            continue
        if quote.status in active_quote_statuses:
            quote.status = QuoteOfferStatus.DECLINED
        quote.client_quote_status = "voided"
        quote.rejected_at = quote.rejected_at or now
        quote.rejection_reason = "Manager assignment voided"
        quote.rejection_message = "This quote was withdrawn because the job moved to another manager."
        quote.save(
            update_fields=[
                "status",
                "client_quote_status",
                "rejected_at",
                "rejection_reason",
                "rejection_message",
                "updated_at",
            ]
        )

    calc_filter = Q()
    if quote_request is not None:
        calc_filter |= Q(quote_request=quote_request)
    if voided_quote_ids:
        calc_filter |= Q(quote_id__in=voided_quote_ids)
    if calc_filter:
        records = ManagerCalculatorQuote.objects.filter(
            manager_id=old_manager.pk
        ).filter(calc_filter)
        for record in records:
            if record.status in {
                ManagerCalculatorQuote.Status.ACCEPTED,
                ManagerCalculatorQuote.Status.PAID,
            }:
                continue
            was_active = record.status in {
                ManagerCalculatorQuote.Status.DRAFT,
                ManagerCalculatorQuote.Status.SENT,
                ManagerCalculatorQuote.Status.VIEWED,
            }
            if was_active:
                record.status = ManagerCalculatorQuote.Status.VOIDED
                record.superseded_at = record.superseded_at or now
                record.save(update_fields=["status", "superseded_at", "updated_at"])
                ManagerCalculatorQuoteAuditLog.objects.create(
                    quote=record,
                    event="voided",
                    metadata={"reason": "manager_switched", "voided_at": now.isoformat()},
                )
            if record.quote_id and record.quote_id not in voided_quote_ids:
                quote = Quote.objects.filter(pk=record.quote_id).first()
                if quote is not None and quote.status != QuoteOfferStatus.ACCEPTED:
                    if quote.status in active_quote_statuses:
                        quote.status = QuoteOfferStatus.DECLINED
                    quote.client_quote_status = "voided"
                    quote.rejected_at = quote.rejected_at or now
                    quote.rejection_reason = "Manager assignment voided"
                    quote.rejection_message = (
                        "This quote was withdrawn because the job moved to another manager."
                    )
                    quote.save(
                        update_fields=[
                            "status",
                            "client_quote_status",
                            "rejected_at",
                            "rejection_reason",
                            "rejection_message",
                            "updated_at",
                        ]
                    )
                    voided_quote_ids.append(quote.pk)
    return voided_quote_ids


def switch_manager(
    *,
    job,
    target: str | int,
    now: datetime | None = None,
):
    """Switch a job's manager to a chosen manager_id or "auto".

    Caller authorization and manager-added exemption are checked by the view /
    wrapper; this function enforces every state rule inside one locked
    transaction. Returns (new_assignment, idempotent_bool).
    """
    from accounts.services.manager_recommendation import (
        pick_manager_for_job,
        ranked_manager_entries_for_job,
    )
    from quotes.choices import QuoteOfferStatus
    from quotes.models import Quote

    now = now or timezone.now()
    JobManagerAssignment = _assignment_model()
    raw_target = str(target if target is not None else "").strip()
    auto_target = raw_target.lower() == "auto"

    with transaction.atomic():
        locked_job = _lock_job(job)
        if is_manager_added_job(locked_job):
            raise ManagerAssignmentError(
                "manager_added_client_exempt",
                "This client was added directly by a manager and cannot switch managers here.",
                http_status=403,
            )

        active = (
            JobManagerAssignment.objects.select_for_update()
            .filter(job=locked_job, status__in=_active_statuses())
            .order_by("-assigned_at", "-id")
            .first()
        )
        requested_manager = None
        if not auto_target:
            requested_manager = resolve_manager(raw_target)

        # Idempotent repeat: request targets the manager already active.
        if active is not None and not auto_target and requested_manager is not None:
            if active.manager_id == requested_manager.pk:
                return active, True
        if active is not None and auto_target:
            # A repeated auto switch after a successful auto switch returns the
            # current state; so does an auto request whose current active
            # manager is still the top-ranked choice.
            metadata = locked_job.workflow_metadata or {}
            last_switch = (
                metadata.get("last_manager_switch")
                if isinstance(metadata, dict)
                else None
            )
            if (
                isinstance(last_switch, dict)
                and str(last_switch.get("target") or "") == "auto"
                and str(last_switch.get("manager_id") or "") == str(active.manager_id)
            ):
                return active, True
            auto_excluded = set(voided_manager_ids_for_job(locked_job))
            auto_candidate = pick_manager_for_job(
                job=locked_job, now=now, exclude_manager_ids=auto_excluded
            )
            if auto_candidate is not None and auto_candidate.pk == active.manager_id:
                return active, True

        if is_paid_job(locked_job):
            raise ManagerAssignmentError(
                "job_already_paid",
                "A paid or escrowed job can no longer switch managers.",
                http_status=409,
            )

        # Determine the assignable previous assignment and reason.
        old = None
        reason = None
        if active is not None:
            if active.status in {
                JobManagerAssignment.Status.ACCEPTED,
                JobManagerAssignment.Status.QUOTED,
            } or active.responded_at is not None:
                raise ManagerAssignmentError(
                    "manager_already_responded",
                    "The manager already accepted or quoted this job; switching is not allowed.",
                    http_status=409,
                )
            if active.deadline_at is not None and active.deadline_at > now:
                raise ManagerAssignmentError(
                    "response_window_open",
                    "The manager still has time to respond before the deadline.",
                    http_status=409,
                )
            old = active
            reason = "no_response"
        else:
            latest = (
                JobManagerAssignment.objects.select_for_update()
                .filter(job=locked_job)
                .order_by("-assigned_at", "-id")
                .first()
            )
            if latest is not None and latest.status == JobManagerAssignment.Status.DECLINED:
                old = latest
                reason = "declined"
            elif latest is not None and latest.status == JobManagerAssignment.Status.NO_RESPONSE:
                old = latest
                reason = "no_response"
            else:
                # A repeated auto switch after a successful switch is idempotent
                # when there is no pending/declined assignment to switch from.
                if auto_target and latest is not None and latest.status == JobManagerAssignment.Status.VOIDED:
                    raise ManagerAssignmentError(
                        "response_window_open",
                        "The new manager still has time to respond before the deadline.",
                        http_status=409,
                    )
                raise ManagerAssignmentError(
                    "no_switchable_assignment",
                    "There is no declined or timed-out manager assignment to switch.",
                    http_status=409,
                )

            if old.status == JobManagerAssignment.Status.PENDING:
                reason = "no_response"

        # Once a quote has been accepted or the job has an accepted quote/payment.
        quote_request = _source_quote_request(locked_job)
        if quote_request is not None:
            if quote_request.quotes.filter(status=QuoteOfferStatus.ACCEPTED).exists():
                raise ManagerAssignmentError(
                    "quote_already_accepted",
                    "The client already accepted a quote; switching is not allowed.",
                    http_status=409,
                )
        if getattr(locked_job, "source_quote_id", None):
            source_quote = Quote.objects.filter(pk=locked_job.source_quote_id).first()
            if source_quote is not None and source_quote.status == QuoteOfferStatus.ACCEPTED:
                raise ManagerAssignmentError(
                    "quote_already_accepted",
                    "The client already accepted a quote; switching is not allowed.",
                    http_status=409,
                )

        switches_used = JobManagerAssignment.objects.filter(job=locked_job).filter(
            Q(voided_at__isnull=False)
            | Q(status=JobManagerAssignment.Status.VOIDED)
        ).count()
        if switches_used >= max_switches_per_job():
            raise ManagerAssignmentError(
                "switch_limit_reached",
                "This job has reached its maximum number of manager switches.",
                http_status=409,
            )

        excluded = set(voided_manager_ids_for_job(locked_job))
        if old is not None:
            excluded.add(old.manager_id)

        if auto_target:
            new_manager = pick_manager_for_job(
                job=locked_job, now=now, exclude_manager_ids=excluded
            )
            if new_manager is None:
                raise ManagerAssignmentError(
                    "no_eligible_manager",
                    "No verified manager is available for this job right now.",
                    http_status=409,
                )
            assigned_by = JobManagerAssignment.AssignedBy.PRINTY_AUTO
        else:
            if requested_manager is None:
                raise ManagerAssignmentError(
                    "manager_not_found",
                    "Manager not found.",
                    http_status=404,
                )
            entries = ranked_manager_entries_for_job(
                job=locked_job, now=now, exclude_manager_ids=excluded
            )
            eligible_ids = {entry["manager"].pk for entry in entries}
            if requested_manager.pk not in eligible_ids:
                raise ManagerAssignmentError(
                    "manager_not_eligible",
                    "This manager is not verified, eligible, or was already voided on this job.",
                    http_status=400,
                )
            new_manager = requested_manager
            assigned_by = JobManagerAssignment.AssignedBy.CLIENT

        # Previous assignment -> voided (retained, never deleted).
        old.status = JobManagerAssignment.Status.VOIDED
        old.voided_at = now
        old.voided_reason = reason
        old.save(
            update_fields=["status", "voided_at", "voided_reason", "updated_at"]
        )
        _void_previous_manager_quotes(
            job=locked_job, old_manager=old.manager, now=now
        )

        try:
            new_assignment = _create_assignment(
                job=locked_job,
                manager=new_manager,
                assigned_by=assigned_by,
                now=now,
            )
        except IntegrityError:
            raise ManagerAssignmentError(
                "active_assignment_exists",
                "This job already has an active manager assignment.",
                http_status=409,
            )

        metadata = dict(locked_job.workflow_metadata or {})
        metadata["last_manager_switch"] = {
            "target": "auto" if auto_target else "manager",
            "manager_id": new_manager.pk,
            "assignment_id": new_assignment.pk,
            "at": now.isoformat(),
        }
        locked_job.workflow_metadata = metadata
        locked_job.save(update_fields=["workflow_metadata", "updated_at"])
        notify_voided_manager(old)
        return new_assignment, False


def stateless_current_assignment(job):
    JobManagerAssignment = _assignment_model()
    refresh_overdue_assignments(job=job)
    return (
        JobManagerAssignment.objects.filter(job=job, status__in=_active_statuses())
        .order_by("-assigned_at", "-id")
        .first()
    )


# --- Manager response hooks -------------------------------------------------
def _active_assignment_for_manager(*, job=None, quote_request=None, manager):
    JobManagerAssignment = _assignment_model()
    qs = JobManagerAssignment.objects.filter(
        manager=manager, status__in=_active_statuses()
    )
    if job is not None:
        qs = qs.filter(job=job)
    if quote_request is not None:
        qs = qs.filter(
            Q(job__source_quote_request=quote_request)
            | Q(job__source_quote__quote_request=quote_request)
        )
    return qs.order_by("-assigned_at", "-id").first()


def mark_manager_responded_for_quote_request(
    quote_request, manager, *, status: str, now: datetime | None = None
):
    """Hook for existing manager actions (send quote / decline / accept)."""
    from jobs.manager_response_stats import record_manager_response

    now = now or timezone.now()
    assignment = _active_assignment_for_manager(
        quote_request=quote_request, manager=manager
    )
    if assignment is None:
        return None
    return record_manager_response(assignment, status=status, now=now)


def mark_manager_responded_for_job(job, manager, *, status: str, now: datetime | None = None):
    from jobs.manager_response_stats import record_manager_response

    now = now or timezone.now()
    assignment = _active_assignment_for_manager(job=job, manager=manager)
    if assignment is None:
        return None
    return record_manager_response(assignment, status=status, now=now)


__all__ = [
    "ManagerAssignmentError",
    "assignment_payload",
    "assign_manager",
    "choose_for_me",
    "is_manager_added_job",
    "job_client_user",
    "manager_desk_job_link",
    "mark_manager_responded_for_job",
    "mark_manager_responded_for_quote_request",
    "notify_new_manager_assignment",
    "notify_voided_manager",
    "resolve_manager",
    "stateless_current_assignment",
    "switch_manager",
    "voided_manager_ids_for_job",
]
