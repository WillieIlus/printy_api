"""The one canonical ManagedJob resolver for a Job Ticket (QuoteRequest).

Deterministic preference order (never an unordered ``.first()``):

1. The job linked from the canonical paid ``Payment`` of the accepted quote
   (``Payment.managed_job`` where the payment is quote's and verified paid).
2. The job whose ``source_quote`` is the accepted quote.
3. Deterministic fallback: jobs sourced from the request itself, latest
   ``(created_at, id)`` first.

Duplicate jobs are an anomaly: they are logged loudly (and counted) instead of
being silently hidden, but resolution still returns the deterministic winner
so reads never fork. Viewing a ticket through this resolver is read-only; it
never creates a ``ManagedJob``.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)


def _accepted_quote_for_request(quote_request):
    from quotes.models import Quote

    return (
        quote_request.quotes.filter(status=Quote.ACCEPTED)
        .order_by("-accepted_at", "-id")
        .first()
    )


def _job_from_paid_payment(quote) -> Any | None:
    """Canonical paid Payment's job for an accepted quote, or None."""
    if quote is None:
        return None
    from payments.models import Payment

    payment = (
        Payment.objects.filter(
            quote=quote,
            status=Payment.STATUS_PAID,
            managed_job__isnull=False,
        )
        .select_related("managed_job")
        .order_by("-confirmed_at", "-id")
        .first()
    )
    return payment.managed_job if payment is not None else None


def _jobs_for_quote(quote, *, jobs: Iterable[Any] | None = None):
    """All jobs sourced from a quote, deterministically ordered, anomalies logged."""
    if quote is None:
        return []
    from jobs.models import ManagedJob

    if jobs is not None:
        rows = [job for job in jobs if getattr(job, "source_quote_id", None) == quote.pk]
    else:
        rows = list(
            ManagedJob.objects.filter(source_quote=quote).order_by("-created_at", "-id")
        )
    if len(rows) > 1:
        logger.warning(
            "Duplicate ManagedJobs for quote %s: ids=%s; canonical winner is id=%s",
            quote.pk,
            [getattr(row, "pk", None) for row in rows],
            getattr(rows[0], "pk", None),
        )
    return rows


def existing_managed_job_for_quote(quote):
    """Canonical existing job for a quote (creation dedupe), or None.

    Preference: paid-payment-linked job, then latest job sourced from the
    quote. Deterministic; safe to call inside a creation transaction.
    """
    if quote is None:
        return None
    job = _job_from_paid_payment(quote)
    if job is not None:
        return job
    rows = _jobs_for_quote(quote)
    return rows[0] if rows else None


def _fallback_job_for_request(quote_request, *, jobs: Iterable[Any] | None = None):
    if jobs is not None:
        rows = sorted(
            jobs,
            key=lambda job: (getattr(job, "created_at", None), getattr(job, "id", 0) or 0),
            reverse=True,
        )
    else:
        rows = list(
            quote_request.managed_jobs.order_by("-created_at", "-id")
        )
    if len(rows) > 1:
        logger.warning(
            "Multiple ManagedJobs sourced from ticket %s: ids=%s; canonical winner is id=%s",
            quote_request.pk,
            [getattr(row, "pk", None) for row in rows],
            getattr(rows[0], "pk", None),
        )
    return rows[0] if rows else None


def canonical_managed_job_for_request(quote_request, *, jobs: Iterable[Any] | None = None):
    """Resolve the one canonical ManagedJob for a Job Ticket, or None.

    ``jobs`` may supply an already-fetched/prefetched job list (dashboard
    rows) to resolve within memory; payment linkage is still consulted so the
    preference order is identical either way.
    """
    if quote_request is None or not getattr(quote_request, "pk", None):
        return None
    job_list = list(jobs) if jobs is not None else None

    accepted_quote = _accepted_quote_for_request(quote_request)
    if accepted_quote is not None:
        paid_job = _job_from_paid_payment(accepted_quote)
        if paid_job is not None:
            if job_list is not None:
                for candidate in job_list:
                    if candidate.pk == paid_job.pk:
                        return candidate
            return paid_job
        rows = _jobs_for_quote(accepted_quote, jobs=job_list)
        if rows:
            return rows[0]
    return _fallback_job_for_request(quote_request, jobs=job_list)


def duplicate_managed_job_count(quote_request) -> int:
    """How many jobs claim this ticket (surfaced as an anomaly signal, not hidden)."""
    if quote_request is None or not getattr(quote_request, "pk", None):
        return 0
    return quote_request.managed_jobs.count()


__all__ = [
    "canonical_managed_job_for_request",
    "existing_managed_job_for_quote",
    "duplicate_managed_job_count",
]
