"""Growth loops: referrals, phone-only sign-up, guest quote by phone.

- Every account can share a referral code (minted lazily, stable across
  reads) and new sign-ups carrying the code are attributed to its owner.
- A buyer without an email can sign up with a verified phone number and
  sign in with phone + password afterwards.
- A guest can turn their calculator draft into a real quote request by
  proving their phone with an SMS code — no account, no email.
"""

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from accounts.services.phone import set_profile_phone
from accounts.services.referrals import attribute_referral, ensure_referral_code
from notifications.models import Notification
from pricing.models import SpeedTier
from quotes.choices import QuoteStatus
from quotes.models import CalculatorDraft, QuoteRequest
from shops.models import Shop

PHONE = "0712345678"
PHONE_NORMALIZED = "254712345678"
PASSWORD = "growth-pass-123"


def _make_user(email, *, name="Growth User", role=User.Role.CLIENT):
    return User.objects.create_user(email=email, password=PASSWORD, role=role, name=name)


def _request_signup_code(api, phone=PHONE):
    response = api.post("/api/auth/phone/signup-code/", {"phone": phone}, format="json")
    assert response.status_code == 200, response.content
    return response.json()["code_debug"]


class ReferralTests(TestCase):
    def setUp(self):
        # Throttle counters live in the cache and outlive the test rollback.
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()
        self.referrer = _make_user("referrer@test.com", name="Referrer")

    def _me(self, user):
        self.api.force_authenticate(user=user)
        response = self.api.get("/api/auth/me/")
        self.api.force_authenticate(user=None)
        return response

    def test_profile_mints_stable_code_and_counts(self):
        first = self._me(self.referrer)
        self.assertEqual(first.status_code, 200, first.content)
        code = first.json()["referral_code"]
        self.assertTrue(code)
        self.assertEqual(first.json()["referral_signups"], 0)
        self.assertEqual(first.json()["referral_active"], 0)
        second = self._me(self.referrer)
        self.assertEqual(second.json()["referral_code"], code)

    def test_signup_with_code_attributes_referrer(self):
        code = ensure_referral_code(self.referrer)
        response = self.api.post(
            "/api/auth/register/client/",
            {
                "email": "invited@test.com",
                "password": PASSWORD,
                "name": "Invited Buyer",
                "referral_code": code.lower(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        invited = User.objects.get(email="invited@test.com")
        self.assertEqual(invited.profile.referred_by_id, self.referrer.id)
        stats = self._me(self.referrer).json()
        self.assertEqual(stats["referral_signups"], 1)

    def test_unknown_code_signup_still_succeeds_without_attribution(self):
        response = self.api.post(
            "/api/auth/register/client/",
            {
                "email": "nocode@test.com",
                "password": PASSWORD,
                "name": "No Code",
                "referral_code": "ZZZZZZ",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        user = User.objects.get(email="nocode@test.com")
        from accounts.models import UserProfile

        profile = UserProfile.objects.filter(user=user).first()
        self.assertTrue(profile is None or profile.referred_by_id is None)

    def test_self_referral_is_refused(self):
        code = ensure_referral_code(self.referrer)
        self.assertFalse(attribute_referral(self.referrer, code))
        self.referrer.profile.refresh_from_db()
        self.assertIsNone(self.referrer.profile.referred_by_id)


@override_settings(CLIENT_OTP_ECHO=True, OTP_RESEND_COOLDOWN_SECONDS=0)
class PhoneOnlySignupTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()

    def test_phone_only_signup_then_phone_login(self):
        code = _request_signup_code(self.api)
        response = self.api.post(
            "/api/auth/register/client/",
            {"phone": PHONE, "phone_code": code, "password": PASSWORD, "name": "Phone Buyer"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        user = User.objects.get(profile__phone_normalized=PHONE_NORMALIZED)
        self.assertFalse(user.email)
        self.assertIsNotNone(user.profile.phone_verified_at)

        login = self.api.post("/api/auth/login/", {"phone": PHONE, "password": PASSWORD}, format="json")
        self.assertEqual(login.status_code, 200, login.content)

    def test_phone_only_signup_requires_code(self):
        response = self.api.post(
            "/api/auth/register/client/",
            {"phone": PHONE, "password": PASSWORD, "name": "No Code"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("phone_code", response.json().get("field_errors", {}))

    def test_wrong_code_rejected(self):
        _request_signup_code(self.api)
        response = self.api.post(
            "/api/auth/register/client/",
            {"phone": PHONE, "phone_code": "000000", "password": PASSWORD, "name": "Wrong Code"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("phone_code", response.json().get("field_errors", {}))

    def test_neither_email_nor_phone_rejected(self):
        response = self.api.post(
            "/api/auth/register/client/",
            {"password": PASSWORD, "name": "Nobody"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("email", response.json().get("field_errors", {}))


@override_settings(CLIENT_OTP_ECHO=True, OTP_RESEND_COOLDOWN_SECONDS=0)
class GuestQuoteByPhoneTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()
        self.draft = CalculatorDraft.objects.create(
            user=None,
            guest_session_key="growth-guest-1",
            title="Business Cards",
            calculator_inputs_snapshot={"product_type": "business_card", "quantity": 250},
            intent="save_draft",
        )

    def _submit(self, *, phone=PHONE, code=None, session_key="growth-guest-1", name="Guest Buyer", referral_code=""):
        payload = {
            "session_key": session_key,
            "phone": phone,
            "phone_code": code or _request_signup_code(self.api, phone),
            "name": name,
        }
        if referral_code:
            payload["referral_code"] = referral_code
        return self.api.post("/api/quote-requests/guest-by-phone/", payload, format="json")

    def test_guest_submits_quote_by_phone(self):
        response = self._submit()
        self.assertEqual(response.status_code, 201, response.content)
        quote_request = QuoteRequest.objects.get(id=response.json()["intake_id"])
        self.assertIsNone(quote_request.created_by_id)
        self.assertEqual(quote_request.customer_phone, PHONE_NORMALIZED)
        self.assertEqual(quote_request.customer_name, "Guest Buyer")

    def test_resubmit_same_session_returns_same_request(self):
        first = self._submit()
        self.assertEqual(first.status_code, 201, first.content)
        second = self._submit()
        self.assertEqual(second.status_code, 200, second.content)
        self.assertTrue(second.json()["already_submitted"])
        self.assertEqual(second.json()["intake_id"], first.json()["intake_id"])
        self.assertEqual(QuoteRequest.objects.count(), 1)

    def test_unknown_session_is_404(self):
        response = self._submit(session_key="no-such-session")
        self.assertEqual(response.status_code, 404, response.content)

    def test_wrong_code_is_400(self):
        response = self._submit(code="000000")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(QuoteRequest.objects.count(), 0)

    def test_guest_submit_with_assignable_manager_present(self):
        # Regression: with a real manager auto-assigned, the send path used
        # to dereference draft.user.id on the (user-less) guest draft.
        from accounts.models import UserProfile

        manager = User.objects.create_user(
            email="guest-manager@test.com", password="pass12345", role=User.Role.BROKER, name="Guest Manager"
        )
        UserProfile.objects.update_or_create(
            user=manager,
            defaults={
                "manager_verified": True,
                "broker_profile_active": True,
                "accepts_new_jobs": True,
                "public_display_name": "Guest Manager",
                "max_concurrent_jobs": 5,
            },
        )
        self.draft.request_details_snapshot = {"manager_selection_mode": "printy_auto"}
        self.draft.save(update_fields=["request_details_snapshot", "updated_at"])
        response = self._submit()
        self.assertEqual(response.status_code, 201, response.content)
        quote_request = QuoteRequest.objects.get(id=response.json()["intake_id"])
        self.assertIsNotNone(quote_request.assigned_manager_id)
        self.assertEqual(response.json()["manager_name"], "Guest Manager")

    def test_anonymous_response_never_falls_back_to_manager_email(self):
        from accounts.models import UserProfile

        manager = User.objects.create_user(
            email="private-guest-manager@test.com",
            password="pass12345",
            role=User.Role.BROKER,
            name="",
            partner_profile_enabled=True,
        )
        UserProfile.objects.update_or_create(
            user=manager,
            defaults={
                "manager_verified": True,
                "broker_profile_active": True,
                "accepts_new_jobs": True,
                "max_concurrent_jobs": 5,
            },
        )
        # Select the manager explicitly so this test exercises the response
        # projection rather than the recommendation algorithm's name rules.
        self.draft.request_details_snapshot = {"selected_manager_id": manager.id}
        self.draft.save(update_fields=["request_details_snapshot", "updated_at"])

        response = self._submit()

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["manager_name"], "Printy")
        self.assertNotIn(manager.email, response.content.decode())

    @override_settings(PHONE_OTP_ENABLED=False)
    def test_paused_guest_submission_is_refused_before_payload_validation(self):
        response = self.api.post("/api/quote-requests/guest-by-phone/", {}, format="json")

        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json()["code"], "otp_paused")
        self.assertTrue(response.json()["otp_paused"])
        self.assertEqual(QuoteRequest.objects.count(), 0)

    def test_number_with_existing_account_is_409(self):
        existing = _make_user("already@test.com", name="Already Here")
        set_profile_phone(existing, PHONE, verified=True)
        response = self._submit()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(QuoteRequest.objects.count(), 0)

    def test_request_through_a_friends_link_is_counted_for_them(self):
        from accounts.services.referrals import referral_stats

        referrer = _make_user("guest-referrer@test.com", name="Guest Referrer")
        code = ensure_referral_code(referrer)
        response = self._submit(referral_code=code.lower())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(referral_stats(referrer)["requests"], 1)
        self.api.force_authenticate(user=referrer)
        me = self.api.get("/api/auth/me/")
        self.api.force_authenticate(user=None)
        self.assertEqual(me.json()["referral_requests"], 1)

    def test_unknown_referral_code_credits_nobody_and_does_not_block_the_request(self):
        from accounts.services.referrals import referral_stats

        referrer = _make_user("guest-referrer-2@test.com", name="Other Referrer")
        ensure_referral_code(referrer)
        response = self._submit(referral_code="ZZZZZZ")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(referral_stats(referrer)["requests"], 0)


class SpeedChangeNotifyTests(TestCase):
    """Top-10 #6: when a shop changes its speed tiers, buyers with open
    requests at that shop are told — their chosen speed is priced from
    these tiers at quote time."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()
        owner = User.objects.create_user(
            email="speed-owner@test.com", password="pass12345", role=User.Role.PRODUCTION, name="Speed Press"
        )
        self.shop = Shop.objects.create(owner=owner, name="Speed Press", slug="speed-press", is_active=True)
        self.owner = owner
        for key, multiplier, order in (("standard", "1.000", 10), ("faster", "1.750", 20)):
            SpeedTier.objects.update_or_create(
                key=key,
                defaults={
                    "label": key.title(),
                    "multiplier": multiplier,
                    "target_turnaround_hours": {"default": 48 if key == "standard" else 24},
                    "sort_order": order,
                },
            )
        self.buyer = _make_user("speed-buyer@test.com", name="Speed Buyer")
        self.quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            status=QuoteStatus.SUBMITTED,
            customer_name="Speed Buyer",
        )

    def _save_speeds(self, tiers):
        self.api.force_authenticate(user=self.owner)
        return self.api.post(
            "/api/pricing/shop-speed-settings/",
            {"shop": self.shop.id, "tiers": tiers},
            format="json",
        )

    def test_enabling_a_tier_notifies_the_buyer(self):
        response = self._save_speeds([{"key": "faster", "enabled": True, "hours": 24}])
        self.assertEqual(response.status_code, 200, response.content)
        note = Notification.objects.get(
            user=self.buyer, notification_type=Notification.QUOTE_SPEED_CHANGED
        )
        self.assertEqual(note.object_id, self.quote_request.id)

    def test_unchanged_speeds_do_not_notify(self):
        first = self._save_speeds([{"key": "faster", "enabled": True, "hours": 24}])
        self.assertEqual(first.status_code, 200, first.content)
        Notification.objects.all().delete()
        second = self._save_speeds([{"key": "faster", "enabled": True, "hours": 24}])
        self.assertEqual(second.status_code, 200, second.content)
        self.assertFalse(
            Notification.objects.filter(
                user=self.buyer, notification_type=Notification.QUOTE_SPEED_CHANGED
            ).exists()
        )


class PublicStatsTests(TestCase):
    """Homepage counters are real counts or they do not ship."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()

    def test_counts_only_public_qualifying_rows(self):
        manager = _make_user("featured@test.com", name="Featured Mwangi", role=User.Role.PARTNER)
        manager.first_name = "Featured"
        manager.save(update_fields=["first_name"])
        from accounts.models import UserProfile

        UserProfile.objects.update_or_create(
            user=manager,
            defaults={
                "manager_verified": True,
                "manager_public_opt_in": True,
                "manager_speciality": "Same-day booklets in Nairobi CBD",
                "avatar": "avatars/featured.jpg",
            },
        )
        owner = User.objects.create_user(
            email="stats-owner@test.com", password="pass12345", role=User.Role.PRODUCTION, name="Stats Press"
        )
        Shop.objects.create(owner=owner, name="Stats Press", slug="stats-press", is_active=True, is_public=True)
        Shop.objects.create(owner=owner, name="Hidden Press", slug="hidden-press", is_active=True, is_public=False)

        response = self.api.get("/api/public/stats/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["print_managers"], 1)
        self.assertEqual(body["print_shops"], 1)
        self.assertIsInstance(body["jobs_completed"], int)
