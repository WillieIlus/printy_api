"""Confirming the phone number on your own account with a code by SMS.

POST /api/profiles/me/phone/         {"phone": "0712..."}  sends a code
POST /api/profiles/me/phone/verify/  {"phone": "0712...", "code": "123456"}

The number is stored only after the code was right, so a typing mistake never
replaces a number that works. Sign-in by phone and automatic payouts use a
confirmed number only.
"""

from __future__ import annotations

from django.conf import settings
from django.db import IntegrityError, transaction
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.services.phone import normalize_phone, phone_is_linked_elsewhere, set_profile_phone
from clients.models import ClientOtp, MessageDelivery
from clients.services.messaging import send_client_message
from clients.services.otp import OtpError, OtpLocked, OtpThrottled, request_otp, verify_otp
from common.throttling import TrustedUserRateThrottle

PURPOSE = ClientOtp.Purpose.PROFILE_PHONE
IN_USE = "This number is already confirmed on another account."


class PhoneCodeRequestThrottle(TrustedUserRateThrottle):
    scope = "client_otp_request"


class PhoneCodeVerifyThrottle(TrustedUserRateThrottle):
    scope = "client_otp_verify"


class AccountPhoneRequestThrottle(TrustedUserRateThrottle):
    # auth_* scope: production cap in settings, raised in the test suite so
    # OTP-flow tests cannot throttle each other through the shared cache.
    scope = "auth_phone_otp_request"


class AccountPhoneVerifyThrottle(TrustedUserRateThrottle):
    scope = "auth_phone_otp_verify"


class PhoneSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)

    def validate_phone(self, value):
        return normalize_phone(value)


class PhoneCodeSerializer(PhoneSerializer):
    code = serializers.CharField(max_length=12)


class CodeOnlySerializer(serializers.Serializer):
    """Verify-the-saved-number payload: just the SMS code."""

    code = serializers.CharField(max_length=12)


