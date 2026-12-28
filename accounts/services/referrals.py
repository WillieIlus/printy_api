"""Referral attribution: codes, lookups and sign-up credit.

A referral code is a short, URL-safe token tied to one account. Codes are
minted lazily (first share or first profile read) so accounts created before
this feature cost nothing until they refer someone. Codes are unique per
profile; collisions retry with a fresh roll.

Attribution is recorded once, at sign-up, and is never rewritten. It is
deliberately reward-free for now: we count referrals honestly before we
promise anyone money, so any future referral credit % must be calibrated
against real numbers first.
"""

from __future__ import annotations

import secrets
import string

from django.db import transaction

_ALPHABET = string.ascii_uppercase + string.digits
_CODE_LENGTH = 6


def generate_referral_code() -> str:
    """One random code (6 chars, no look-alike-prone lowercase)."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))


def ensure_referral_code(user) -> str:
    """Return the user's referral code, minting one on first use."""
    if user is None or getattr(user, "pk", None) is None:
        return ""
    profile = getattr(user, "profile", None)
    if profile is None:
        from accounts.models import UserProfile

        profile, _ = UserProfile.objects.get_or_create(user=user)
    if profile.referral_code:
        return profile.referral_code
    from accounts.models import UserProfile

    with transaction.atomic():
        # Re-read under the row lock so two concurrent first-reads mint once.
        locked = UserProfile.objects.select_for_update().get(pk=profile.pk)
        if locked.referral_code:
            profile.referral_code = locked.referral_code
            return locked.referral_code
        for _ in range(10):
            code = generate_referral_code()
            if not UserProfile.objects.filter(referral_code=code).exists():
                locked.referral_code = code
                locked.save(update_fields=["referral_code", "updated_at"])
                profile.referral_code = code
                return code
    return ""


def user_for_referral_code(code):
    """Resolve a code to its owner, or None. Case/whitespace-insensitive."""
    normalized = (code or "").strip().upper()
    if not normalized:
        return None
    from accounts.models import UserProfile

    profile = (
        UserProfile.objects.select_related("user")
        .filter(referral_code__iexact=normalized)
        .first()
    )
    return profile.user if profile is not None else None


@transaction.atomic
def attribute_referral(user, code) -> bool:
    """Credit ``code``'s owner as ``user``'s referrer. First write wins.

    Returns True when attribution actually landed. Self-referrals and
    unknown codes are quietly refused — a bad code must never break sign-up.
    """
    if user is None or getattr(user, "pk", None) is None:
        return False
    referrer = user_for_referral_code(code)
    if referrer is None or referrer.pk == user.pk:
        return False
    from accounts.models import UserProfile

    profile, _ = UserProfile.objects.select_for_update().get_or_create(user=user)
    if profile.referred_by_id:
        return False
    profile.referred_by = referrer
    profile.save(update_fields=["referred_by", "updated_at"])
    return True


def requests_sent_via_code(code: str) -> int:
    """Calculator drafts that became quote requests from a guest who came in through ``code``.

    Guests have no account, so guest-by-phone keeps the code on the draft
    snapshot; this counts those drafts that produced a request.
    """
    if not code:
        return 0
    from quotes.models import CalculatorDraft

    return (
        CalculatorDraft.objects.filter(
            request_details_snapshot__referral_code=code,
            generated_requests__isnull=False,
        )
        .distinct()
        .count()
    )


def referral_stats(user) -> dict:
    """Counts for the owner's share panel: signed up via my code, how many of
    those have placed at least one order (a real quote request), and quote
    requests that guests sent through my link without an account."""
    if user is None or getattr(user, "pk", None) is None:
        return {"code": "", "signups": 0, "active": 0, "requests": 0}
    code = ensure_referral_code(user)
    from accounts.models import UserProfile

    invited = UserProfile.objects.filter(referred_by_id=user.pk).values_list("user_id", flat=True)
    signups = invited.count()
    active = 0
    if signups:
        from quotes.models import QuoteRequest

        active = (
            QuoteRequest.objects.filter(created_by_id__in=list(invited))
            .values("created_by_id")
            .distinct()
            .count()
        )
    return {"code": code, "signups": signups, "active": active, "requests": requests_sent_via_code(code)}
