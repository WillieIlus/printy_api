"""Self-service account-phone verification (the gate payouts read).

Regression context: before this flow existed, no product path could set
``UserProfile.phone_verified_at`` for a manager or shop owner — every write used
``verified=False`` and Django admin showed the field read-only. Automatic
payouts require a verified number, so those payouts sat pending with
``recipient_phone_unverified`` forever.

Covers: request + verify happy path, the payout gate clearing, wrong/expired
codes, the resend cooldown, numbers already verified elsewhere, the no-phone
case, SMS delivery failure, purpose isolation from client-link OTPs, the staff
override command and the admin actions.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import CommandError, call_command
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.admin import UserProfileAdmin
from accounts.models import User, UserProfile
from accounts.services import phone_verification as service
from accounts.services.phone import set_profile_phone
from clients.models import ClientOtp, MessageDelivery
from clients.services.messaging import DeliveryResult

REQUEST_URL = "/api/auth/phone/request-code/"
VERIFY_URL = "/api/auth/phone/verify/"

# The OTP service generates the plaintext code; tests pin it so they can verify
# with a known value instead of reading it out of a delivery log.
FIXED_CODE = "246810"


def _api_for(user) -> APIClient:
    api = APIClient()
    api.force_authenticate(user)
    return api


def _manager(email="verify-manager@printy.test", phone="0712345678"):
    user = User.objects.create_user(
        email=email, password="pw-verify-1", role=User.Role.PARTNER, phone=phone
    )
    return user


@mock.patch("clients.services.otp.generate_code", return_value=FIXED_CODE)
class PhoneVerificationFlowTests(TestCase):
    def setUp(self):
        self.user = _manager()
        self.api = _api_for(self.user)

    def _request_code(self):
        return self.api.post(REQUEST_URL, {}, format="json")

    def _verify(self, code=FIXED_CODE):
        return self.api.post(VERIFY_URL, {"code": code}, format="json")

    # happy path ---------------------------------------------------------
    def test_saved_phone_starts_unverified(self, _code):
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.phone_normalized, "254712345678")
        self.assertIsNone(profile.phone_verified_at)
        self.assertFalse(service.profile_phone_status(self.user)["verified"])

    def test_request_then_verify_sets_the_payout_gate(self, _code):
        response = self._request_code()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["phone_masked"], "25471***78")
        self.assertNotIn("code_debug", response.json())

        challenge = ClientOtp.objects.get(purpose=ClientOtp.Purpose.PROFILE_PHONE)
        self.assertEqual(challenge.phone_normalized, "254712345678")
        # The code is stored hashed and the plaintext is never in the row.
        self.assertNotIn(FIXED_CODE, challenge.code_hash)

        verified = self._verify()
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertTrue(verified.json()["is_phone_verified"])

        profile = UserProfile.objects.get(user=self.user)
        self.assertIsNotNone(profile.phone_verified_at)
        self.assertTrue(service.profile_phone_status(self.user)["verified"])

        # This is exactly what auto payouts read before sending money.
        from jobs.auto_payouts import verified_msisdn

        self.assertEqual(verified_msisdn(self.user), "254712345678")

    def test_verify_without_a_request_is_refused(self, _code):
        response = self._verify()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "otp_invalid")
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_wrong_code_counts_an_attempt_and_does_not_verify(self, _code):
        self._request_code()
        response = self._verify("000000")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "otp_invalid")
        challenge = ClientOtp.objects.get(purpose=ClientOtp.Purpose.PROFILE_PHONE)
        self.assertEqual(challenge.attempt_count, 1)
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_too_many_wrong_codes_locks_the_challenge(self, _code):
        self._request_code()
        for _ in range(5):
            self._verify("000000")
        response = self._verify(FIXED_CODE)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "otp_locked")
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_expired_code_is_refused(self, _code):
        self._request_code()
        ClientOtp.objects.filter(purpose=ClientOtp.Purpose.PROFILE_PHONE).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self._verify()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "otp_expired")

    def test_second_request_inside_the_cooldown_is_throttled(self, _code):
        self.assertEqual(self._request_code().status_code, 200)
        response = self._request_code()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "otp_throttled")
        self.assertEqual(
            ClientOtp.objects.filter(purpose=ClientOtp.Purpose.PROFILE_PHONE).count(), 1
        )

    def test_request_on_a_verified_number_is_idempotent_and_sends_nothing(self, _code):
        set_profile_phone(self.user, "0712345678", verified=True)
        response = self._request_code()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["already_verified"])
        self.assertFalse(
            ClientOtp.objects.filter(purpose=ClientOtp.Purpose.PROFILE_PHONE).exists()
        )

    def test_account_without_a_phone_is_told_to_add_one(self, _code):
        bare = User.objects.create_user(
            email="no-phone@printy.test", password="pw", role=User.Role.PRODUCTION
        )
        api = _api_for(bare)
        response = api.post(REQUEST_URL, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "no_phone")
        response = api.post(VERIFY_URL, {"code": FIXED_CODE}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "no_phone")

    def test_number_already_verified_on_another_account_is_refused(self, _code):
        other = _manager(email="other-manager@printy.test", phone="0799000111")
        set_profile_phone(other, "0799000111", verified=True)
        set_profile_phone(self.user, "0799000111", verified=False)

        response = self._request_code()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "phone_in_use")
        self.assertFalse(
            ClientOtp.objects.filter(purpose=ClientOtp.Purpose.PROFILE_PHONE).exists()
        )

    def test_sms_failure_is_reported_and_never_claims_success(self, _code):
        failing = mock.Mock()
        failing.name = "broken"
        failing.send.return_value = DeliveryResult(ok=False, provider="broken", error="down")
        with mock.patch("clients.services.messaging.get_provider", return_value=failing):
            response = self._request_code()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "message_not_sent")
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_link_otp_cannot_verify_an_account_phone(self, _code):
        # A challenge under the client-link purpose must not satisfy the
        # account-phone flow, even for the same number and code.
        from django.contrib.auth.hashers import make_password

        ClientOtp.objects.create(
            phone_normalized="254712345678",
            purpose=ClientOtp.Purpose.CLIENT_ACTIONS,
            code_hash=make_password(FIXED_CODE),
            expires_at=timezone.now() + timedelta(minutes=10),
            last_sent_at=timezone.now(),
        )
        response = self._verify()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "otp_invalid")
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_changing_the_number_requires_verifying_again(self, _code):
        set_profile_phone(self.user, "0712345678", verified=True)
        response = self.api.patch("/api/auth/me/", {"phone": "0722111222"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

        self._request_code()
        self.assertEqual(self._verify().status_code, 200)
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.phone_normalized, "254722111222")
        self.assertIsNotNone(profile.phone_verified_at)

    def test_anonymous_request_is_refused(self, _code):
        response = APIClient().post(REQUEST_URL, {}, format="json")
        self.assertIn(response.status_code, (401, 403))


class PhoneDeliveryLogTests(TestCase):
    def test_verification_sms_is_logged_with_the_code_redacted(self):
        user = _manager(email="redact@printy.test", phone="0733000444")
        with mock.patch("clients.services.otp.generate_code", return_value=FIXED_CODE):
            service.request_profile_phone_otp(user)
        delivery = MessageDelivery.objects.filter(client=user).latest("id")
        self.assertNotIn(FIXED_CODE, delivery.body)
        self.assertEqual(delivery.recipient, "254733000444")

    def test_client_opt_out_does_not_block_verifying_your_own_number(self):
        from clients.services.messaging import set_client_opt_out

        user = _manager(email="optout@printy.test", phone="0733000555")
        set_client_opt_out("254733000555", True)
        with mock.patch("clients.services.otp.generate_code", return_value=FIXED_CODE):
            outcome = service.request_profile_phone_otp(user)
        self.assertNotEqual(outcome.delivery_status, MessageDelivery.Status.SKIPPED_OPT_OUT)


class StaffOverrideTests(TestCase):
    def setUp(self):
        self.user = _manager(email="override@printy.test", phone="0744000111")

    def test_command_verifies_a_number(self):
        call_command("verify_profile_phone", "--email", "override@printy.test", verbosity=0)
        profile = UserProfile.objects.get(user=self.user)
        self.assertIsNotNone(profile.phone_verified_at)
        self.assertEqual(profile.phone_normalized, "254744000111")

    def test_command_can_clear_verification(self):
        set_profile_phone(self.user, "0744000111", verified=True)
        call_command(
            "verify_profile_phone", "--email", "override@printy.test", "--clear", verbosity=0
        )
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_command_dry_run_changes_nothing(self):
        call_command(
            "verify_profile_phone", "--email", "override@printy.test", "--dry-run", verbosity=0
        )
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_command_refuses_an_ambiguous_phone(self):
        other = _manager(email="override-2@printy.test", phone="0744000111")
        set_profile_phone(other, "0744000111", verified=False)
        with self.assertRaises(CommandError):
            call_command("verify_profile_phone", "--phone", "0744000111", verbosity=0)

    def test_command_rejects_an_account_without_a_phone(self):
        bare = User.objects.create_user(
            email="bare-override@printy.test", password="pw", role=User.Role.PRODUCTION
        )
        with self.assertRaises(CommandError):
            call_command("verify_profile_phone", "--user-id", str(bare.pk), verbosity=0)

    def test_command_needs_a_selector(self):
        with self.assertRaises(CommandError):
            call_command("verify_profile_phone", verbosity=0)

    def _admin(self):
        model_admin = UserProfileAdmin(UserProfile, AdminSite())
        request = RequestFactory().post("/admin/accounts/userprofile/")
        request.session = {}
        request._messages = FallbackStorage(request)
        return model_admin, request

    def test_admin_action_marks_the_number_verified(self):
        model_admin, request = self._admin()
        queryset = UserProfile.objects.filter(user=self.user)
        model_admin.mark_phone_verified(request, queryset)
        self.assertIsNotNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_admin_action_clears_verification(self):
        set_profile_phone(self.user, "0744000111", verified=True)
        model_admin, request = self._admin()
        model_admin.clear_phone_verification(request, UserProfile.objects.filter(user=self.user))
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_admin_action_skips_a_number_verified_elsewhere(self):
        other = _manager(email="override-3@printy.test", phone="0755000222")
        set_profile_phone(other, "0755000222", verified=True)
        set_profile_phone(self.user, "0755000222", verified=False)

        model_admin, request = self._admin()
        model_admin.mark_phone_verified(request, UserProfile.objects.filter(user=self.user))
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)
        # The conflict is surfaced to the staff user, never swallowed.
        self.assertTrue(any("another account" in str(m) for m in request._messages))


@override_settings(CLIENT_OTP_ECHO=True)
class OtpEchoSeamTests(TestCase):
    def test_echo_is_available_for_local_builds_only_when_enabled(self):
        user = _manager(email="echo@printy.test", phone="0766000333")
        with mock.patch("clients.services.otp.generate_code", return_value=FIXED_CODE):
            response = _api_for(user).post(REQUEST_URL, {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["code_debug"], FIXED_CODE)


@override_settings(PHONE_OTP_ENABLED=False)
class PhoneOtpPausedTests(TestCase):
    """PHONE_OTP_ENABLED is off: no billable SMS is ever sent.

    This is the shipping default. Africa's Talking charges per message, so the
    self-service flow stays paused until the budget is approved: the endpoints
    answer 503 `otp_paused`, create no challenge and log no delivery. Staff
    verification (command / admin actions) keeps working, because it sends
    nothing.
    """

    def setUp(self):
        self.user = _manager(email="paused@printy.test", phone="0777000111")
        self.api = _api_for(self.user)

    def test_request_is_paused_and_costs_nothing(self):
        response = self.api.post(REQUEST_URL, {}, format="json")
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["code"], "otp_paused")
        self.assertTrue(body["otp_paused"])
        self.assertIn("paused", body["detail"])
        self.assertFalse(
            ClientOtp.objects.filter(purpose=ClientOtp.Purpose.PROFILE_PHONE).exists()
        )
        self.assertFalse(MessageDelivery.objects.filter(client=self.user).exists())

    def test_verify_is_paused(self):
        response = self.api.post(VERIFY_URL, {"code": FIXED_CODE}, format="json")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "otp_paused")
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)

    def test_already_verified_account_still_gets_a_truthful_answer(self):
        set_profile_phone(self.user, "0777000111", verified=True)
        response = self.api.post(REQUEST_URL, {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["already_verified"])

    def test_account_without_a_phone_is_told_to_add_one(self):
        bare = User.objects.create_user(
            email="paused-bare@printy.test", password="pw", role=User.Role.PRODUCTION
        )
        response = _api_for(bare).post(REQUEST_URL, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "no_phone")

    def test_staff_override_still_works_while_paused(self):
        call_command("verify_profile_phone", "--email", "paused@printy.test", verbosity=0)
        self.assertIsNotNone(UserProfile.objects.get(user=self.user).phone_verified_at)
        self.assertFalse(MessageDelivery.objects.filter(client=self.user).exists())

    def test_service_layer_refuses_even_if_a_view_forgets(self):
        with self.assertRaises(service.PhoneVerificationPaused):
            service.request_profile_phone_otp(self.user)
        with self.assertRaises(service.PhoneVerificationPaused):
            service.confirm_profile_phone(self.user, FIXED_CODE)
