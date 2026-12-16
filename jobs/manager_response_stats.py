"""Response-time recording and internal manager stats (law 55-58).

Every JobManagerAssignment response is timestamped from day one. Only
``no_response`` counts against a manager's on-time record; a client moving on
(``switched_by_client``) or a manager declining in time is neutral / not a
miss. Public on-time % is hidden until MIN_JOBS_FOR_PUBLIC_ONTIME jobs.
"""
from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

from django.conf import settings
from django.utils import timezone

from jobs.models import JobManagerAssignment


def response_window_minutes() -> int:
    return int(getattr(settings, "MANAGER_RESPONSE_WINDOW_MINUTES", 30))


def max_switches_per_job() -> int:
    return int(getattr(settings, "MAX_MANAGER_SWITCHES_PER_JOB", 2))


def min_jobs_for_public_ontime() -> int:
    return int(getattr(settings, "MIN_JOBS_FOR_PUBLIC_ONTIME", 10))


def refresh_overdue_assignments(*, job=None, manager=None, now: datetime | None = None) -> int:
    """Lazily mark every pending assignment whose deadline has passed."""
    now = now or timezone.now()
    qs = JobManagerAssignment.objects.filter(
        status=JobManagerAssignment.Status.PENDING,
        deadline_at__lte=now,
    )
    if job is not None:
        qs = qs.filter(job=job)
    if manager is not None:
        qs = qs.filter(manager=manager)
    return qs.update(status=JobManagerAssignment.Status.NO_RESPONSE, updated_at=now)


def record_manager_response(
    assignment: JobManagerAssignment,
    *,
    status: str,
    now: datetime | None = None,
) -> JobManagerAssignment:
    """Record the first manager response (accept / decline / quote).

    ``responded_at`` and ``response_seconds`` are written once, on the first
    response. Later transitions never overwrite the original timestamp.
    """
    now = now or timezone.now()
    assignment = JobManagerAssignment.objects.select_for_update().get(pk=assignment.pk)
    if assignment.status in {
        JobManagerAssignment.Status.VOIDED,
        JobManagerAssignment.Status.NO_RESPONSE,
        JobManagerAssignment.Status.SWITCHED_BY_CLIENT,
    }:
        return assignment
    if assignment.responded_at is None:
        assignment.responded_at = now
        assigned_at = assignment.assigned_at or now
        assignment.response_seconds = max(0, int((now - assigned_at).total_seconds()))
    # accepted outranks quoted if both happen; declined is only when no quote
    # or acceptance was already recorded.
    if status == JobManagerAssignment.Status.ACCEPTED:
        assignment.status = JobManagerAssignment.Status.ACCEPTED
    elif status == JobManagerAssignment.Status.DECLINED:
        if assignment.status not in {
            JobManagerAssignment.Status.ACCEPTED,
            JobManagerAssignment.Status.QUOTED,
        }:
            assignment.status = JobManagerAssignment.Status.DECLINED
    elif status == JobManagerAssignment.Status.QUOTED:
        if assignment.status != JobManagerAssignment.Status.ACCEPTED:
            assignment.status = JobManagerAssignment.Status.QUOTED
    assignment.save(
        update_fields=[
            "status",
            "responded_at",
            "response_seconds",
            "updated_at",
        ]
    )
    return assignment


def _seconds_for_row(row: dict[str, Any]) -> int | None:
    seconds = row.get("response_seconds")
    if seconds is not None:
        return max(0, int(seconds))
    responded_at = row.get("responded_at")
    assigned_at = row.get("assigned_at")
    if responded_at is not None and assigned_at is not None:
        return max(0, int((responded_at - assigned_at).total_seconds()))
    return None


def manager_response_stats(manager, *, now: datetime | None = None) -> dict[str, Any]:
    """Internal per-manager response stats from recorded assignments."""
    now = now or timezone.now()
    refresh_overdue_assignments(manager=manager, now=now)
    rows = list(
        JobManagerAssignment.objects.filter(manager=manager).values(
            "id",
            "status",
            "assigned_at",
            "deadline_at",
            "responded_at",
            "response_seconds",
            "voided_reason",
        )
    )
    threshold = min_jobs_for_public_ontime()
    response_times: list[int] = []
    on_time_count = 0
    no_response_count = 0
    switched_by_client_count = 0
    declined_count = 0
    responded_count = 0

    for row in rows:
        status = row["status"]
        reason = str(row.get("voided_reason") or "")
        if status == JobManagerAssignment.Status.SWITCHED_BY_CLIENT:
            switched_by_client_count += 1
            continue
        if status == JobManagerAssignment.Status.PENDING:
            # Still inside the response window (overdue rows were refreshed).
            continue
        if status == JobManagerAssignment.Status.NO_RESPONSE or (
            status == JobManagerAssignment.Status.VOIDED and reason == "no_response"
        ):
            no_response_count += 1
            continue
        if status == JobManagerAssignment.Status.VOIDED and reason == "declined":
            status = JobManagerAssignment.Status.DECLINED
        if status not in {
            JobManagerAssignment.Status.ACCEPTED,
            JobManagerAssignment.Status.QUOTED,
            JobManagerAssignment.Status.DECLINED,
        }:
            continue

        responded_count += 1
        if status == JobManagerAssignment.Status.DECLINED:
            declined_count += 1
        seconds = _seconds_for_row(row)
        if seconds is not None:
            response_times.append(seconds)
        responded_at = row.get("responded_at")
        deadline_at = row.get("deadline_at")
        window_seconds = response_window_minutes() * 60
        if responded_at is not None and deadline_at is not None:
            on_time = responded_at <= deadline_at
        elif seconds is not None:
            on_time = seconds <= window_seconds
        else:
            on_time = True
        if on_time:
            on_time_count += 1

    resolved_count = on_time_count + no_response_count
    job_count = len(rows)
    is_public = job_count >= threshold
    on_time_pct = (
        round(on_time_count / resolved_count * 100, 1)
        if is_public and resolved_count > 0
        else None
    )
    median_seconds = median(response_times) if response_times else None
    if isinstance(median_seconds, float) and median_seconds.is_integer():
        median_seconds = int(median_seconds)

    return {
        "manager_id": getattr(manager, "pk", manager),
        "job_count": job_count,
        "resolved_count": resolved_count,
        "responded_count": responded_count,
        "on_time_count": on_time_count,
        "no_response_count": no_response_count,
        "switched_by_client_count": switched_by_client_count,
        "declined_count": declined_count,
        "response_count": len(response_times),
        "median_response_seconds": median_seconds,
        "median_response_time_seconds": median_seconds,
        "on_time_pct": on_time_pct,
        "min_jobs_for_public_ontime": threshold,
        "is_public": is_public,
    }


__all__ = [
    "manager_response_stats",
    "max_switches_per_job",
    "min_jobs_for_public_ontime",
    "record_manager_response",
    "refresh_overdue_assignments",
    "response_window_minutes",
]
