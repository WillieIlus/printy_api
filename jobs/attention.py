"""Computed "does this card need ME to act" projection.

One pure, read-only function decides the card dot from the existing owner/next
action resolver plus the detail-only actions that live on the role's detail
page. Nothing is persisted: no model fields, no migrations, no new statuses
(law 29). Overdue by itself never dots (law A6). Terminal/no-owner states never
dot.

Labels are role-scoped and never include the other side's identity, money,
margin or shop identity (laws 31, 37-41). Targets are always the viewer's own
detail route.

Querysets for list endpoints prefetch the relations read below; when a caller
passes a single unprefetched object the helper falls back to the relation
manager so direct calls still work.
"""

from __future__ import annotations

from typing import Any

from jobs.choices import JobAssignmentStatus, JobFileStatus, JobFileType, ManagedJobStatus

_VIEWER_ALIASES = {
    "client": "buyer",
    "customer": "buyer",
    "partner": "manager",
    "broker": "manager",
    "production": "printer",
    "shop": "printer",
    "printshop": "printer",
}

_TERMINAL_JOB_STATUSES = {
    str(ManagedJobStatus.COMPLETED).lower(),
    str(ManagedJobStatus.CANCELLED).lower(),
    str(ManagedJobStatus.DISPUTED).lower(),
}

_TERMINAL_QUOTE_REQUEST_STATUSES = {"closed", "cancelled", "rejected", "expired"}
_TERMINAL_QUOTE_STATUSES = {"rejected", "declined", "expired"}
_TERMINAL_DRAFT_STATUSES = {"archived"}
_CALCULATOR_TERMINAL_STATUSES = {"paid", "expired", "superseded", "voided"}

_PAID_PAYMENT_STATUSES = {"confirmed", "release_ready", "payout_on_hold", "released"}
_PROOF_REJECTED_STATUSES = {
    str(JobFileStatus.MANAGER_REJECTED).lower(),
    str(JobFileStatus.PROOF_REJECTED).lower(),
    str(JobFileStatus.REJECTED).lower(),
    str(JobFileStatus.REVISION_REQUESTED).lower(),
}


def _role(value: str | None) -> str:
    role = str(value or "").strip().lower()
    return _VIEWER_ALIASES.get(role, role)


def _num(value: Any) -> str:
    return str(value or "").strip().lower()


def _related(instance, relation: str) -> list[Any]:
    """Read a prefetched relation without a new query when available."""
    cache = getattr(instance, "_prefetched_objects_cache", None)
    if isinstance(cache, dict) and relation in cache:
        return list(cache[relation])
    try:
        return list(getattr(instance, relation).all())
    except Exception:
        return []


def _sort_key(row) -> tuple[str, int]:
    return (str(getattr(row, "created_at", "") or ""), int(getattr(row, "id", 0) or 0))


def _latest(rows: list[Any], predicate) -> Any:
    matching = [row for row in rows if predicate(row)]
    if not matching:
        return None
    return max(matching, key=_sort_key)


def _is_job_subject(subject) -> bool:
    return hasattr(subject, "managed_reference") or hasattr(subject, "source_quote_request_id")


def _job_for(subject):
    if _is_job_subject(subject):
        return subject
    managed_job = getattr(subject, "managed_job", None)
    if managed_job is not None:
        return managed_job
    return None


def _is_assignment_subject(subject) -> bool:
    return hasattr(subject, "assigned_shop_id") and hasattr(subject, "managed_job") and not hasattr(subject, "managed_reference")


def _quote_request_for(subject):
    name = subject.__class__.__name__
    if name == "QuoteRequest":
        return subject
    if name == "Quote":
        return getattr(subject, "quote_request", None)
    if name == "ManagerCalculatorQuote":
        request = getattr(subject, "quote_request", None)
        if request is not None:
            return request
        try:
            return subject.quote_request if getattr(subject, "quote_request_id", None) else None
        except Exception:
            return None
    job = _job_for(subject)
    if job is not None:
        return getattr(job, "source_quote_request", None)
    return None


def _prefetched(instance, relation: str) -> list[Any] | None:
    cache = getattr(instance, "_prefetched_objects_cache", None)
    if isinstance(cache, dict) and relation in cache:
        return list(cache[relation])
    return None


