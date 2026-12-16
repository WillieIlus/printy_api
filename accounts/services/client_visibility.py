"""LAW 37-41: a manager sees no client phone, email or full name before escrow.

The single entitlement check every manager-facing surface shares. A manager
may see a client's contact details and full name only when the client has
paid into escrow for the job/quote being viewed, or when that manager is
the client's origin manager (the client they added directly, law 1-3/39).
Staff/ops keep full access. Everything else defaults to first name only.
"""
from __future__ import annotations

# ManagedJob.payment_status values that mean the client's money is in escrow
# (law 38). pending / confirmation_pending / refunded are not paid.
PAID_PAYMENT_STATUSES = frozenset(
    {"confirmed", "release_ready", "payout_on_hold", "released"}
)

CLIENT_NAME_FALLBACK = "Client"


def is_paid_job(job) -> bool:
    return str(getattr(job, "payment_status", "") or "").strip().lower() in PAID_PAYMENT_STATUSES


def origin_manager_id_for_client(client_user) -> int | None:
    """The client's origin manager id (law 1), or None for marketplace clients."""
    if client_user is None or not getattr(client_user, "pk", None):
        return None
    profile = getattr(client_user, "profile", None)
    # A cached related profile may be stale in tests that stamp origin via a
    # second instance; the database row is the law's source of truth.
    try:
        from accounts.models import UserProfile

        stored = (
            UserProfile.objects.filter(user_id=client_user.pk)
            .values_list("origin_manager_id", flat=True)
            .first()
        )
    except Exception:  # pragma: no cover - never fail a read on this check
        stored = getattr(profile, "origin_manager_id", None) if profile is not None else None
    return stored


def client_user_for_quote_request(quote_request):
    """The client account a quote request belongs to, if there is one.

    ``on_behalf_of`` is the client for manager-created requests; for a
    client-created request it is ``created_by`` when that is a client account.
    """
    if quote_request is None:
        return None
    client = getattr(quote_request, "on_behalf_of", None)
    if client is not None and getattr(client, "pk", None):
        return client
    created_by = getattr(quote_request, "created_by", None)
    if created_by is not None and getattr(created_by, "role", "") == "client":
        return created_by
    return None


def manager_can_see_client_identity(
    manager,
    *,
    client_user=None,
    job=None,
    quote_request=None,
) -> bool:
    """True when ``manager`` may see full name, phone and email (law 37-39)."""
    if manager is None or not getattr(manager, "pk", None):
        return False
    # Staff/ops keep full access; this law governs managers.
    if getattr(manager, "is_staff", False) or getattr(manager, "is_superuser", False):
        return True
    manager_id = manager.pk

    if job is not None:
        job_client = getattr(job, "client", None)
        if job_client is None and client_user is None and quote_request is not None:
            job_client = client_user_for_quote_request(quote_request)
        client_user = client_user or job_client
        if is_paid_job(job) and getattr(job, "broker_id", None) in (None, manager_id):
            return True

    if quote_request is not None:
        if client_user is None:
            client_user = client_user_for_quote_request(quote_request)
        # Knockout (Fix 2): entitlement for a quote request requires a paid job
        # linked to THIS request with this manager as broker. A past paid job on
        # a different request must not unlock a brand-new unpaid request.
        try:
            paid_jobs = quote_request.managed_jobs.filter(
                broker_id=manager_id,
                payment_status__in=PAID_PAYMENT_STATUSES,
            )
            if client_user is not None and getattr(client_user, "pk", None):
                paid_jobs = paid_jobs.filter(client_id=client_user.pk)
            if paid_jobs.exists():
                return True
        except Exception:  # pragma: no cover - unsaved/mock requests in unit reads
            pass
        # Manager-added offline client: no account yet, and this manager is the
        # one who captured them on this request (they become the origin on
        # claim, law 8-9). An existing account never takes this branch.
        if client_user is None and getattr(quote_request, "created_by_manager_id", None) == manager_id:
            return True

    if client_user is not None:
        # LAW 39 exception only: the manager's own originated client stays
        # visible. Generic paid-job history between the pair is NOT entitlement
        # for a new unpaid quote request or the client list (law 37-38, 41).
        if origin_manager_id_for_client(client_user) == manager_id:
            return True
    return False


