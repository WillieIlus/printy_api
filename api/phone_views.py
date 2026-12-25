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
from rest_framework.permissions import IsAuthenticated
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


class PhoneSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)

    def validate_phone(self, value):
        return normalize_phone(value)


class PhoneCodeSerializer(PhoneSerializer):
    code = serializers.CharField(max_length=12)


class ProfilePhoneView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PhoneCodeRequestThrottle]

    def post(self, request):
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


class ProfilePhoneVerifyView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PhoneCodeVerifyThrottle]

    def post(self, request):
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