def _quote_rows(quote_request) -> list[Any]:
    rows = _prefetched(quote_request, "quotes")
    if rows is not None:
        return rows
    try:
        return list(quote_request.quotes.all())
    except Exception:
        return []


def _managed_jobs(quote_request) -> list[Any]:
    rows = _prefetched(quote_request, "managed_jobs")
    if rows is not None:
        return rows
    try:
        return list(quote_request.managed_jobs.all())
    except Exception:
        return []


def _has_paid_job(quote_request) -> bool:
    if quote_request is None:
        return False
    return any(_num(getattr(job, "payment_status", "")) in _PAID_PAYMENT_STATUSES for job in _managed_jobs(quote_request))


def _quote_status(quote) -> str:
    raw = _num(getattr(quote, "status", ""))
    if _num(getattr(quote, "client_quote_status", "")) == "superseded":
        return "expired"
    if raw != "accepted" and bool(getattr(quote, "is_expired", False)):
        return "expired"
    return raw


def _latest_quote(quote_request) -> tuple[Any, str]:
    if quote_request is None:
        return None, ""
    candidates = [
        quote
        for quote in _quote_rows(quote_request)
        if _num(getattr(quote, "status", "")) != "pending"
    ]
    if not candidates:
        return None, ""
    non_superseded = [
        quote
        for quote in candidates
        if _num(getattr(quote, "client_quote_status", "")) != "superseded"
    ]
    pool = non_superseded or candidates
    accepted = [quote for quote in pool if _quote_status(quote) == "accepted"]
    latest = max(accepted or pool, key=_sort_key)
    return latest, _quote_status(latest)


def _is_terminal(subject) -> bool:
    job = _job_for(subject)
    if job is not None:
        return _num(getattr(job, "status", "")) in _TERMINAL_JOB_STATUSES
    name = subject.__class__.__name__
    if name == "QuoteRequest":
        if _has_paid_job(subject):
            return True
        request_status = _num(getattr(subject, "status", ""))
        _latest_offer, latest_status = _latest_quote(subject)
        if latest_status == "accepted":
            return request_status in {"cancelled", "rejected", "expired"}
        if request_status in _TERMINAL_QUOTE_REQUEST_STATUSES:
            return True
        return latest_status in _TERMINAL_QUOTE_STATUSES
    if name == "Quote":
        request = getattr(subject, "quote_request", None)
        if request is not None and _has_paid_job(request):
            return True
        status = _quote_status(subject)
        if status == "accepted":
            request_status = _num(getattr(request, "status", "")) if request is not None else ""
            return request_status in {"cancelled", "rejected", "expired"}
        if status in _TERMINAL_QUOTE_STATUSES:
            return True
        if status == "pending":
            return False
        request_status = _num(getattr(request, "status", "")) if request is not None else ""
        return request_status in _TERMINAL_QUOTE_REQUEST_STATUSES
    if name == "ManagerCalculatorQuote":
        status = _num(getattr(subject, "status", ""))
        if status in _CALCULATOR_TERMINAL_STATUSES:
            return True
        request = _quote_request_for(subject)
        return request is not None and _has_paid_job(request)
    if name == "CalculatorDraft":
        return _num(getattr(subject, "status", "")) in _TERMINAL_DRAFT_STATUSES
    return False


def _active_assignment(subject_or_job):
    if _is_assignment_subject(subject_or_job):
        return subject_or_job
    job = _job_for(subject_or_job)
    if job is None:
        return None
    rows = _prefetched(job, "assignments")
    if rows is not None:
        active = [
            row
            for row in rows
            if getattr(row, "reassigned_from_id", None) is None
            and _num(getattr(row, "status", ""))
            not in {
                str(JobAssignmentStatus.REJECTED).lower(),
                str(JobAssignmentStatus.CANCELLED).lower(),
            }
        ]
        return max(active, key=lambda row: int(getattr(row, "id", 0) or 0)) if active else None
    try:
        return (
            job.assignments.filter(reassigned_from__isnull=True)
            .exclude(status__in=[JobAssignmentStatus.REJECTED, JobAssignmentStatus.CANCELLED])
            .order_by("-id")
            .first()
        )
    except Exception:
        return None


