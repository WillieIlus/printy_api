"""Public manager recommendation service.

The homepage asks one question: "who can handle this job, at this speed?" This
module answers it from real manager profiles and managed jobs. It never stores
active load or on-time percentage as columns - both are derived on every call
so they cannot drift - and it never prices a manager. The three tier prices are
read from the existing public calculator calculation; every manager therefore
sees exactly the same price for the same job.

Nothing in this module may import or expose shop identity, production cost,
margin or an internal primary key. The only manager identifier that crosses the
public boundary is ``UserProfile.public_id``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.conf import settings
from django.db.models import Max, Q
from django.utils import timezone

from accounts.models import ManagerLock, User, UserProfile
from accounts.services.capabilities import has_capability
from accounts.services.system_accounts import is_system_account
from jobs.choices import ManagedJobStatus
from jobs.models import ManagedJob
from jobs.timing import (
    STAGES,
    STAGES_BY_KEY,
    add_working_hours,
    on_time_rate,
    stage_for_status,
    total_stage_sla_working_hours,
)
from quotes.models import QuoteRequest
from services.pricing.calculator_preview import build_public_calculator_preview
from services.pricing.speed_config import (
    DESIGN_SPEED_TIER_KEYS,
    DESIGN_SPEED_TIER_LABELS,
    derived_turnaround_hours,
)

MONEY_QUANTIZER = Decimal("0.01")
STATUS_AVAILABLE_NOW = "available_now"
STATUS_FREE_THIS_WEEK = "free_this_week"
STATUS_IN_QUEUE = "in_queue"
STATUS_AT_CAPACITY = "at_capacity"
AVAILABILITY_RANK = {
    STATUS_AVAILABLE_NOW: 0,
    STATUS_FREE_THIS_WEEK: 1,
    STATUS_IN_QUEUE: 2,
    STATUS_AT_CAPACITY: 3,
}

TERMINAL_JOB_STATUSES = {
    ManagedJobStatus.COMPLETED,
    ManagedJobStatus.CANCELLED,
    ManagedJobStatus.DISPUTED,
}

_NUMBER_WORDS = {
    1: "One",
    2: "Two",
    3: "Three",
    4: "Four",
    5: "Five",
    6: "Six",
    7: "Seven",
    8: "Eight",
    9: "Nine",
    10: "Ten",
}


def _money(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(MONEY_QUANTIZER, rounding=ROUND_HALF_UP)
    except (TypeError, ValueError, ArithmeticError):
        return None


def _display_name(profile: UserProfile) -> str:
    return (
        str(profile.public_display_name or "").strip()
        or str(getattr(profile.user, "name", "") or "").strip()
    )


def _product_type_from_snapshot(snapshot: dict | None) -> str:
    data = snapshot if isinstance(snapshot, dict) else {}
    nested = data.get("request_snapshot") if isinstance(data.get("request_snapshot"), dict) else {}
    calculator = data.get("calculator_inputs") if isinstance(data.get("calculator_inputs"), dict) else {}
    return str(
        nested.get("product_type")
        or data.get("product_type")
        or calculator.get("product_type")
        or ""
    ).strip().lower()


def _product_types_for_manager(*, quoted_requests=None, managed_jobs=None) -> set[str]:
    product_types: set[str] = set()
    for request in quoted_requests or []:
        product_type = _product_type_from_snapshot(getattr(request, "request_snapshot", None))
        if product_type:
            product_types.add(product_type)
    for job in managed_jobs or []:
        quote_request = getattr(job, "source_quote_request", None)
        product_type = _product_type_from_snapshot(getattr(quote_request, "request_snapshot", None))
        if product_type:
            product_types.add(product_type)
    return product_types


def _can_handle_product(*, profile: UserProfile, product_type: str, product_types: set[str]) -> bool:
    """Mirror the existing manager-capability rule.

    There is no dedicated manager capability table today: the platform derives
    product history from quote requests and managed jobs. A partner-profile
    manager is allowed to review any supported product (the same rule the
    existing intake recommendation uses), while other verified managers must
    have handled the product before.
    """
    if not product_type:
        return True
    if getattr(profile.user, "partner_profile_enabled", False):
        return True
    return product_type in product_types


def _remaining_working_hours(job: ManagedJob) -> Decimal:
    stage_key = stage_for_status(getattr(job, "status", None))
    keys = [stage.key for stage in STAGES]
    try:
        start_index = keys.index(stage_key)
    except ValueError:
        start_index = 0
    return sum((stage.sla_working_hours for stage in STAGES[start_index:]), Decimal("0"))


def _earliest_start(*, active_jobs: list[ManagedJob], now: datetime) -> datetime:
    if not active_jobs:
        return now
    ordered = sorted(
        active_jobs,
        key=lambda job: (
            getattr(job, "due_date", None) or now + timedelta(days=3650),
            getattr(job, "created_at", None) or now,
            job.pk or 0,
        ),
    )
    cursor = now
    for job in ordered:
        hours = _remaining_working_hours(job)
        if hours > 0:
            cursor = add_working_hours(cursor, hours)
    return cursor


def _active_jobs_label(count: int) -> str:
    word = _NUMBER_WORDS.get(count, str(count))
    return f"{word} active job{'s' if count != 1 else ''}"


def _availability(*, active_count: int, at_capacity: bool) -> dict[str, Any]:
    if at_capacity:
        return {
            "status": STATUS_AT_CAPACITY,
            "label": "At capacity",
            "active_jobs": active_count,
        }
    if active_count == 0:
        return {
            "status": STATUS_AVAILABLE_NOW,
            "label": "Available now",
            "active_jobs": active_count,
        }
    # Spare capacity means a free slot now, even when the manager already holds
    # jobs. The active-job count is context, not an availability blocker.
    return {
        "status": STATUS_AVAILABLE_NOW,
        "label": f"Available now · {_active_jobs_label(active_count)}",
        "active_jobs": active_count,
    }


def _ready_label(moment: datetime) -> str:
    local = timezone.localtime(moment)
    return local.strftime("%a %d %b, %H:%M")


def _photo_url(profile: UserProfile, *, request=None) -> str | None:
    """Return an absolute photo URL only when the stored file actually exists."""
    photo = getattr(profile, "manager_photo", None)
    if not photo or not getattr(photo, "name", ""):
        return None
    storage = photo.storage
    try:
        if not storage.exists(photo.name):
            return None
    except (OSError, ValueError, NotImplementedError):
        return None
    from common.media import absolute_media_url

    return absolute_media_url(request, photo)


def manager_photo_url(profile: UserProfile, *, request=None) -> str | None:
    """Public helper used by the lock listing as well as recommendations."""
    return _photo_url(profile, request=request)


def locked_manager_payloads(*, buyer, request=None, now: datetime | None = None) -> list[dict[str, Any]]:
    """Return the buyer's locked managers as the same public card shape."""
    now = now or timezone.now()
    rows: list[dict[str, Any]] = []
    locks = (
        ManagerLock.objects.filter(buyer=buyer)
        .select_related("manager", "manager__profile")
        .order_by("created_at", "id")
    )
    for lock in locks:
        manager = lock.manager
        try:
            profile = manager.profile
        except UserProfile.DoesNotExist:
            continue
        snapshot = _manager_snapshot(profile=profile, now=now, enforce_capacity=False)
        if snapshot is None:
            continue
        from accounts.services.manager_trust import manager_trust_fields

        trust = manager_trust_fields(
            profile,
            completed_jobs=snapshot["completed_jobs"],
            on_time_pct=snapshot["on_time_pct"],
        )
        rows.append(
            {
                "public_id": str(profile.public_id),
                "display_name": snapshot["display_name"],
                "photo_url": manager_photo_url(profile, request=request),
                "verified": bool(profile.manager_verified),
                "availability": snapshot["availability"],
                "at_capacity": snapshot["at_capacity"],
                "on_time_pct": snapshot["on_time_pct"],
                "completed_jobs": snapshot["completed_jobs"],
                "locked_at": lock.created_at.isoformat(),
                **trust,
            }
        )
    return rows


