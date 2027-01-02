"""Job Ticket public references: canonical ``JT-...`` plus legacy ``QR-...`` aliases.

The canonical ticket root is ``quotes.models.QuoteRequest`` (customer-facing
name: "Job Ticket"). Its stored ``request_reference`` field holds the canonical
``JT-...`` value; every previously issued ``QR-...`` value is preserved in
``quotes.models.JobTicketReferenceAlias`` and keeps resolving to the same
ticket. References are identifiers, not credentials: possession of one never
grants access by itself. The ticket endpoint requires an authenticated role or
a contact-verified guest fallback, and the public track endpoints retain their
own phone/contact checks.
"""

from __future__ import annotations

import re
from typing import Any

from django.utils import timezone

from quotes.models import JobTicketReferenceAlias, QuoteRequest

CANONICAL_PREFIX = "JT"
LEGACY_PREFIX = "QR"

# Bare ``JT-<id>``/``QR-<id>`` and full dated ``JT-YYYYMMDD-NNNN`` forms; the
# trailing numeric segment is the ticket id (Law 10.1 fallback philosophy:
# the date segment is decorative, the id is the identity).
_TICKET_ID_FALLBACK = re.compile(r"(?:JT|QR)-(?:\d+-)?(\d+)")


def build_reference(prefix: str, instance_id: int, when=None) -> str:
    """Build a dated reference: ``<prefix>-YYYYMMDD-NNNN`` (zero-padded id)."""
    when = when or timezone.now()
    return f"{prefix}-{when:%Y%m%d}-{int(instance_id):04d}"


def build_ticket_reference(instance_id: int, when=None) -> str:
    """Canonical Job Ticket reference for a QuoteRequest id."""
    return build_reference(CANONICAL_PREFIX, instance_id, when=when)


def build_legacy_reference(instance_id: int, when=None) -> str:
    """Legacy (pre-rename) reference shape; used by audits/backfills only."""
    return build_reference(LEGACY_PREFIX, instance_id, when=when)


def normalize_ticket_reference(value: Any) -> str:
    """Normalise a user-supplied reference for lookup (strip + upper-case)."""
    return str(value or "").strip().upper()


def ticket_reference_key(value: Any) -> str:
    """Case-insensitive alias-table key for a reference value."""
    return normalize_ticket_reference(value)


def _request_queryset():
    return QuoteRequest.objects.select_related(
        "shop__owner",
        "created_by",
        "on_behalf_of",
        "assigned_manager",
        "created_by_manager",
        "source_draft",
    )


def public_reference_for_request(quote_request: Any | None) -> str:
    """Canonical public reference for a ticket root, without writing to the DB.

    Stored ``JT-...`` values win as-is. Blank or legacy ``QR-...`` stored
    values derive the canonical ``JT-...`` from the row id/creation date, so
    pre-migration rows already present the canonical reference while their
    stored legacy value keeps resolving through the alias resolver.
    """
    if quote_request is None:
        return ""
    stored = str(getattr(quote_request, "request_reference", "") or "").strip()
    if stored.upper().startswith("JT-"):
        return stored
    pk = getattr(quote_request, "pk", None) or getattr(quote_request, "id", None)
    if not pk:
        return stored
    return build_ticket_reference(
        pk, when=getattr(quote_request, "created_at", None) or timezone.now()
    )


def public_reference_for_job(managed_job: Any | None) -> str:
    """Canonical public reference for a job: its ticket root, else MJ fallback."""
    if managed_job is None:
        return ""
    quote_request = getattr(managed_job, "source_quote_request", None)
    if quote_request is not None:
        return public_reference_for_request(quote_request)
    from jobs.job_codes import job_code

    return job_code(managed_job)


def ticket_aliases_for_request(quote_request: Any | None) -> list[str]:
    """All preserved legacy references for a ticket, oldest first."""
    if quote_request is None or not getattr(quote_request, "pk", None):
        return []
    return list(
        JobTicketReferenceAlias.objects.filter(quote_request=quote_request)
        .order_by("created_at", "id")
        .values_list("reference", flat=True)
    )


def resolve_job_ticket_request(reference: Any):
    """Resolve a ticket reference to its ``QuoteRequest`` ticket root.

    Deterministic order: (1) stored canonical/legacy value on the row itself,
    (2) preserved alias table, (3) managed-job reference (``MJ-...``) via its
    ``source_quote_request`` (Law 10.1: one identity — a parcel/job code must
    never point at a ticket the ticket endpoint rejects), (4) id fallback for
    ``JT-<id>``/``QR-<id>`` and the full dated forms (trailing segment = id;
    the Law 10.1 fallback shape, accepted for either prefix), (5) bare
    numeric ticket id (the ``intake_id`` returned at creation). Returns
    ``None`` when nothing matches. Resolution is read-only and never creates
    records. References are identifiers, not credentials: callers must still
    enforce authentication/role or phone-contact checks.
    """
    canonical = normalize_ticket_reference(reference)
    if not canonical:
        return None
    queryset = _request_queryset()
    row = queryset.filter(request_reference__iexact=canonical).order_by("-id").first()
    if row is not None:
        return row
    alias = (
        JobTicketReferenceAlias.objects.filter(reference_key=canonical)
        .select_related("quote_request")
        .first()
    )
    if alias is not None and alias.quote_request_id:
        return alias.quote_request
    if canonical.startswith("MJ-"):
        from jobs.models import ManagedJob

        job = (
            ManagedJob.objects.filter(managed_reference__iexact=canonical)
            .select_related("source_quote_request")
            .order_by("-id")
            .first()
        )
        if job is not None and job.source_quote_request_id:
            return queryset.filter(pk=job.source_quote_request_id).first()
        return None
    match = _TICKET_ID_FALLBACK.fullmatch(canonical)
    if match:
        try:
            return queryset.filter(pk=int(match.group(1))).first()
        except (TypeError, ValueError):
            return None
    if canonical.isdigit():
        try:
            return queryset.filter(pk=int(canonical)).first()
        except (TypeError, ValueError):
            return None
    return None


def canonical_reference_for(reference: Any) -> str:
    """Resolve any ticket reference (JT or QR) to its canonical JT value."""
    quote_request = resolve_job_ticket_request(reference)
    return public_reference_for_request(quote_request) if quote_request is not None else ""


__all__ = [
    "CANONICAL_PREFIX",
    "LEGACY_PREFIX",
    "build_reference",
    "build_ticket_reference",
    "build_legacy_reference",
    "normalize_ticket_reference",
    "ticket_reference_key",
    "public_reference_for_request",
    "public_reference_for_job",
    "ticket_aliases_for_request",
    "resolve_job_ticket_request",
    "canonical_reference_for",
]