def _target_for(subject, viewer_role: str) -> str | None:
    job = _job_for(subject)
    if job is not None:
        if viewer_role == "buyer":
            return f"/app/buyer/orders/{job.id}"
        if viewer_role == "manager":
            return f"/app/manager/jobs/{job.id}"
        if viewer_role == "printer":
            assignment = _active_assignment(subject)
            if assignment is not None:
                return f"/app/printer/jobs/{assignment.id}"
            return "/app/printer"
        return None
    name = subject.__class__.__name__
    if name == "QuoteRequest":
        if viewer_role == "buyer":
            return f"/app/buyer/orders/{subject.id}?type=request"
        if viewer_role == "manager":
            return f"/app/manager/quotes/{subject.id}"
        return None
    if name == "Quote":
        request_id = getattr(subject, "quote_request_id", None)
        if viewer_role == "buyer":
            return f"/app/buyer/orders/{request_id}?type=request" if request_id else "/app/buyer"
        if viewer_role == "manager":
            return f"/app/manager/quotes/{request_id}" if request_id else "/app/manager"
        return None
    if name == "ManagerCalculatorQuote":
        request_id = getattr(subject, "quote_request_id", None)
        if viewer_role == "manager":
            return f"/app/manager/quotes/{request_id}" if request_id else "/app/manager#manager-calculator"
        if viewer_role == "buyer":
            return f"/app/buyer/orders/{request_id}?type=request" if request_id else "/app/buyer"
        return None
    if name == "CalculatorDraft":
        return f"/app/buyer/orders/{subject.id}" if viewer_role == "buyer" else None
    return None


def _reason(code: str, label: str, subject, viewer_role: str) -> dict[str, Any]:
    return {
        "code": code,
        "label": label,
        "target": _target_for(subject, viewer_role),
    }


def _job_files(job) -> list[Any]:
    return _related(job, "job_files")


def _artwork_files(job) -> list[Any]:
    return [
        row
        for row in _job_files(job)
        if _num(getattr(row, "file_type", ""))
        in {str(JobFileType.ARTWORK).lower(), str(JobFileType.CUSTOMER_UPLOAD).lower()}
        and _num(getattr(row, "status", "")) != str(JobFileStatus.REPLACED).lower()
    ]


def _latest_proof(job) -> Any:
    return _latest(
        _job_files(job),
        lambda row: _num(getattr(row, "file_type", "")) == str(JobFileType.PROOF).lower(),
    )