def first_name_from_text(value, *, fallback: str = CLIENT_NAME_FALLBACK) -> str:
    """First name only from a stored full name; never an email address."""
    text = str(value or "").strip()
    if not text or "@" in text.split()[0]:
        return fallback
    return text.split()[0]


def client_first_name(*sources, fallback: str = CLIENT_NAME_FALLBACK) -> str:
    """First name from user objects and/or name strings, in order.

    A user's ``first_name`` field wins, then the first token of their stored
    name. Email addresses are never used as a name before escrow.
    """
    for source in sources:
        if source is None:
            continue
        if isinstance(source, str):
            name = first_name_from_text(source, fallback="")
            if name:
                return name
            continue
        first = str(getattr(source, "first_name", "") or "").strip()
        if first and "@" not in first:
            return first.split()[0]
        name = first_name_from_text(getattr(source, "name", ""), fallback="")
        if name:
            return name
    return fallback


def client_full_name(*sources, fallback: str = CLIENT_NAME_FALLBACK) -> str:
    """Stored full name from user objects and/or strings (entitled viewers)."""
    for source in sources:
        if source is None:
            continue
        if isinstance(source, str):
            if source.strip():
                return source.strip()
            continue
        full = " ".join(
            part
            for part in [
                str(getattr(source, "first_name", "") or "").strip(),
                str(getattr(source, "last_name", "") or "").strip(),
            ]
            if part
        )
        stored = str(getattr(source, "name", "") or "").strip() or full
        if stored:
            return stored
    return fallback


def projected_client_name(*sources, visible: bool, fallback: str = CLIENT_NAME_FALLBACK) -> str:
    if visible:
        return client_full_name(*sources, fallback=fallback)
    return client_first_name(*sources, fallback=fallback)


def scrub_client_pii(value, *, visible: bool):
    """Recursively blank client contact keys in a snapshot for a manager view.

    Used for JSON snapshots handed to managers (law 41). When not visible:
    customer/client email and phone keys become "", customer/client names
    become first name only, and name/email/phone inside a client-shaped
    sub-dict (pending_client, buyer, customer, client) are scrubbed alike.
    Job spec keys are untouched.
    """
    if visible or value is None:
        return value
    if isinstance(value, dict):
        scrubbed = {}
        for key, child in value.items():
            lowered = str(key).strip().lower()
            if lowered in {
                "customer_email",
                "client_email",
                "customer_phone",
                "client_phone",
                "payer_phone",
                "payer_email",
            }:
                scrubbed[key] = ""
            elif lowered in {"customer_name", "client_name"}:
                scrubbed[key] = first_name_from_text(child) if isinstance(child, str) else child
            elif lowered in {"pending_client", "buyer", "customer"} and isinstance(child, dict):
                scrubbed[key] = _scrub_client_dict(child)
            elif lowered == "client" and isinstance(child, dict):
                scrubbed[key] = _scrub_client_dict(child)
            else:
                scrubbed[key] = scrub_client_pii(child, visible=visible)
        return scrubbed
    if isinstance(value, list):
        return [scrub_client_pii(item, visible=visible) for item in value]
    return value


def _scrub_client_dict(value: dict) -> dict:
    scrubbed = {}
    for key, child in value.items():
        lowered = str(key).strip().lower()
        if lowered in {"email", "phone", "phone_number", "customer_email", "client_email", "customer_phone", "client_phone"}:
            scrubbed[key] = ""
        elif lowered in {"name", "customer_name", "client_name", "full_name"}:
            scrubbed[key] = first_name_from_text(child) if isinstance(child, str) else child
        else:
            scrubbed[key] = scrub_client_pii(child, visible=False)
    return scrubbed


__all__ = [
    "PAID_PAYMENT_STATUSES",
    "CLIENT_NAME_FALLBACK",
    "is_paid_job",
    "origin_manager_id_for_client",
    "client_user_for_quote_request",
    "manager_can_see_client_identity",
    "first_name_from_text",
    "client_first_name",
    "client_full_name",
    "projected_client_name",
    "scrub_client_pii",
]
