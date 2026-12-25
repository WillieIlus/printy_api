"""Public manager trust signals built only from real manager data.

Every manager card carries:
  trust_signal: {type: on_time | jobs | new, text}
  verification_detail: a short verified-by-Printy line (shown only for new)
  trust_extras: real profile facts (speciality, years in print), never invented
"""
from __future__ import annotations

from typing import Any

from django.conf import settings

from jobs.choices import ManagedJobStatus
from jobs.timing import on_time_rate

_UNSET = object()


def _format_pct(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0"
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}".rstrip("0").rstrip(".")


def _profile_for(profile=None, user=None):
    if profile is not None:
        return profile
    if user is None:
        return None
    cached = getattr(user, "profile", None)
    if cached is not None:
        return cached
    try:
        from accounts.models import UserProfile

        return UserProfile.objects.filter(user_id=getattr(user, "pk", None)).first()
    except Exception:
        return None


def _completed_job_stats(user_id: int, *, minimum: int | None = None) -> tuple[int, float | None]:
    from jobs.models import ManagedJob

    completed = list(
        ManagedJob.objects.filter(
            broker_id=user_id, status=ManagedJobStatus.COMPLETED
        ).only("id", "due_date", "is_late")
    )
    threshold = int(
        getattr(settings, "PRINTY_MANAGER_ON_TIME_MIN_JOBS", 10)
        if minimum is None
        else minimum
    )
    return len(completed), on_time_rate(completed_jobs=completed, minimum=threshold)


def manager_trust_fields(
    profile=None,
    *,
    user=None,
    completed_jobs: Any = _UNSET,
    on_time_pct: Any = _UNSET,
    minimum_on_time_jobs: int | None = None,
) -> dict[str, Any]:
    """Return client-safe trust fields derived from the manager's real record."""
    profile = _profile_for(profile, user)
    if profile is None:
        return {
            "trust_signal": None,
            "verification_detail": None,
            "trust_extras": [],
        }

    resolved_user = getattr(profile, "user", None) or user
    if completed_jobs is _UNSET or on_time_pct is _UNSET:
        computed_count, computed_on_time = _completed_job_stats(
            getattr(resolved_user, "pk", None), minimum=minimum_on_time_jobs
        )
        if completed_jobs is _UNSET:
            completed_jobs = computed_count
        if on_time_pct is _UNSET:
            on_time_pct = computed_on_time

    completed = max(0, int(completed_jobs or 0))
    if on_time_pct is not None:
        signal = {
            "type": "on_time",
            "text": f"{_format_pct(on_time_pct)}% on time",
        }
    elif completed > 0:
        signal = {
            "type": "jobs",
            "text": f"{completed} job{'s' if completed != 1 else ''} completed",
        }
    else:
        signal = {"type": "new", "text": "New on Printy"}

    verification_detail = None
    if bool(getattr(profile, "manager_verified", False)):
        # manager_verified is Printy's own account verification decision.
        # It does NOT record an ID check or a shop inspection, so the copy
        # must not claim either.
        verification_detail = "Verified by Printy"

    extras: list[str] = []
    speciality = str(getattr(profile, "manager_speciality", "") or "").strip()
    if not speciality:
        specialties = getattr(profile, "manager_specialties", None)
        if isinstance(specialties, list):
            for value in specialties:
                text = str(value or "").strip()
                if text:
                    speciality = text
                    break
    if speciality:
        extras.append(speciality)
    years = getattr(profile, "manager_years_in_print", None)
    if years not in (None, ""):
        try:
            years_int = int(years)
        except (TypeError, ValueError):
            years_int = 0
        if years_int > 0:
            extras.append(f"{years_int} year{'s' if years_int != 1 else ''} in print")

    return {
        "trust_signal": signal,
        "verification_detail": verification_detail,
        "trust_extras": extras[:3],
    }


__all__ = ["manager_trust_fields"]