def _tier_prices(*, preview: dict[str, Any], payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    try:
        quantity = int(payload.get("quantity") or 1)
    except (TypeError, ValueError):
        quantity = 1
    quantity = max(quantity, 1)
    by_key: dict[str, dict[str, Any]] = {}
    for option in preview.get("speed_options") or []:
        if not isinstance(option, dict):
            continue
        key = option.get("key")
        if key not in DESIGN_SPEED_TIER_KEYS:
            continue
        total = _money(option.get("total"))
        if total is None:
            continue
        by_key[key] = {
            "key": key,
            "label": option.get("label") or DESIGN_SPEED_TIER_LABELS[key],
            "total": total,
            "per_piece": (total / Decimal(quantity)).quantize(
                MONEY_QUANTIZER, rounding=ROUND_HALF_UP
            ),
            "turnaround_hours": option.get("turnaround_hours"),
        }

    # A marketing preview carries no turnaround target, so the calculator
    # correctly returns ``turnaround_hours: null``. The recommendation section
    # still needs a real ready-by claim: derive the standard tier from the
    # platform's stage SLAs and the rush tiers from the configured factors.
    # This fallback lives here only; the public calculator payload is untouched.
    fallback_standard_hours = int(total_stage_sla_working_hours())
    for tier_key, price in by_key.items():
        if not price.get("turnaround_hours"):
            price["turnaround_hours"] = derived_turnaround_hours(
                tier_key, fallback_standard_hours
            )
    return by_key


def _manager_snapshot(
    *, profile: UserProfile, now: datetime, enforce_capacity: bool = True
) -> dict[str, Any] | None:
    user = profile.user
    display_name = _display_name(profile)
    if not display_name:
        return None

    active_jobs = list(
        ManagedJob.objects.filter(broker_id=user.id)
        .exclude(status__in=TERMINAL_JOB_STATUSES)
        .only("id", "status", "due_date", "created_at", "assigned_at")
    )
    active_count = len(active_jobs)
    capacity = int(profile.max_concurrent_jobs or 0)
    at_capacity = capacity <= 0 or active_count >= capacity
    if enforce_capacity and at_capacity:
        return None

    completed_jobs = list(
        ManagedJob.objects.filter(broker_id=user.id, status=ManagedJobStatus.COMPLETED)
        .only("id", "due_date", "is_late", "assigned_at", "completed_at")
    )
    threshold = int(getattr(settings, "PRINTY_MANAGER_ON_TIME_MIN_JOBS", 10))
    earliest_start = _earliest_start(active_jobs=active_jobs, now=now)
    # ``max_concurrent_jobs`` is parallel capacity, not a serial queue. A
    # manager with fewer active jobs than slots can start a new job now; the
    # remaining stage hours of the jobs they already hold are a workload
    # backlog, not a block on the free slot. Using the serial estimate here made
    # one active job hide a manager from every speed tier, including Standard.
    next_free_start = earliest_start if at_capacity else now

    latest_assigned = profile.last_assigned_at
    for job in [*active_jobs, *completed_jobs]:
        candidate = getattr(job, "assigned_at", None) or getattr(job, "completed_at", None)
        if candidate is not None and (latest_assigned is None or candidate > latest_assigned):
            latest_assigned = candidate

    quoted_requests = list(
        QuoteRequest.objects.filter(Q(assigned_manager_id=user.id) | Q(created_by_manager_id=user.id))
        .only("id", "request_snapshot")
    )
    managed_jobs_for_history = list(
        ManagedJob.objects.filter(broker_id=user.id)
        .select_related("source_quote_request")
        .only("id", "source_quote_request__request_snapshot")
    )
    product_types = _product_types_for_manager(
        quoted_requests=quoted_requests, managed_jobs=managed_jobs_for_history
    )

    from jobs.manager_response_stats import manager_response_stats

    response_stats = manager_response_stats(user, now=now)

    return {
        "profile": profile,
        "display_name": display_name,
        "active_jobs": active_count,
        "at_capacity": at_capacity,
        "earliest_start": earliest_start,
        "next_free_start": next_free_start,
        "availability": _availability(
            active_count=active_count, at_capacity=at_capacity
        ),
        "on_time_pct": on_time_rate(completed_jobs=completed_jobs, minimum=threshold),
        "completed_jobs": len(completed_jobs),
        "last_assigned_at": latest_assigned,
        "product_types": product_types,
        "recent_response_seconds": response_stats["median_response_seconds"],
    }


def _candidate_profiles() -> list[UserProfile]:
    return list(
        UserProfile.objects.select_related("user")
        .filter(
            # Only real manager accounts: a broker/partner, or an explicit
            # hybrid partner profile. A verified client profile must never be
            # recommended just because someone ticked verification.
            Q(user__role__in=[User.Role.BROKER, User.Role.PARTNER])
            | Q(user__partner_profile_enabled=True),
            # LAW 14: verification alone is not consent. A manager who has not
            # agreed to be shown publicly must never reach this endpoint.
            manager_public_opt_in=True,
            manager_verified=True,
            broker_profile_active=True,
            accepts_new_jobs=True,
            user__is_active=True,
            is_system_account=False,
        )
        .exclude(max_concurrent_jobs=0)
        .order_by("id")
    )


def auto_assign_manager(*, product_type: str = "", now: datetime | None = None) -> User | None:
    """Pick one real manager for a "let Printy assign" request.

    The public copy promises "we pick an available verified manager", so this
    must never silently pick the Printy house account while a real manager is
    available. Printy remains the fallback only when no verified manager can
    take the work.

    Eligibility mirrors the recommendation service's working rules: verified,
    not suspended, accepting jobs, below capacity, and able to handle the
    product. Public opt-in is not required here - it controls the public
    listing, not whether a manager accepts routed work.
    """
    now = now or timezone.now()
    profiles = list(
        UserProfile.objects.select_related("user")
        .filter(
            Q(user__role__in=[User.Role.BROKER, User.Role.PARTNER])
            | Q(user__partner_profile_enabled=True),
            manager_verified=True,
            broker_profile_active=True,
            accepts_new_jobs=True,
            user__is_active=True,
            is_system_account=False,
        )
        .exclude(max_concurrent_jobs=0)
        .order_by("id")
    )
    if not profiles:
        return None

    manager_ids = [profile.user_id for profile in profiles]
    last_request_at = {
        row["assigned_manager_id"]: row["last"]
        for row in QuoteRequest.objects.filter(assigned_manager_id__in=manager_ids)
        .values("assigned_manager_id")
        .annotate(last=Max("created_at"))
    }

    # Presence first: a manager who is online right now answers the buyer's
    # request minutes sooner than one who must be emailed and wait. Offline
    # managers stay in the pool — presence only breaks the tie towards live.
    from accounts.presence import is_online as _presence_is_online
    from accounts.presence import last_seen as _presence_last_seen

    _seen_at = _presence_last_seen(manager_ids)

    candidates: list[tuple[int, datetime, int, int, User]] = []
    for profile in profiles:
        user = profile.user
        if is_system_account(user):
            continue
        if not (
            has_capability(user, "can_manage_clients")
            or has_capability(user, "can_source_jobs")
            or getattr(user, "partner_profile_enabled", False)
        ):
            continue
        snapshot = _manager_snapshot(profile=profile, now=now)
        if snapshot is None:
            continue
        if not _can_handle_product(
            profile=profile,
            product_type=product_type,
            product_types=snapshot["product_types"],
        ):
            continue
        last_assigned = max(
            (
                value
                for value in (
                    profile.last_assigned_at,
                    last_request_at.get(user.id),
                )
                if value is not None
            ),
            default=datetime.min.replace(tzinfo=dt_timezone.utc),
        )
        online_rank = 0 if _presence_is_online(_seen_at.get(user.id)) else 1
        candidates.append(
            (online_rank, last_assigned, snapshot["active_jobs"], user.id, user)
        )

    if not candidates:
        return None
    # Online now first; then the least recently used manager gets the next
    # request; ties go to the manager with fewer active jobs, then the
    # older account.
    candidates.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    return candidates[0][4]


def _ranked_tier_entries(
    *,
    payload: dict[str, Any],
    buyer=None,
    request=None,
    now: datetime | None = None,
    exclude_manager_ids=None,
    tier_limit: int | None = 3,
    include_unpriced: bool = False,
) -> dict[str, Any]:
    """The single ranking implementation shared by the homepage and jobs.

    Order: no current job / availability, active load, ready-by (per-tier
    qualification), on-time, fastest recent response time, least recently
    assigned. Job-fit filters candidates through _can_handle_product and
    verifies only verified, active, accepting managers.
    """
    now = now or timezone.now()
    preview = build_public_calculator_preview(payload)
    prices_by_tier = _tier_prices(preview=preview, payload=payload)
    currency = str(preview.get("currency") or "KES")
    product_type = str(payload.get("product_type") or "").strip().lower()
    excluded = {int(value) for value in (exclude_manager_ids or []) if value is not None}

    buyer_is_authenticated = bool(
        buyer is not None and getattr(buyer, "is_authenticated", False)
    )
    locked_ids: set[int] = set()
    if buyer_is_authenticated:
        locked_ids = set(
            ManagerLock.objects.filter(buyer=buyer).values_list("manager_id", flat=True)
        )

    snapshots: list[dict[str, Any]] = []
    for profile in _candidate_profiles():
        if profile.user_id in excluded:
            continue
        snapshot = _manager_snapshot(profile=profile, now=now)
        if snapshot is None:
            continue
        if not _can_handle_product(
            profile=profile,
            product_type=product_type,
            product_types=snapshot["product_types"],
        ):
            continue
        snapshots.append(snapshot)

    # Presence (accounts.presence): managers with an open tab right now rank
    # ahead of equally available managers — the first reply lands minutes
    # sooner, which is what buyers actually feel. One cache read for all.
    from accounts.presence import is_online as _presence_is_online
    from accounts.presence import last_seen as _presence_last_seen

    _online_user_ids = {
        user_id
        for user_id, seen_at in _presence_last_seen(
            snapshot["profile"].user_id for snapshot in snapshots
        ).items()
        if _presence_is_online(seen_at)
    }

    tiers: dict[str, dict[str, Any]] = {}
    internal_tiers: dict[str, list[dict[str, Any]]] = {}
    for tier_key in DESIGN_SPEED_TIER_KEYS:
        label = DESIGN_SPEED_TIER_LABELS[tier_key]
        price = prices_by_tier.get(tier_key)
        if price is None and not include_unpriced:
            tiers[tier_key] = {
                "key": tier_key,
                "label": label,
                "not_offered": True,
                "managers": [],
            }
            internal_tiers[tier_key] = []
            continue

        tier_hours = price.get("turnaround_hours") if price else None
        tier_ready_by = (
            add_working_hours(now, Decimal(str(tier_hours))) if tier_hours else None
        )
        # The production-stage SLA is the existing job production time. Cap it
        # at the tier's own turnaround: a rush tier may compress production, but
        # a manager who is free now is never excluded by rush compression.
        production_hours = STAGES_BY_KEY["production"].sla_working_hours
        if tier_hours:
            production_hours = min(production_hours, Decimal(str(tier_hours)))

        ranked: list[dict[str, Any]] = []
        for snapshot in snapshots:
            profile = snapshot["profile"]
            manager_ready_by = None
            qualifies_time = True
            if tier_hours:
                manager_ready_by = add_working_hours(
                    snapshot["next_free_start"], production_hours
                )
                qualifies_time = bool(
                    tier_ready_by is not None and manager_ready_by <= tier_ready_by
                )
            if not qualifies_time:
                continue

            ready_by = tier_ready_by or manager_ready_by
            if tier_ready_by and manager_ready_by:
                ready_by = max(tier_ready_by, manager_ready_by)
            if ready_by is None and price is None:
                # No priced shop yet: still derive a working-hours estimate so
                # the job-scoped options endpoint can rank eligible managers.
                ready_by = add_working_hours(
                    snapshot["next_free_start"], production_hours
                )

            from accounts.services.manager_trust import manager_trust_fields

            trust = manager_trust_fields(
                profile,
                completed_jobs=snapshot["completed_jobs"],
                on_time_pct=snapshot["on_time_pct"],
            )
            manager_payload = {
                "public_id": str(profile.public_id),
                "display_name": snapshot["display_name"],
                "photo_url": manager_photo_url(profile, request=request),
                "verified": True,
                "online": profile.user_id in _online_user_ids,
                "availability": snapshot["availability"],
                "ready_by": ready_by.isoformat() if ready_by else None,
                "ready_label": _ready_label(ready_by) if ready_by else "",
                "price": (
                    {
                        "total": f"{price['total']:.2f}",
                        "per_piece": f"{price['per_piece']:.2f}",
                        "currency": currency,
                    }
                    if price is not None
                    else None
                ),
                "on_time_pct": snapshot["on_time_pct"],
                "completed_jobs": snapshot["completed_jobs"],
                "recommended": False,
                **trust,
            }
            if buyer_is_authenticated:
                manager_payload["is_locked"] = profile.user_id in locked_ids

            product_fit_rank = (
                0
                if (product_type and product_type in snapshot["product_types"])
                else 1
            )
            ranked.append(
                {
                    "payload": manager_payload,
                    "profile": profile,
                    "manager": profile.user,
                    "snapshot": snapshot,
                    "availability_rank": AVAILABILITY_RANK.get(
                        snapshot["availability"]["status"], 3
                    ),
                    "online_rank": 0 if profile.user_id in _online_user_ids else 1,
                    "active_jobs": snapshot["active_jobs"],
                    "product_fit_rank": product_fit_rank,
                    "ready_by": ready_by,
                    "on_time_pct": snapshot["on_time_pct"],
                    "recent_response_seconds": snapshot.get("recent_response_seconds"),
                    "last_assigned_at": snapshot["last_assigned_at"],
                }
            )

        def sort_key(entry: dict[str, Any]) -> tuple:
            ready = entry["ready_by"] or datetime.max.replace(tzinfo=dt_timezone.utc)
            on_time = entry["on_time_pct"]
            on_time_key = (0, -on_time) if on_time is not None else (1, 0.0)
            recent = entry.get("recent_response_seconds")
            recent_key = (0, recent) if recent is not None else (1, 0)
            last_assigned = entry["last_assigned_at"] or datetime.min.replace(
                tzinfo=dt_timezone.utc
            )
            return (
                entry["availability_rank"],
                # Online now beats offline at the same availability: a
                # manager staring at the app answers first.
                entry.get("online_rank", 1),
                entry["active_jobs"],
                entry.get("product_fit_rank", 1),
                ready,
                recent_key,
                on_time_key,
                last_assigned,
            )

        ranked.sort(key=sort_key)
        if tier_limit is None:
            selected = ranked
        else:
            selected = ranked[:tier_limit]
        managers = [entry["payload"] for entry in selected]
        if managers and tier_limit is not None:
            managers[0]["recommended"] = True
        tiers[tier_key] = {
            "key": tier_key,
            "label": label,
            "not_offered": False,
            "turnaround_hours": tier_hours,
            "managers": managers,
        }
        internal_tiers[tier_key] = selected

    return {
        "tiers": tiers,
        "internal_tiers": internal_tiers,
        "currency": currency,
        "product_type": product_type,
        "preview": preview,
    }


def recommend_managers(
    *,
    payload: dict[str, Any],
    buyer=None,
    request=None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return all three speed tiers with their real qualifying managers."""
    now = now or timezone.now()
    context = _ranked_tier_entries(
        payload=payload,
        buyer=buyer,
        request=request,
        now=now,
        tier_limit=3,
    )
    online_manager_ids = {
        manager.get("public_id")
        for tier in context["tiers"].values()
        for manager in (tier.get("managers") or [])
        if manager.get("online")
    }
    return {
        "tiers": context["tiers"],
        "meta": {
            "product_type": context["product_type"],
            "quantity": payload.get("quantity"),
            "currency": context["currency"],
            "online_managers": len(online_manager_ids),
            "generated_at": now.isoformat(),
        },
    }


def _job_calculator_payload(job) -> dict[str, Any]:
    """Build the public calculator payload for a ManagedJob's source request."""
    quote_request = getattr(job, "source_quote_request", None)
    if quote_request is None:
        source_quote = getattr(job, "source_quote", None)
        quote_request = getattr(source_quote, "quote_request", None)
    snapshot = getattr(quote_request, "request_snapshot", None) if quote_request else None
    data = snapshot if isinstance(snapshot, dict) else {}
    nested = data.get("request_snapshot") if isinstance(data.get("request_snapshot"), dict) else {}
    calculator = data.get("calculator_inputs") if isinstance(data.get("calculator_inputs"), dict) else {}
    operational = getattr(job, "operational_snapshot", None)
    operational = operational if isinstance(operational, dict) else {}
    op_calc = operational.get("calculator_inputs") if isinstance(operational.get("calculator_inputs"), dict) else {}

    merged: dict[str, Any] = {}
    for container in (data, op_calc, operational, calculator, nested):
        if not isinstance(container, dict):
            continue
        for key, value in container.items():
            if value is None or value == "" or value == [] or value == {}:
                continue
            merged[key] = value
    if not merged.get("product_type"):
        product_type = (
            data.get("product_type")
            or calculator.get("product_type")
            or nested.get("product_type")
        )
        if product_type:
            merged["product_type"] = product_type
    job_speed = str(getattr(job, "speed_tier", "") or "").strip()
    if job_speed and not merged.get("speed_tier"):
        merged["speed_tier"] = job_speed
    return merged


def _job_tier_key(job, payload: dict[str, Any]) -> str:
    quote_request = getattr(job, "source_quote_request", None)
    candidates = (
        getattr(job, "speed_tier", ""),
        getattr(quote_request, "speed_tier", "") if quote_request else "",
        payload.get("speed_tier"),
    )
    for value in candidates:
        key = str(value or "").strip().lower()
        if key in DESIGN_SPEED_TIER_KEYS:
            return key
    return DESIGN_SPEED_TIER_KEYS[0]


def ranked_manager_entries_for_job(
    *,
    job,
    request=None,
    now: datetime | None = None,
    exclude_manager_ids=None,
) -> list[dict[str, Any]]:
    """Internal ranked entries for a job using the single recommendation rank."""
    now = now or timezone.now()
    payload = _job_calculator_payload(job)
    context = _ranked_tier_entries(
        payload=payload,
        buyer=None,
        request=request,
        now=now,
        exclude_manager_ids=exclude_manager_ids,
        tier_limit=None,
        include_unpriced=True,
    )
    tier_key = _job_tier_key(job, payload)
    entries = context["internal_tiers"].get(tier_key) or []
    if not entries:
        for key in DESIGN_SPEED_TIER_KEYS:
            entries = context["internal_tiers"].get(key) or []
            if entries:
                break
    return entries


def rank_managers_for_job(
    *,
    job,
    request=None,
    now: datetime | None = None,
    exclude_manager_ids=None,
) -> list[dict[str, Any]]:
    """Job-scoped ranked options payload (client-safe allowlist only)."""
    from jobs.manager_response_stats import (
        manager_response_stats,
        min_jobs_for_public_ontime,
    )

    now = now or timezone.now()
    entries = ranked_manager_entries_for_job(
        job=job,
        request=request,
        now=now,
        exclude_manager_ids=exclude_manager_ids,
    )
    threshold = min_jobs_for_public_ontime()
    rows: list[dict[str, Any]] = []
    for entry in entries:
        snapshot = entry["snapshot"]
        profile = snapshot["profile"]
        manager = profile.user
        payload = entry["payload"]
        price = payload.get("price")
        total = price.get("total") if isinstance(price, dict) else None
        currency = price.get("currency") if isinstance(price, dict) else "KES"
        photo = manager_photo_url(profile, request=request)
        stats = manager_response_stats(manager, now=now)
        job_count = stats["job_count"]
        on_time_pct = stats["on_time_pct"] if job_count >= threshold else None
        from accounts.services.manager_trust import manager_trust_fields

        trust = manager_trust_fields(
            profile,
            completed_jobs=snapshot["completed_jobs"],
            on_time_pct=on_time_pct,
        )
        rows.append(
            {
                "id": manager.pk,
                "public_id": str(profile.public_id),
                "display_name": snapshot["display_name"],
                "photo": photo,
                "photo_url": photo,
                "verified": True,
                "availability": snapshot["availability"],
                "ready_by": payload.get("ready_by"),
                "ready_label": payload.get("ready_label") or "",
                "estimated_buyer_price": total,
                "buyer_price": total,
                "estimated_price": (
                    {"amount": total, "currency": currency} if total is not None else None
                ),
                "price": price,
                "job_count": job_count,
                "completed_jobs": snapshot["completed_jobs"],
                "on_time_pct": on_time_pct,
                **trust,
            }
        )
    return rows


def pick_manager_for_job(
    *,
    job,
    request=None,
    now: datetime | None = None,
    exclude_manager_ids=None,
):
    """The manager at the top of the job ranking (same as homepage card)."""
    entries = ranked_manager_entries_for_job(
        job=job,
        request=request,
        now=now,
        exclude_manager_ids=exclude_manager_ids,
    )
    if not entries:
        return None
    return entries[0]["manager"]


__all__ = [
    "STATUS_AVAILABLE_NOW",
    "STATUS_AT_CAPACITY",
    "STATUS_FREE_THIS_WEEK",
    "STATUS_IN_QUEUE",
    "TERMINAL_JOB_STATUSES",
    "auto_assign_manager",
    "locked_manager_payloads",
    "manager_photo_url",
    "pick_manager_for_job",
    "rank_managers_for_job",
    "ranked_manager_entries_for_job",
    "recommend_managers",
]
