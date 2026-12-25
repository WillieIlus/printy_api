"""/q/<token>/ public quote page API (Phase B).

Safe projection only: manager name + verified flag, spec, price, ready-by,
expiry. No manager or client contact anywhere, generic invalid response,
utm/referrer captured first-touch on the quote request.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from payments.models import Payment
from quotes.models import Quote, QuoteItem, QuoteRequest, QuoteShareLink
from shops.models import Shop

TOKEN = "q-token-test-1234567890"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PublicQuoteTokenTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="q-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Mary Manager",
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        profile.manager_verified = True
        profile.phone = "+254700000777"
        profile.phone_normalized = "254700000777"
        profile.save(update_fields=["manager_verified", "phone", "phone_normalized", "updated_at"])
        self.buyer = User.objects.create_user(
            email="q-buyer@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Zawadi Mwangi",
        )
        self.shop_owner = User.objects.create_user(
            email="q-shop@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner, name="Secret Press Ltd", slug="secret-press", is_active=True
        )
        self.quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Zawadi Mwangi",
            customer_email="zawadi.mwangi@example.test",
            customer_phone="+254722999888",
            status="submitted",
        )
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=Quote.SENT,
            total=Decimal("1500.00"),
            expires_at=timezone.now() + timedelta(days=3),
            estimated_ready_at=timezone.now() + timedelta(days=2),
            human_ready_text="Ready in 2 days",
        )
        QuoteItem.objects.create(
            quote_request=self.quote_request,
            quote=self.quote,
            title="Business cards",
            quantity=250,
        )
        self.link = QuoteShareLink.objects.create(
            quote=self.quote,
            token=TOKEN,
            expires_at=timezone.now() + timedelta(days=30),
            created_by=self.manager,
        )

    def _get(self, token=TOKEN, *, user=None, **params):
        if user is not None:
            self.api.force_authenticate(user=user)
        else:
            self.api.force_authenticate(user=None)
        return self.api.get(f"/api/q/{token}/", params)

    def test_ok_state_carries_manager_spec_price_and_ready_by_without_contact(self):
        response = self._get()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["state"], "ok")
        self.assertEqual(body["manager_name"], "Mary Manager")
        self.assertIs(body["manager_verified"], True)
        self.assertEqual(body["price"]["amount"], "1500.00")
        self.assertTrue(body["ready_at"])
        self.assertEqual(body["ready_label"], "Ready in 2 days")
        self.assertTrue(body["expires_at"])
        self.assertEqual(body["items"][0]["quantity"], 250)
        self.assertIn("no-store", response.get("Cache-Control", ""))

        blob = response.content.decode().lower()
        for secret in (
            "mwangi",
            "zawadi.mwangi@example.test",
            "254722999888",
            "254700000777",
            "q-manager@example.test",
            "secret press",
        ):
            self.assertNotIn(secret, blob)
        self.assertIsNone(body["payment_id"])

    def test_unverified_manager_has_no_badge_flag(self):
        profile = UserProfile.objects.get(user=self.manager)
        profile.manager_verified = False
        profile.save(update_fields=["manager_verified", "updated_at"])
        body = self._get().json()
        self.assertIs(body["manager_verified"], False)
        self.assertEqual(body["manager_name"], "Mary Manager")

    def test_invalid_token_is_generic_404(self):
        response = self._get(token="does-not-exist")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["state"], "invalid")
        self.assertEqual(response.json()["detail"], "This link is not valid.")
        self.assertIn("no-store", response.get("Cache-Control", ""))

    def test_expired_quote_state(self):
        self.quote.expires_at = timezone.now() - timedelta(hours=1)
        self.quote.save(update_fields=["expires_at", "updated_at"])
        body = self._get().json()
        self.assertEqual(body["state"], "expired")

    def test_expired_link_carries_no_price_items_or_job_code(self):
        # Access audit (L6): a dead/forwarded share link must not keep
        # circulating the price, line items or job code. The manager's
        # public name remains so the buyer knows who to ask next.
        self.quote.expires_at = timezone.now() - timedelta(hours=1)
        self.quote.save(update_fields=["expires_at", "updated_at"])
        body = self._get().json()
        self.assertEqual(body["state"], "expired")
        self.assertIsNone(body["price"]["amount"])
        self.assertEqual(body["items"], [])
        self.assertEqual(body["job_code"], "")
        self.assertIsNone(body["ready_at"])
        self.assertEqual(body["manager_name"], "Mary Manager")

    def test_updated_state_points_at_newest_version_token(self):
        newer = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=Quote.SENT,
            total=Decimal("1600.00"),
            expires_at=timezone.now() + timedelta(days=3),
        )
        newer_link = QuoteShareLink.objects.create(
            quote=newer,
            token="q-token-newer-0987654321",
            expires_at=timezone.now() + timedelta(days=30),
            created_by=self.manager,
        )
        body = self._get().json()
        self.assertEqual(body["state"], "updated")
        self.assertEqual(body["new_token"], newer_link.token)

    def test_accepted_state_exposes_payment_only_to_owner(self):
        self.quote.status = Quote.ACCEPTED
        self.quote.accepted_at = timezone.now()
        self.quote.save(update_fields=["status", "accepted_at", "updated_at"])
        payment = Payment.objects.create(
            quote=self.quote,
            payer=self.buyer,
            amount=Decimal("1500.00"),
            status=Payment.STATUS_PENDING,
        )

        anon_body = self._get().json()
        self.assertEqual(anon_body["state"], "accepted")
        self.assertIsNone(anon_body["payment_id"])

        owner_body = self._get(user=self.buyer).json()
        self.assertEqual(owner_body["state"], "accepted")
        self.assertEqual(owner_body["payment_id"], payment.id)
        self.assertEqual(owner_body["payment_status"], Payment.STATUS_PENDING)

    def test_utm_and_referrer_captured_first_touch_only(self):
        response = self._get(
            utm_source="google",
            utm_medium="cpc",
            first_visit_referrer="https://www.google.com/",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.quote_request.refresh_from_db()
        self.assertEqual(self.quote_request.utm_source, "google")
        self.assertEqual(self.quote_request.utm_medium, "cpc")
        self.assertEqual(
            self.quote_request.first_visit_referrer, "https://www.google.com/"
        )

        self._get(utm_source="bing", utm_campaign="later")
        self.quote_request.refresh_from_db()
        # First touch wins for source; a still-blank campaign fills in.
        self.assertEqual(self.quote_request.utm_source, "google")
        self.assertEqual(self.quote_request.utm_campaign, "later")

    def test_referer_header_fallback_when_no_explicit_referrer(self):
        response = self.api.get(
            f"/api/q/{TOKEN}/", HTTP_REFERER="https://www.google.com/search"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.quote_request.refresh_from_db()
        self.assertEqual(
            self.quote_request.first_visit_referrer,
            "https://www.google.com/search",
        )
