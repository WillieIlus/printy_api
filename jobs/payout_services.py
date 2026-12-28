"""Manual payout release services for managed jobs."""

from __future__ import annotations

from decimal import Decimal

from common.money import money
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from jobs.audit_services import EVENT_PAYOUT_RELEASED, record_job_status_event
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import ManagedJob, ManagedJobPayout
from jobs.payout_rollup import all_expected_payouts_released
from jobs.payout_state import (
    MANUAL_RELEASE_BLOCKED_CODES,
    PayoutTransitionError,
    SOURCE_MANUAL,
    assert_manual_release_allowed,
    transition,
)
from payments.models import Payment


class PayoutReleaseError(ValidationError):
    """Refusal to release escrow payouts, with a stable machine-readable code.

    Subclasses Django's ``ValidationError`` so existing callers and Django
    admin code that catch ``ValidationError`` keep working. API views return
    ``{"detail": ..., "code": exc.code}``.
    """

    def __init__(self, message, *, code: str = "release_blocked"):
        super().__init__(message)
        self.code = code


# Escrow is released only after the job is COMPLETED (buyer handover
# confirmation, GPS/no-code confirmation where offered, or an admin dispute
# decision that leaves the job completed). READY/DELIVERED/IN_PRODUCTION jobs
# are never paid out; those return the structured code ``job_not_completed``.
RELEASE_ALLOWED_JOB_STATUSES = {ManagedJobStatus.COMPLETED}
PAYMENT_CONFIRMED_STATUSES = {
    ManagedJobPaymentStatus.CONFIRMED,
    ManagedJobPaymentStatus.RELEASE_READY,
    ManagedJobPaymentStatus.RELEASED,
}


def _money(value) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return money(value)


def _has_confirmed_payment(managed_job: ManagedJob) -> bool:
    if str(managed_job.payment_status) in PAYMENT_CONFIRMED_STATUSES:
        return True
    if managed_job.canonical_payments.filter(status=Payment.STATUS_PAID).exists():
        return True
    source_quote = getattr(managed_job, "source_quote", None)
    return bool(source_quote and source_quote.payments.filter(status=Payment.STATUS_PAID).exists())


def _release_reference(managed_job: ManagedJob, role: str) -> str:
    return f"MANUAL-{managed_job.managed_reference or managed_job.id}-{role}"[:100]


def _promised_split(managed_job: ManagedJob) -> dict | None:
    """The authoritative QuoteFinancialSplit values promised for this job."""
    from jobs.settlement_compat import get_financial_split_for_job

    return get_financial_split_for_job(managed_job)


def _promised_manager_payout(managed_job: ManagedJob) -> Decimal:
    """The manager share the authoritative QuoteFinancialSplit promised.

    ManagedJob.broker_payout is populated from this same split at job creation
    and is the value actually paid. This is only consulted to detect the
    failure mode where a promised manager payout never made it onto the job, so
    that it is refused loudly instead of being silently skipped.
    """
    split = _promised_split(managed_job) or {}
    return _money(split.get("broker_payout"))


def _release_payout(*, managed_job: ManagedJob, released_by, role: str, recipient, amount: Decimal, assignment=None, released_at, transfer_reference: str = ""):
    """Mark one party's payout released by MANUAL transfer.

    Goes through jobs.payout_state (Prompt 7 PART 2): a payout whose B2C
    transfer is in flight, that needs admin review, or that was cancelled is
    refused instead of being overwritten -- otherwise a manual release could
    pay a party twice. The caller holds the job row lock.
    """
    payout = (
        ManagedJobPayout.objects.select_for_update(of=("self",))
        .filter(managed_job=managed_job, recipient_role=role)
        .first()
    )
    created = payout is None
    if created:
        payout = ManagedJobPayout(
            managed_job=managed_job,
            recipient_role=role,
            amount=amount,
            status=ManagedJobPayout.STATUS_PENDING,
            metadata={"release_mode": "manual"},
        )
    if payout.status == ManagedJobPayout.STATUS_RELEASED:
        return payout, False
    blocked_code = MANUAL_RELEASE_BLOCKED_CODES.get(payout.status, "release_blocked")
    try:
        assert_manual_release_allowed(payout)
    except PayoutTransitionError as exc:
        raise PayoutReleaseError("; ".join(exc.messages), code=blocked_code) from exc
    previous_status = payout.status
    payout.assignment = assignment or payout.assignment
    payout.recipient = recipient or payout.recipient
    payout.amount = amount
    payout.released_at = payout.released_at or released_at
    payout.released_by = payout.released_by or released_by
    payout.release_reference = payout.release_reference or _release_reference(managed_job, role)
    payout.disbursement_mode = ManagedJobPayout.DISBURSEMENT_MANUAL
    payout.transfer_reference = transfer_reference or payout.transfer_reference or payout.release_reference
    payout.waiting_reason = ""
    payout.waiting_detail = ""
    if not created:
        # A payout that previously failed (or waited) is being retried by hand,
        # so clear the failure trail and persist who retried it.
        payout.failure_reason = ""
        payout.failed_at = None
        metadata = dict(payout.metadata or {})
        metadata.setdefault("release_mode", "manual")
        metadata["retried_at"] = released_at.isoformat()
        metadata["retried_by"] = getattr(released_by, "id", None)
        payout.metadata = metadata
    try:
        transition(
            payout,
            ManagedJobPayout.STATUS_RELEASED,
            source=SOURCE_MANUAL,
            actor=released_by,
            reason="manual release",
            amount=str(amount),
            previous=previous_status if not created else None,
        )
    except PayoutTransitionError as exc:
        raise PayoutReleaseError("; ".join(exc.messages), code=blocked_code) from exc
    payout.save()
    return payout, True


