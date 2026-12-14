"""Shared finishing-option reader for buyer tracking and the printer workflow.

Finishing choices are written to different snapshot shapes depending on how a
job was created (root request_snapshot, nested request_snapshot, or
calculator_inputs; plus QuoteItem finishing rows).  Both projections read this
one helper so they can never disagree about whether a job has a finishing step.
"""
from __future__ import annotations

import re
from typing import Any

EMPTY_FINISHING_VALUES = frozenset(
    {"", "none", "no", "no-lamination", "no_lamination", "n/a", "null", "false"}
)
LIST_FINISHING_KEYS = ("finishings", "finishing_list", "finishing_options")
SCALAR_FINISHING_KEYS = (
    "lamination",
    "cover_lamination",
    "cover_lamination_mode",
    "binding_type",
    "folding",
    "cut_type",
)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _normalise_label(value: Any) -> str:
    if isinstance(value, dict):
        value = (
            value.get("label")
            or value.get("name")
            or value.get("value")
            or value.get("slug")
            or value.get("finishing_name")
            or value.get("title")
        )
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower() in EMPTY_FINISHING_VALUES:
        return ""
    if any(char.isupper() for char in text) or " " in text:
        return re.sub(r"\s+", " ", text)
    spaced = re.sub(r"[-_]+", " ", text.lower()).strip()
    return spaced[:1].upper() + spaced[1:] if spaced else ""


def _dedupe_key(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()


def _add_label(values: list[str], seen: set[str], label: Any) -> None:
    normalised = _normalise_label(label)
    if not normalised:
        return
    key = _dedupe_key(normalised)
    if not key or key in seen:
        return
    seen.add(key)
    values.append(normalised)


def _snapshot_sources(quote_request) -> list[dict[str, Any]]:
    if quote_request is None:
        return []
    root = quote_request.request_snapshot if isinstance(quote_request.request_snapshot, dict) else {}
    sources: list[dict[str, Any]] = []

    def add(candidate) -> None:
        if isinstance(candidate, dict) and candidate not in sources:
            sources.append(candidate)

    add(root)
    nested = root.get("request_snapshot")
    add(nested)
    add(root.get("calculator_inputs"))
    add(root.get("request_details"))
    if isinstance(nested, dict):
        add(nested.get("calculator_inputs"))
        add(nested.get("request_details"))
    # Some legacy snapshots nest calculator_inputs inside request_details.
    for source in list(sources):
        add(source.get("calculator_inputs"))
    draft = getattr(quote_request, "source_draft", None)
    if draft is not None:
        add(getattr(draft, "calculator_inputs_snapshot", None))
    return sources


def _read_source(source: dict[str, Any], values: list[str], seen: set[str]) -> None:
    for key in LIST_FINISHING_KEYS:
        raw = source.get(key)
        if isinstance(raw, list):
            for entry in raw:
                _add_label(values, seen, entry)
    if _truthy(source.get("corner_rounding")):
        _add_label(values, seen, "Corner rounding")
    if isinstance(source.get("cutting"), bool):
        if source.get("cutting"):
            _add_label(values, seen, "Cutting")
    elif source.get("cutting") not in (None, ""):
        raw_cutting = str(source.get("cutting") or "").strip().lower()
        _add_label(values, seen, "Cutting" if raw_cutting in {"1", "true", "yes", "on"} else source.get("cutting"))
    for key in SCALAR_FINISHING_KEYS:
        raw = source.get(key)
        if isinstance(raw, list):
            for entry in raw:
                _add_label(values, seen, entry)
            continue
        if key in {"cover_lamination", "cover_lamination_mode"}:
            mode = str(raw or "").strip().lower()
            if mode in {"front", "back", "both"}:
                _add_label(values, seen, "Cover lamination")
            elif key == "cover_lamination" and mode not in EMPTY_FINISHING_VALUES:
                _add_label(values, seen, raw)
            continue
        if isinstance(raw, dict):
            _add_label(values, seen, raw)
        else:
            _add_label(values, seen, raw)


def finishing_labels(job) -> list[str]:
    """Normalised, de-duplicated finishing options for a ManagedJob.

    Reads the root snapshot, nested request_snapshot, calculator_inputs and
    request_details (all shapes used by calculator, manager and manual intake),
    then the canonical QuoteItem finishing rows.
    """
    quote_request = getattr(job, "source_quote_request", None)
    if quote_request is None and hasattr(job, "items"):
        # Also allow a QuoteRequest to be passed directly for convenience.
        quote_request = job
    values: list[str] = []
    seen: set[str] = set()
    for source in _snapshot_sources(quote_request):
        _read_source(source, values, seen)
    if quote_request is not None:
        try:
            items = quote_request.items.all()
        except Exception:
            items = []
        for item in items:
            try:
                finishings = item.finishings.select_related("finishing_rate").all()
            except Exception:
                finishings = []
            for finishing in finishings:
                rate = getattr(finishing, "finishing_rate", None)
                _add_label(values, seen, getattr(rate, "name", "") or "")
    return values