def _job_artwork_state(job) -> dict[str, Any]:
    meta = getattr(job, "workflow_metadata", None)
    raw = meta.get("artwork_workflow") if isinstance(meta, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    files = _artwork_files(job)
    latest_file = max(files, key=_sort_key) if files else None
    file_present = latest_file is not None
    source = _num(raw.get("source"))
    if source not in {"buyer_upload", "manager_holds"}:
        source = "buyer_upload" if file_present else ""
    review_state = _num(raw.get("review_state")) or "pending"
    if review_state not in {"pending", "approved", "changes_requested"}:
        review_state = "pending"
    claim_state = _num(raw.get("claim_state")) or "none"
    if claim_state not in {"none", "claimed", "accepted", "declined"}:
        claim_state = "none"
    review_file_id = raw.get("review_file_id")
    satisfied = bool(
        source == "manager_holds" and claim_state == "accepted"
    ) or bool(
        latest_file is not None
        and review_state == "approved"
        and (review_file_id is None or int(review_file_id) == int(getattr(latest_file, "id", 0)))
    )
    return {
        "raw": raw,
        "source": source,
        "review_state": review_state,
        "claim_state": claim_state,
        "file_present": file_present,
        "satisfied": satisfied,
        "latest_file": latest_file,
    }


def _request_artwork_state(quote_request) -> str:
    """Return satisfied | manager_review | buyer_changes | buyer_upload."""
    snapshot = getattr(quote_request, "request_snapshot", None)
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    review = snapshot.get("artwork_review")
    review = review if isinstance(review, dict) else {}
    claim = snapshot.get("artwork_claim")
    claim = claim if isinstance(claim, dict) else {}
    review_state = _num(review.get("state")) or "pending"
    claim_state = _num(claim.get("state"))
    attachments = _related(quote_request, "attachments")
    latest = max(attachments, key=_sort_key) if attachments else None
    if latest is not None:
        if review_state == "changes_requested":
            return "buyer_changes"
        review_id = review.get("file_id")
        if review_state == "approved" and (
            review_id is None or int(review_id) == int(getattr(latest, "id", 0))
        ):
            return "satisfied"
        return "manager_review"
    if claim_state in {"with_manager", "accepted"}:
        if review_state == "changes_requested":
            return "buyer_changes"
        if review_state == "approved" and claim_state == "accepted":
            return "satisfied"
        if claim_state == "with_manager":
            return "manager_claim"
        return "manager_review"
    if claim_state == "declined":
        return "buyer_upload"
    return "buyer_upload"


def _buyer_details(subject, viewer_role: str, job, quote_request) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    # Price/date revisions are acknowledged by the buyer before payment.
    if quote_request is not None:
        if bool(getattr(quote_request, "price_updated", False)):
            reasons.append(_reason("confirm_price", "Confirm the new price", subject, viewer_role))
        if bool(getattr(quote_request, "date_updated", False)):
            reasons.append(_reason("confirm_date", "Confirm the new date", subject, viewer_role))
    if job is not None:
        status = _num(getattr(job, "status", ""))
        artwork = _job_artwork_state(job)
        if status in {
            str(ManagedJobStatus.PAYMENT_CONFIRMED).lower(),
            str(ManagedJobStatus.ASSIGNED).lower(),
        } and not artwork["satisfied"]:
            manager_owns = artwork["claim_state"] == "claimed" or (
                artwork["file_present"] and artwork["review_state"] != "changes_requested"
            )
            if not manager_owns:
                label = "Upload new artwork" if artwork["file_present"] else "Upload your artwork"
                reasons.append(_reason("upload_artwork", label, subject, viewer_role))
        if status == str(ManagedJobStatus.DELIVERED).lower():
            reasons.append(_reason("confirm_delivery", "I received it", subject, viewer_role))
        proof = _latest_proof(job)
        if proof is not None and _num(getattr(proof, "status", "")) == str(JobFileStatus.MANAGER_APPROVED).lower():
            reasons.append(_reason("approve_proof", "Approve or reject the proof", subject, viewer_role))
    elif quote_request is not None:
        # Pre-job quote request: buyer uploads/replaces only once accepted.
        request_status = _num(getattr(quote_request, "status", ""))
        _latest_offer, latest_status = _latest_quote(quote_request)
        accepted = request_status == "accepted" or latest_status == "accepted" or (
            request_status == "closed" and latest_status == "accepted"
        )
        if accepted and not _has_paid_job(quote_request):
            artwork_state = _request_artwork_state(quote_request)
            if artwork_state == "buyer_changes":
                reasons.append(_reason("upload_artwork", "Upload new artwork", subject, viewer_role))
            elif artwork_state == "buyer_upload":
                reasons.append(_reason("upload_artwork", "Upload your artwork", subject, viewer_role))
    return reasons


def _manager_details(subject, viewer_role: str, job, quote_request) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    if job is not None:
        artwork = _job_artwork_state(job)
        if not artwork["satisfied"]:
            if artwork["claim_state"] == "claimed":
                reasons.append(
                    _reason("review_artwork_claim", "Accept or decline the artwork claim", subject, viewer_role)
                )
            elif artwork["file_present"] and artwork["review_state"] != "changes_requested":
                reasons.append(_reason("review_artwork", "Review the artwork", subject, viewer_role))
        proof = _latest_proof(job)
        if proof is not None and _num(getattr(proof, "status", "")) in {
            str(JobFileStatus.MANAGER_REVIEW).lower(),
            str(JobFileStatus.PROOF_UPLOADED).lower(),
        }:
            reasons.append(_reason("review_proof", "Review proof", subject, viewer_role))
    elif quote_request is not None:
        if not _has_paid_job(quote_request):
            request_artwork = _request_artwork_state(quote_request)
            if request_artwork == "manager_claim":
                reasons.append(
                    _reason(
                        "review_artwork_claim",
                        "Accept or decline the artwork claim",
                        subject,
                        viewer_role,
                    )
                )
            elif request_artwork == "manager_review":
                reasons.append(
                    _reason("request_artwork_review", "Review the artwork", subject, viewer_role)
                )
    return reasons


def _printer_details(subject, viewer_role: str, job) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    if job is None:
        return reasons
    assignment = _active_assignment(subject)
    assignment_status = _num(getattr(assignment, "status", "")) if assignment is not None else ""
    job_status = _num(getattr(job, "status", ""))
    raw_artwork = _job_artwork_state(job)["raw"]
    if (
        _num(raw_artwork.get("source")) == "manager_holds"
        and _num(raw_artwork.get("claim_state")) == "accepted"
        and not raw_artwork.get("printer_acknowledged_at")
        and assignment is not None
        and job_status in {
            str(ManagedJobStatus.ASSIGNED).lower(),
            str(ManagedJobStatus.IN_PRODUCTION).lower(),
            str(ManagedJobStatus.FINISHING).lower(),
        }
        and assignment_status in {
            str(JobAssignmentStatus.PENDING).lower(),
            str(JobAssignmentStatus.ACCEPTED).lower(),
            str(JobAssignmentStatus.IN_PRODUCTION).lower(),
            str(JobAssignmentStatus.FINISHING).lower(),
        }
    ):
        reasons.append(
            _reason("acknowledge_artwork", "Confirm you have the artwork", subject, viewer_role)
        )
    if assignment is not None and assignment_status in {
        str(JobAssignmentStatus.ACCEPTED).lower(),
        str(JobAssignmentStatus.IN_PRODUCTION).lower(),
        str(JobAssignmentStatus.FINISHING).lower(),
    } and job_status in {
        str(ManagedJobStatus.ASSIGNED).lower(),
        str(ManagedJobStatus.IN_PRODUCTION).lower(),
        str(ManagedJobStatus.FINISHING).lower(),
    }:
        proof = _latest_proof(job)
        current_status = _num(getattr(proof, "status", "")) if proof is not None else ""
        if proof is None:
            reasons.append(_reason("upload_proof", "Upload a proof", subject, viewer_role))
        elif current_status in _PROOF_REJECTED_STATUSES:
            reasons.append(_reason("upload_proof", "Upload a new proof", subject, viewer_role))
    return reasons


def build_attention(subject, viewer_role: str, next_step: dict[str, Any] | None) -> dict[str, Any]:
    """Return ``{needs_you, primary_code, reasons}`` for one card and viewer."""
    role = _role(viewer_role)
    empty = {"needs_you": False, "primary_code": None, "reasons": []}
    if subject is None or role not in {"buyer", "manager", "printer"}:
        return empty
    if _is_terminal(subject):
        return empty

    step = next_step if isinstance(next_step, dict) else {}
    action = step.get("next_action") if isinstance(step.get("next_action"), dict) else {}
    action_code = str(action.get("key") or action.get("code") or "none")
    primary = None
    if bool(step.get("is_mine")) and action_code not in {"", "none"}:
        primary = {
            "code": action_code,
            "label": str(action.get("label") or "Action needed"),
            "target": _target_for(subject, role),
        }

    job = _job_for(subject)
    quote_request = _quote_request_for(subject)
    if role == "buyer":
        details = _buyer_details(subject, role, job, quote_request)
    elif role == "manager":
        details = _manager_details(subject, role, job, quote_request)
    else:
        details = _printer_details(subject, role, job)

    reasons: list[dict[str, Any]] = []
    seen: set[str] = set()
    if primary is not None:
        reasons.append(primary)
        seen.add(primary["code"])
    for reason in details:
        code = str(reason.get("code") or "")
        if not code or code in seen:
            continue
        seen.add(code)
        reasons.append(reason)

    # A reason only exists when the viewer has an action; empty is no dot.
    needs_you = bool(reasons)
    primary_code = primary["code"] if primary is not None else (reasons[0]["code"] if reasons else None)
    return {
        "needs_you": needs_you,
        "primary_code": primary_code,
        "reasons": reasons,
    }


__all__ = ["build_attention"]
