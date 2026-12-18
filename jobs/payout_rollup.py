"""Shared job-level payout rollup (2.2).

A job's ``payment_status`` becomes ``released`` only when EVERY payout row
expected for that job (manager and/or shop, depending on what the frozen split
owes) is released. This is used by the manual release service, the auto B2C
path and the batched payout-run callback so all paths agree.
"""
from __future__ import annotations

from jobs.models import ManagedJobPayout as P


def expected_payout_roles(job) -> list[str]:
    """Roles that are owed a payout for this job, from the auto-payout evaluator."""
    from jobs.auto_payouts import evaluate_job

    ev = evaluate_job(job)
    roles = sorted({payee.role for payee in ev.payees if payee.amount and payee.amount > 0})
    if roles:
        return roles
    # Fallback for legacy/manual data: keep any role that already has a row.
    return sorted(set(P.objects.filter(managed_job=job).values_list("recipient_role", flat=True)))


def all_expected_payouts_released(job) -> bool:
    """True only when every expected payout row exists and is released."""
    rows = list(P.objects.filter(managed_job=job))
    if not rows:
        return False
    expected = expected_payout_roles(job)
    if not expected:
        return False
    by_role: dict[str, list] = {}
    for row in rows:
        by_role.setdefault(row.recipient_role, []).append(row)
    for role in expected:
        role_rows = by_role.get(role) or []
        if not role_rows:
            return False
        if any(row.status != P.STATUS_RELEASED for row in role_rows):
            return False
    return True


__all__ = ["expected_payout_roles", "all_expected_payouts_released"]
