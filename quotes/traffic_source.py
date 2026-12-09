"""Traffic-source capture for quote requests.

Stores the first-touch attribution on the QuoteRequest itself:
``utm_source`` / ``utm_medium`` / ``utm_campaign`` plus the first-visit
referrer. Values come from the creation request - explicit payload fields
(``utm_source=...`` etc., typically sent by the frontend from its first-visit
storage), query parameters, or the ``Referer`` header as a fallback for the
referrer. Blank means unknown; captured values are never overwritten by a
later visit (fill-blank only).
"""
from __future__ import annotations

from django.db.models import Count, Q

TRAFFIC_SOURCE_FIELDS = (
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "first_visit_referrer",
)

# Only this field also accepts the short ``referrer`` alias.
_FIELD_ALIASES = {
    "utm_source": ("utm_source",),
    "utm_medium": ("utm_medium",),
    "utm_campaign": ("utm_campaign",),
    "first_visit_referrer": (
        "first_visit_referrer",
        "first_referrer",
        "referrer",
        "referer",
    ),
}

# Nested payload dicts that may carry the attribution.
_NESTED_KEYS = (
    "traffic_source",
    "request_details",
    "request_details_snapshot",
)

PAID_JOB_PAYMENT_STATUSES = (
    "confirmed",
    "release_ready",
    "payout_on_hold",
    "released",
)

UNKNOWN_SOURCE_LABEL = "(none)"


def _max_length(field: str) -> int:
    from quotes.models import QuoteRequest

    return QuoteRequest._meta.get_field(field).max_length


def _clean(value, field: str) -> str:
    return str(value or "").strip()[: _max_length(field)]


def normalize_traffic_source(source) -> dict[str, str]:
    """Clean one source dict into the four stored fields (missing -> "")."""
    source = source if isinstance(source, dict) else {}
    cleaned: dict[str, str] = {}
    for field in TRAFFIC_SOURCE_FIELDS:
        value = ""
        for alias in _FIELD_ALIASES[field]:
            if source.get(alias) not in (None, ""):
                value = _clean(source.get(alias), field)
                break
        cleaned[field] = value
    return cleaned


def traffic_source_from_payload(payload) -> dict[str, str]:
    """Attribution from a payload dict, checking nested snapshot dicts too."""
    if not isinstance(payload, dict):
        return normalize_traffic_source(None)
    candidates = [payload]
    for key in _NESTED_KEYS:
        nested = payload.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
    merged: dict[str, str] = {}
    for candidate in candidates:
        cleaned = normalize_traffic_source(candidate)
        for field, value in cleaned.items():
            if value and not merged.get(field):
                merged[field] = value
    return normalize_traffic_source(merged)


def traffic_source_from_request(request) -> dict[str, str]:
    """Attribution from an HTTP request: body, then query, then Referer."""
    if request is None:
        return normalize_traffic_source(None)
    data = getattr(request, "data", None)
    if not data:
        # Plain Django requests (no DRF parsing) carry form data in POST.
        post = getattr(request, "POST", None)
        if post:
            try:
                data = post.dict() if hasattr(post, "dict") else dict(post)
            except Exception:  # pragma: no cover - exotic request doubles
                data = None
    merged = traffic_source_from_payload(data)

    query = getattr(request, "query_params", None)
    if query is None:
        query = getattr(request, "GET", None)
    if query is not None:
        try:
            from_query = {
                field: query.get(field)
                for field in TRAFFIC_SOURCE_FIELDS
                if query.get(field)
            }
        except Exception:  # pragma: no cover - exotic request doubles
            from_query = {}
        for field, value in normalize_traffic_source(from_query).items():
            if value and not merged.get(field):
                merged[field] = value

    if not merged.get("first_visit_referrer"):
        meta = getattr(request, "META", {}) or {}
        referrer = (
            meta.get("HTTP_X_FIRST_VISIT_REFERRER")
            or meta.get("HTTP_REFERER")
            or ""
        )
        if referrer:
            merged["first_visit_referrer"] = _clean(referrer, "first_visit_referrer")
    return normalize_traffic_source(merged)


def merge_traffic_sources(*sources) -> dict[str, str]:
    """Merge sources left-to-right; later non-empty values win per field."""
    merged: dict[str, str] = {}
    for source in sources:
        for field, value in normalize_traffic_source(source).items():
            if value:
                merged[field] = value
    return normalize_traffic_source(merged)


def traffic_source_kwargs(source) -> dict[str, str]:
    """Create-kwargs for QuoteRequest from a source dict (non-empty only)."""
    return {field: value for field, value in normalize_traffic_source(source).items() if value}


def apply_traffic_source(instance, source) -> list[str]:
    """Fill blank attribution fields on ``instance``; never overwrite.

    Returns the field names that were set (unsaved - caller persists).
    """
    cleaned = normalize_traffic_source(source)
    changed = []
    for field in TRAFFIC_SOURCE_FIELDS:
        if cleaned[field] and not getattr(instance, field, ""):
            setattr(instance, field, cleaned[field])
            changed.append(field)
    return changed


def traffic_source_stats() -> list[dict]:
    """Quote requests and paid jobs per (utm_source, utm_medium, utm_campaign).

    Paid means a linked ManagedJob in a paid-into-escrow payment status
    (confirmed / release_ready / payout_on_hold / released). Blank source
    values are reported as ``(none)``. Rows are ordered by source, then
    medium, then campaign, with the unknown row last.
    """
    from quotes.models import QuoteRequest

    rows = (
        QuoteRequest.objects.values("utm_source", "utm_medium", "utm_campaign")
        .annotate(
            quote_requests=Count("id", distinct=True),
            paid_jobs=Count(
                "managed_jobs",
                filter=Q(managed_jobs__payment_status__in=PAID_JOB_PAYMENT_STATUSES),
                distinct=True,
            ),
        )
        .order_by("utm_source", "utm_medium", "utm_campaign")
    )
    stats = [
        {
            "utm_source": row["utm_source"] or UNKNOWN_SOURCE_LABEL,
            "utm_medium": row["utm_medium"] or UNKNOWN_SOURCE_LABEL,
            "utm_campaign": row["utm_campaign"] or UNKNOWN_SOURCE_LABEL,
            "quote_requests": row["quote_requests"],
            "paid_jobs": row["paid_jobs"],
        }
        for row in rows
    ]
    stats.sort(
        key=lambda row: (
            row["utm_source"] == UNKNOWN_SOURCE_LABEL,
            row["utm_source"],
            row["utm_medium"],
            row["utm_campaign"],
        )
    )
    return stats


__all__ = [
    "TRAFFIC_SOURCE_FIELDS",
    "PAID_JOB_PAYMENT_STATUSES",
    "UNKNOWN_SOURCE_LABEL",
    "normalize_traffic_source",
    "traffic_source_from_payload",
    "traffic_source_from_request",
    "merge_traffic_sources",
    "traffic_source_kwargs",
    "apply_traffic_source",
    "traffic_source_stats",
]