def record_payout_failure(
    *,
    managed_job: ManagedJob,
    role: str,
    reason: str,
    recipient=None,
    amount: Decimal | None = None,
    assignment=None,
    provider_response: dict | None = None,
) -> ManagedJobPayout:
    """Persist a failed payout without ever marking it as successfully paid.

    The row is kept (never deleted) so the failure is auditable, and it stays
    retryable: a later release call re-uses this same row, so a retry can
    never produce a duplicate transfer. A released, cancelled or in-flight
    payout is never downgraded (jobs.payout_state refuses the edge).
    """
    with transaction.atomic():
        payout = (
            ManagedJobPayout.objects.select_for_update(of=("self",))
            .filter(managed_job=managed_job, recipient_role=role)
            .first()
        )
        if payout is None:
            payout = ManagedJobPayout(
                managed_job=managed_job,
                recipient_role=role,
                amount=amount if amount is not None else Decimal("0.00"),
                status=ManagedJobPayout.STATUS_PENDING,
                disbursement_mode=ManagedJobPayout.DISBURSEMENT_MANUAL,
            )
        payout.recipient = recipient or payout.recipient
        payout.assignment = assignment or payout.assignment
        if amount is not None:
            payout.amount = amount
        payout.failure_reason = reason
        payout.provider_response = provider_response or payout.provider_response or {}
        payout.failed_at = payout.failed_at or timezone.now()
        transition(payout, ManagedJobPayout.STATUS_FAILED, source=SOURCE_MANUAL, reason=reason)
        payout.save()
    return payout


