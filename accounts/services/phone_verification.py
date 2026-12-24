"""Self-service verification of the phone number saved on an account.

Why this exists
---------------
``UserProfile.phone_verified_at`` is the "this number is proven" flag. No product
path used to set it for a normal account:

* sign-up, ``PATCH /api/auth/me/``, the manager profile form and the M-Pesa
  "save this number" helper all write the number with ``verified=False``;
* a client invite claimed through ``claim_client_invite`` was stamped verified
  without the client ever proving ownership;
* Django admin shows ``phone_normalized`` / ``phone_verified_at`` read-only, so
  staff could not fix it either.

This module adds the missing proof: a one-time code sent to the number itself.
It reuses :mod:`clients.services.otp` (hashed, expiring, attempt-limited,
resend-throttled codes) under its own purpose, so a link OTP can never verify an
account phone. Staff can still override by hand — see
``accounts/management/commands/verify_profile_phone.py`` and the UserProfile
admin actions — for people who verify over a phone call.

Two independent switches decide how it is used:

* ``PHONE_OTP_ENABLED`` — OFF by default, because every code is a billable SMS.
  While off, both endpoints answer ``503 otp_paused`` and nothing is sent;
  staff verify numbers instead.
* ``PAYOUT_REQUIRE_VERIFIED_PHONE`` — OFF by default, so
  :mod:`jobs.auto_payouts` pays a manager or shop owner on any valid number
  saved on their profile and does **not** wait for this stamp. Turn it on to
  require the proof established here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError
from django.utils import timezone

from accounts.models import UserProfile
from accounts.services.phone import normalize_phone, phone_is_linked_elsewhere, set_profile_phone
from clients.models import ClientOtp, MessageDelivery
from clients.services.messaging import send_client_message
from clients.services.otp import request_otp, verify_otp

logger = logging.getLogger("api.auth")

VERIFICATION_PURPOSE = ClientOtp.Purpose.PROFILE_PHONE


class PhoneVerificationError(Exception):
    """Base class for account-phone verification refusals (message is user-safe)."""

    code = "phone_verification_error"


class NoPhoneOnAccount(PhoneVerificationError):
    code = "no_phone"


class PhoneBelongsToAnotherAccount(PhoneVerificationError):
    code = "phone_in_use"


class PhoneMessageNotSent(PhoneVerificationError):
    code = "message_not_sent"


class PhoneVerificationPaused(PhoneVerificationError):
    """Self-service SMS verification is switched off (PHONE_OTP_ENABLED).

    Every code costs a text message, so the flow ships disabled and is turned on
    only when the SMS budget is approved. Nothing is created and nothing is
    sent while it is off; staff verify numbers by hand instead.
    """

    code = "otp_paused"


@dataclass
class PhoneOtpRequest:
    challenge: ClientOtp
    code: str
    delivery_status: str


def otp_enabled() -> bool:
    """Whether the billable self-service SMS flow may run."""
    return bool(getattr(settings, "PHONE_OTP_ENABLED", False))


PAUSED_MESSAGE = (
    "Phone verification by SMS is paused. Contact Printy support and we will "
    "verify your number for you."
)


def mask_phone(value: str) -> str:
    digits = str(value or "")
    if len(digits) < 4:
        return "***"
    return f"{digits[:5]}***{digits[-2:]}"


def account_phone_normalized(user) -> str:
    """The normalised phone on this account, or "" when it has none usable."""
    profile = UserProfile.objects.filter(user=user).only("phone", "phone_normalized").first()
    if profile is None:
        return ""
    stored = str(profile.phone_normalized or "").strip()
    if stored:
        return stored
    raw = str(profile.phone or "").strip()
    if not raw:
        return ""
    try:
        return normalize_phone(raw)
    except Exception:  # an unusable legacy value is simply "no phone"
        return ""


def profile_phone_status(user) -> dict:
    """``{normalized, masked, verified}`` for the account's stored phone."""
    phone = account_phone_normalized(user)
    profile = UserProfile.objects.filter(user=user).only("phone_verified_at").first()
    verified = bool(phone and profile is not None and profile.phone_verified_at)
    return {"normalized": phone, "masked": mask_phone(phone) if phone else "", "verified": verified}