class ProfilePhoneView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PhoneCodeRequestThrottle]

    def post(self, request):
        from accounts.services.phone_verification import PAUSED_MESSAGE, otp_enabled

        if not otp_enabled():
            return Response(
                {"code": "otp_paused", "otp_paused": True, "detail": PAUSED_MESSAGE},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        serializer = PhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data["phone"]
        try:
            _, code = request_otp(phone_normalized=phone, purpose=PURPOSE)
        except OtpThrottled as exc:
            return Response(
                {"detail": str(exc), "retry_after_seconds": exc.retry_after_seconds},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except OtpError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        delivery = send_client_message(
            recipient=phone, message=f"Your Printy verification code is {code}.", redact=(code,)
        )
        if delivery.status == MessageDelivery.Status.SKIPPED_OPT_OUT:
            return Response(
                {"detail": "This number has opted out of messages from Printy."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if delivery.status == MessageDelivery.Status.FAILED:
            return Response(
                {"detail": "We could not send a verification code right now. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        body = {"detail": f"We sent a code to {phone}."}
        # Test seam only: the plaintext code is never echoed in production.
        if getattr(settings, "CLIENT_OTP_ECHO", False):
            body["code"] = code
        return Response(body)


def _otp_error_response(exc):
    """Map an OTP/service refusal to the phone screen's stable error codes."""
    from accounts.services.phone_verification import (
        NoPhoneOnAccount,
        PhoneBelongsToAnotherAccount,
        PhoneMessageNotSent,
        PhoneVerificationPaused,
    )
    from clients.services.otp import OtpExpired, OtpLocked, OtpThrottled

    if isinstance(exc, PhoneVerificationPaused):
        return Response(
            {"code": "otp_paused", "otp_paused": True, "detail": str(exc)},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if isinstance(exc, NoPhoneOnAccount):
        return Response({"code": "no_phone", "detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    if isinstance(exc, PhoneBelongsToAnotherAccount):
        return Response({"code": "phone_in_use", "detail": str(exc)}, status=status.HTTP_409_CONFLICT)
    if isinstance(exc, PhoneMessageNotSent):
        return Response(
            {"code": "message_not_sent", "detail": str(exc)},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if isinstance(exc, OtpThrottled):
        body = {"code": "otp_throttled", "detail": str(exc)}
        if getattr(exc, "retry_after_seconds", None):
            body["retry_after_seconds"] = exc.retry_after_seconds
        return Response(body, status=status.HTTP_429_TOO_MANY_REQUESTS)
    if isinstance(exc, OtpLocked):
        return Response({"code": "otp_locked", "detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
    if isinstance(exc, OtpExpired):
        return Response({"code": "otp_expired", "detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"code": "otp_invalid", "detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class AccountPhoneCodeRequestView(APIView):
    """POST /api/auth/phone/request-code/ — code to the number on the account.

    The saved profile number is the target (no body needed); the settings
    phone-verification screen calls this, then /api/auth/phone/verify/.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [AccountPhoneRequestThrottle]

    def post(self, request):
        from accounts.services.phone_verification import (
            PhoneVerificationError,
            profile_phone_status,
            request_profile_phone_otp,
        )
        from clients.services.otp import OtpError

        phone_status = profile_phone_status(request.user)
        if not phone_status["normalized"]:
            return Response(
                {"code": "no_phone", "detail": "Add a phone number to your account before requesting a code."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if phone_status["verified"]:
            return Response(
                {
                    "already_verified": True,
                    "is_phone_verified": True,
                    "phone_masked": phone_status["masked"],
                }
            )
        try:
            outcome = request_profile_phone_otp(request.user)
        except (PhoneVerificationError, OtpError) as exc:
            return _otp_error_response(exc)
        body = {
            "detail": f"We sent a code to {phone_status['masked']}.",
            "phone_masked": phone_status["masked"],
        }
        # Test seam only: the plaintext code is never echoed in production.
        if getattr(settings, "CLIENT_OTP_ECHO", False):
            body["code_debug"] = outcome.code
        return Response(body)


class AccountPhoneVerifyView(APIView):
    """POST /api/auth/phone/verify/ — prove the number saved on the account."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [AccountPhoneVerifyThrottle]

    def post(self, request):
        from accounts.services.phone_verification import (
            PhoneVerificationError,
            confirm_profile_phone,
            profile_phone_status,
        )
        from clients.services.otp import OtpError

        serializer = CodeOnlySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone_status = profile_phone_status(request.user)
        if not phone_status["normalized"]:
            return Response(
                {"code": "no_phone", "detail": "Add a phone number to your account before verifying it."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            confirm_profile_phone(request.user, serializer.validated_data["code"])
        except (PhoneVerificationError, OtpError) as exc:
            return _otp_error_response(exc)
        return Response(
            {
                "is_phone_verified": True,
                "phone": phone_status["normalized"],
                "phone_masked": phone_status["masked"],
            }
        )


class PhoneSignupCodeView(APIView):
    """Send an SMS code to prove a phone number before phone-only sign-up.

    Phone-only registration (no email) verifies the number with the same
    PROFILE_PHONE OTP purpose: the code proves ownership of the number,
    whether it is spent creating the account or confirming it afterwards.
    Anonymous counterpart of the account-phone flow above; also paused while
    PHONE_OTP_ENABLED is off (no billable SMS is ever sent while paused).
    """

    permission_classes = [AllowAny]
    throttle_classes = [AccountPhoneRequestThrottle]

    def post(self, request):
        from accounts.services.phone_verification import PAUSED_MESSAGE, otp_enabled

        if not otp_enabled():
            return Response(
                {"code": "otp_paused", "otp_paused": True, "detail": PAUSED_MESSAGE},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        serializer = PhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data["phone"]
        try:
            _, code = request_otp(phone_normalized=phone, purpose=PURPOSE)
        except OtpThrottled as exc:
            return Response(
                {"detail": str(exc), "retry_after_seconds": exc.retry_after_seconds},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except OtpError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        delivery = send_client_message(
            recipient=phone, message=f"Your Printy verification code is {code}.", redact=(code,)
        )
        if delivery.status == MessageDelivery.Status.SKIPPED_OPT_OUT:
            return Response(
                {"detail": "This number has opted out of messages from Printy."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if delivery.status == MessageDelivery.Status.FAILED:
            return Response(
                {"detail": "We could not send a verification code right now. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        from accounts.services.phone_verification import mask_phone

        body = {"detail": f"We sent a code to {mask_phone(phone)}.", "phone_masked": mask_phone(phone)}
        # Test seam only: the plaintext code is never echoed in production.
        if getattr(settings, "CLIENT_OTP_ECHO", False):
            body["code_debug"] = code
        return Response(body)


class ProfilePhoneVerifyView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PhoneCodeVerifyThrottle]

    def post(self, request):
        from accounts.services.phone_verification import PAUSED_MESSAGE, otp_enabled

        if not otp_enabled():
            return Response(
                {"code": "otp_paused", "otp_paused": True, "detail": PAUSED_MESSAGE},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        serializer = PhoneCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data["phone"]
        try:
            verify_otp(phone_normalized=phone, code=serializer.validated_data["code"], purpose=PURPOSE)
        except OtpLocked as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except OtpError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        # Said only after the code was right: nobody can look up other people's numbers here.
        if phone_is_linked_elsewhere(phone, exclude_user=request.user):
            return Response({"detail": IN_USE}, status=status.HTTP_409_CONFLICT)
        try:
            with transaction.atomic():
                set_profile_phone(request.user, phone, verified=True)
        except IntegrityError:
            return Response({"detail": IN_USE}, status=status.HTTP_409_CONFLICT)
        return Response({"phone": phone, "is_phone_verified": True})
