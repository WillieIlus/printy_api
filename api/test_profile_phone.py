"""Confirming your own phone number with a code by SMS."""

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from accounts.services.phone import set_profile_phone
from clients.models import ClientContactPreference, ClientOtp, MessageDelivery


@override_settings(CLIENT_OTP_ECHO=True, OTP_RESEND_COOLDOWN_SECONDS=0)
class ProfilePhoneTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email="me@example.test", password="pass12345")
        set_profile_phone(self.user, "0711000001")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def _send(self, phone="0712345678"):
        return self.api.post("/api/profiles/me/phone/", {"phone": phone}, format="json")

    def _verify(self, code, phone="0712345678"):
        return self.api.post("/api/profiles/me/phone/verify/", {"phone": phone, "code": code}, format="json")

    def _profile(self):
        return UserProfile.objects.get(user=self.user)

    def test_number_is_stored_after_the_right_code(self):
        sent = self._send()
        self.assertEqual(sent.status_code, 200, sent.content)
        code = sent.json()["code"]
        self.assertNotIn(code, MessageDelivery.objects.latest("id").body)
        self.assertEqual(self._profile().phone_normalized, "254711000001")

        wrong = "000000" if code != "000000" else "111111"
        self.assertEqual(self._verify(wrong).status_code, 400)
        self.assertIsNone(self._profile().phone_verified_at)

        done = self._verify(code)
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(self._profile().phone_normalized, "254712345678")
        self.assertIsNotNone(self._profile().phone_verified_at)

    def test_code_for_one_number_does_not_confirm_another(self):
        code = self._send().json()["code"]
        self.assertEqual(self._verify(code, phone="0799999999").status_code, 400)

    def test_number_of_another_account_is_refused_after_the_code(self):
        other = User.objects.create_user(email="other@example.test", password="pass12345")
        set_profile_phone(other, "0712345678", verified=True)
        sent = self._send()
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(self._verify(sent.json()["code"]).status_code, 409)
        self.assertEqual(self._profile().phone_normalized, "254711000001")

    def test_bad_number_opted_out_number_and_signed_out(self):
        self.assertEqual(self._send("12345").status_code, 400)
        ClientContactPreference.objects.create(phone_normalized="254712345678", opted_out=True)
        self.assertEqual(self._send().status_code, 400)
        self.api.force_authenticate(None)
        self.assertIn(self._send().status_code, (401, 403))

    @override_settings(OTP_RESEND_COOLDOWN_SECONDS=60, CLIENT_OTP_ECHO=False)
    def test_resend_waits_and_the_code_is_not_in_the_answer(self):
        first = self._send()
        self.assertNotIn("code", first.json())
        self.assertEqual(self._send().status_code, 429)


@override_settings(PHONE_OTP_ENABLED=False)
class ProfilePhonePausedTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(email="paused-profile@example.test", password="pass12345")
        set_profile_phone(self.user, "0711000001")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_legacy_profile_routes_are_paused_before_validation_or_sms(self):
        for url, payload in (
            ("/api/profiles/me/phone/", {}),
            ("/api/profiles/me/phone/verify/", {}),
        ):
            with self.subTest(url=url):
                response = self.api.post(url, payload, format="json")
                self.assertEqual(response.status_code, 503, response.content)
                self.assertEqual(response.json()["code"], "otp_paused")
                self.assertTrue(response.json()["otp_paused"])
        self.assertFalse(ClientOtp.objects.filter(purpose=ClientOtp.Purpose.PROFILE_PHONE).exists())
        self.assertFalse(MessageDelivery.objects.filter(client=self.user).exists())
        self.assertIsNone(UserProfile.objects.get(user=self.user).phone_verified_at)