def request_profile_phone_otp(user) -> PhoneOtpRequest:
    """Send a code to the account's own number.

    Raises :class:`NoPhoneOnAccount`, :class:`PhoneBelongsToAnotherAccount`,
    :class:`PhoneMessageNotSent`, or an :mod:`clients.services.otp` error
    (``OtpThrottled`` when a code was just sent).
    """
    if not otp_enabled():
        raise PhoneVerificationPaused(PAUSED_MESSAGE)
    phone = account_phone_normalized(user)
    if not phone:
        raise NoPhoneOnAccount("Add a phone number to your account before requesting a code.")
    if phone_is_linked_elsewhere(phone, exclude_user=user):
        raise PhoneBelongsToAnotherAccount(
            "This phone number is already verified on another Printy account."
        )

    challenge, code = request_otp(phone_normalized=phone, purpose=VERIFICATION_PURPOSE)
    delivery = send_client_message(
        recipient=phone,
        message=f"Your Printy verification code is {code}.",
        client=user,
        redact=(code,),
        # The account holder asked for this themselves; a manager-message
        # opt-out must not stop someone verifying their own number.
        respect_opt_out=False,
    )
    if delivery.status == MessageDelivery.Status.FAILED:
        logger.error(
            "profile_phone_otp_delivery_failed user_id=%s phone=%s error=%s",
            user.pk,
            mask_phone(phone),
            getattr(delivery, "error", "")[:120],
        )
        raise PhoneMessageNotSent(
            "We could not send a verification code right now. Please try again later."
        )
    logger.info(
        "profile_phone_otp_requested user_id=%s phone=%s delivery=%s",
        user.pk,
        mask_phone(phone),
        delivery.status,
    )
    return PhoneOtpRequest(challenge=challenge, code=code, delivery_status=delivery.status)


def confirm_profile_phone(user, code: str) -> UserProfile:
    """Verify ``code`` and stamp the account's phone as verified.

    Raises an :mod:`clients.services.otp` error for a bad, expired or locked
    code, and :class:`PhoneBelongsToAnotherAccount` / :class:`NoPhoneOnAccount`
    for data problems. Safe to call twice: the second call fails the same way a
    wrong code does once the challenge is locked, so it is not a replay window.
    """
    if not otp_enabled():
        raise PhoneVerificationPaused(PAUSED_MESSAGE)
    phone = account_phone_normalized(user)
    if not phone:
        raise NoPhoneOnAccount("Add a phone number to your account before verifying it.")

    verify_otp(phone_normalized=phone, code=code, purpose=VERIFICATION_PURPOSE)

    if phone_is_linked_elsewhere(phone, exclude_user=user):
        raise PhoneBelongsToAnotherAccount(
            "This phone number is already verified on another Printy account."
        )

    profile = UserProfile.objects.filter(user=user).only("phone").first()
    raw_phone = str(getattr(profile, "phone", "") or "").strip() or phone
    try:
        profile = set_profile_phone(user, raw_phone, verified=True)
    except IntegrityError as exc:
        # Two accounts verified the same number at the same moment; the DB
        # constraint (accounts_profile_verified_phone_unique) picked the winner.
        logger.warning("profile_phone_verify_race user_id=%s phone=%s", user.pk, mask_phone(phone))
        raise PhoneBelongsToAnotherAccount(
            "This phone number is already verified on another Printy account."
        ) from exc
    logger.info(
        "profile_phone_verified user_id=%s phone=%s", user.pk, mask_phone(profile.phone_normalized)
    )
    return profile


def staff_mark_phone_verified(user, *, verified: bool = True) -> UserProfile:
    """Staff override: stamp (or clear) verification without an SMS round trip.

    Used by the UserProfile admin actions and ``verify_profile_phone`` for
    people who confirm their number over a call. ``verified=False`` only clears
    the timestamp; the number itself is untouched.
    """
    phone = account_phone_normalized(user)
    if not phone:
        raise NoPhoneOnAccount("This account has no phone number to verify.")
    if verified and phone_is_linked_elsewhere(phone, exclude_user=user):
        raise PhoneBelongsToAnotherAccount(
            "This phone number is already verified on another Printy account."
        )
    profile = UserProfile.objects.filter(user=user).only("phone").first()
    raw_phone = str(getattr(profile, "phone", "") or "").strip() or phone
    try:
        updated = set_profile_phone(user, raw_phone, verified=verified)
    except IntegrityError as exc:
        raise PhoneBelongsToAnotherAccount(
            "This phone number is already verified on another Printy account."
        ) from exc
    if not verified:
        # set_profile_phone keeps an existing stamp when the number is
        # unchanged, so clearing has to be explicit.
        UserProfile.objects.filter(pk=updated.pk).update(
            phone_verified_at=None, updated_at=timezone.now()
        )
        updated.refresh_from_db()
    logger.info(
        "profile_phone_staff_override user_id=%s phone=%s verified=%s",
        user.pk,
        mask_phone(phone),
        verified,
    )
    return updated


__all__ = [
    "NoPhoneOnAccount",
    "PAUSED_MESSAGE",
    "PhoneVerificationPaused",
    "PhoneBelongsToAnotherAccount",
    "PhoneMessageNotSent",
    "PhoneOtpRequest",
    "PhoneVerificationError",
    "account_phone_normalized",
    "confirm_profile_phone",
    "mask_phone",
    "otp_enabled",
    "profile_phone_status",
    "request_profile_phone_otp",
    "staff_mark_phone_verified",
]