@transaction.atomic
def release_managed_job_payouts(*, managed_job: ManagedJob, released_by) -> dict:
    managed_job = (
        ManagedJob.objects.select_for_update(of=("self",))
        .select_related("broker", "assigned_shop", "assigned_shop__owner", "source_quote")
        .get(pk=managed_job.pk)
    )
    if managed_job.payout_hold:
        raise PayoutReleaseError("Payout is on hold for this job.", code="payout_hold")
    if str(managed_job.status) not in RELEASE_ALLOWED_JOB_STATUSES:
        raise PayoutReleaseError(
            "Payout can only be released after the job is completed. "
            "The buyer must confirm handover (or an admin must resolve a dispute "
            "with the job completed) before escrow is released.",
            code="job_not_completed",
        )
    if not _has_confirmed_payment(managed_job):
        raise PayoutReleaseError(
            "Client payment must be confirmed before payout release.",
            code="payment_not_confirmed",
        )

    active_assignment = (
        managed_job.assignments.select_related("assigned_shop", "assigned_shop__owner")
        .filter(reassigned_from__isnull=True)
        .first()
    )
    released_at = timezone.now()
    released = []
    changed_any = False

    manager_amount = _money(managed_job.broker_payout)
    promised_manager_amount = _promised_manager_payout(managed_job)
    if promised_manager_amount > 0 and (not managed_job.broker_id or manager_amount <= 0):
        # The split promised this manager money but the job cannot pay it: either
        # the job never received the value, or it has no manager recipient at
        # all. Releasing only the shop would silently swallow the manager's
        # share, so refuse the whole release and surface the discrepancy.
        raise PayoutReleaseError(
            "Manager payout is owed but this job cannot pay it"
            + (" (no broker on the job)." if not managed_job.broker_id else " (the job carries no broker_payout).")
            + f" Authoritative split promises {promised_manager_amount}. "
            "Re-derive the job from its QuoteFinancialSplit before releasing.",
            code="payout_split_mismatch",
        )
    if manager_amount > 0 and managed_job.broker_id:
        payout, changed = _release_payout(
            managed_job=managed_job,
            released_by=released_by,
            role=ManagedJobPayout.RECIPIENT_ROLE_MANAGER,
            recipient=managed_job.broker,
            amount=manager_amount,
            released_at=released_at,
            transfer_reference=f"MANUAL-MANAGER-{managed_job.managed_reference or managed_job.id}",
        )
        released.append(payout)
        changed_any = changed_any or changed

    shop_amount = _money(getattr(active_assignment, "shop_payout", None))
    shop_owner = getattr(getattr(active_assignment, "assigned_shop", None), "owner", None)
    split = _promised_split(managed_job)
    promised_shop_amount = _money(split.get("shop_payout") if split else 0)
    if shop_amount > 0 and shop_owner is None:
        raise PayoutReleaseError(
            "Shop payout is owed but this job has no active shop owner "
            "(the active assignment is missing or its shop has no owner).",
            code="payout_split_mismatch",
        )
    if promised_shop_amount > 0 and (active_assignment is None or shop_amount <= 0 or shop_owner is None):
        raise PayoutReleaseError(
            "Shop payout is owed but this job cannot pay it"
            + (" (no active assignment)." if active_assignment is None else " (the assignment carries no shop_payout).")
            + f" Authoritative split promises {promised_shop_amount}. "
            "Re-derive the job from its QuoteFinancialSplit before releasing.",
            code="payout_split_mismatch",
        )
    if shop_amount > 0 and shop_owner is not None:
        payout, changed = _release_payout(
            managed_job=managed_job,
            released_by=released_by,
            role=ManagedJobPayout.RECIPIENT_ROLE_SHOP,
            recipient=shop_owner,
            amount=shop_amount,
            assignment=active_assignment,
            released_at=released_at,
            transfer_reference=f"MANUAL-SHOP-{active_assignment.id or managed_job.id}",
        )
        released.append(payout)
        changed_any = changed_any or changed

    if not released:
        raise PayoutReleaseError("No payout records could be released for this job.", code="no_payouts")

    # Reconciliation: the money that leaves Printy (payouts) plus the money
    # Printy keeps (printy_fee) must equal what the client paid. Printy's fee
    # is never a manager payout, so it is reported separately.
    printy_fee = _money(split.get("printy_fee") if split else managed_job.printy_fee)
    client_total = _money(managed_job.client_total)
    paid_by_role = {payout.recipient_role: _money(payout.amount) for payout in released}
    total_paid = sum(paid_by_role.values(), Decimal("0.00"))
    reconciliation = {
        "manager_payout": str(paid_by_role.get(ManagedJobPayout.RECIPIENT_ROLE_MANAGER, Decimal("0.00"))),
        "shop_payout": str(paid_by_role.get(ManagedJobPayout.RECIPIENT_ROLE_SHOP, Decimal("0.00"))),
        "printy_fee": str(printy_fee),
        "total_paid_out": str(total_paid),
        "client_total": str(client_total),
        "balances": str(client_total - total_paid - printy_fee),
        "reconciled": (client_total - total_paid - printy_fee) == Decimal("0.00"),
    }

    # 2.2: only mark the job released when EVERY expected payout row (manager
    # and/or shop) is released -- not merely because one party was paid.
    if (
        str(managed_job.payment_status) != ManagedJobPaymentStatus.RELEASED
        and all_expected_payouts_released(managed_job)
    ):
        managed_job.payment_status = ManagedJobPaymentStatus.RELEASED
        managed_job.save(update_fields=["payment_status", "updated_at"])

    if changed_any:
        record_job_status_event(
            managed_job=managed_job,
            event_type=EVENT_PAYOUT_RELEASED,
            actor=released_by,
            summary="Manual payout released.",
            metadata={
                "payout_ids": [payout.id for payout in released],
                "recipient_roles": [payout.recipient_role for payout in released],
                "release_mode": "manual",
                "reconciliation": reconciliation,
            },
        )

    return {
        "managed_job": managed_job,
        "payouts": released,
        "created_or_updated": changed_any,
        "reconciliation": reconciliation,
    }
