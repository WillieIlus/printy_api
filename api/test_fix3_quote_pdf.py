"""FIX 3 Part B — quote PDF endpoint never 500s; returns JSON 503 unavailable."""
from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from quotes.choices import QuoteStatus
from quotes.draft_pdf import PDF_UNAVAILABLE_CODE, PDF_UNAVAILABLE_DETAIL
from quotes.models import QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class QuotePdfUnavailableTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="pdf-buyer@example.test", password="pass", role=User.Role.CLIENT
        )
        self.other_buyer = User.objects.create_user(
            email="pdf-other@example.test", password="pass", role=User.Role.CLIENT
        )
        self.manager = User.objects.create_user(
            email="pdf-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.unverified_manager = User.objects.create_user(
            email="pdf-unverified@example.test",
            password="pass",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
        )
        self.other_manager = User.objects.create_user(
            email="pdf-other-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
        )
        UserProfile.objects.update_or_create(
            user=self.other_manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.shop_owner = User.objects.create_user(
            email="pdf-shop@example.test", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner, name="PDF Press", slug="pdf-press", is_active=True
        )
        self.quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Buyer Name",
            customer_email=self.buyer.email,
            customer_phone="+254700000000",
            status=QuoteStatus.SUBMITTED,
        )

    def _get(self, path, user):
        self.api.force_authenticate(user=user)
        return self.api.get(path, HTTP_ACCEPT="text/html")

    def _assert_unavailable(self, response):
        self.assertEqual(response.status_code, 503, response.content)
        self.assertIn("application/json", response["Content-Type"])
        self.assertEqual(
            response.json(),
            {"code": PDF_UNAVAILABLE_CODE, "detail": PDF_UNAVAILABLE_DETAIL},
        )

    def test_buyer_owner_gets_json_503_not_500(self):
        response = self._get(f"/api/quote-requests/{self.quote_request.id}/download-pdf/", self.buyer)
        self._assert_unavailable(response)

    def test_assigned_verified_manager_gets_json_503_not_500(self):
        response = self._get(f"/api/quote-requests/{self.quote_request.id}/download-pdf/", self.manager)
        self._assert_unavailable(response)

    def test_unverified_assigned_manager_gets_pending_verification_403(self):
        self.quote_request.assigned_manager = self.unverified_manager
        self.quote_request.save(update_fields=["assigned_manager", "updated_at"])
        response = self._get(
            f"/api/quote-requests/{self.quote_request.id}/download-pdf/",
            self.unverified_manager,
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["code"], "manager_not_verified")

    def test_other_buyer_and_unrelated_manager_get_403(self):
        for user in (self.other_buyer, self.other_manager):
            response = self._get(
                f"/api/quote-requests/{self.quote_request.id}/download-pdf/", user
            )
            self.assertEqual(response.status_code, 403, response.content)

    def test_missing_request_is_404_json(self):
        response = self._get("/api/quote-requests/999999/download-pdf/", self.buyer)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertIn("application/json", response["Content-Type"])

    def test_unexpected_generator_failure_still_returns_json_503(self):
        with patch(
            "api.quote_views.render_calculator_draft_pdf",
            side_effect=RuntimeError("boom"),
        ):
            response = self._get(
                f"/api/quote-requests/{self.quote_request.id}/download-pdf/", self.buyer
            )
        self._assert_unavailable(response)

    def test_shop_incoming_download_pdf_is_503_json_not_500(self):
        response = self._get(
            f"/api/shops/{self.shop.slug}/incoming-requests/{self.quote_request.id}/download-pdf/",
            self.shop_owner,
        )
        self._assert_unavailable(response)

    def test_calculator_draft_download_pdf_is_503_json_not_500(self):
        response = self._get(f"/api/quote-drafts/{self.quote_request.id}/download-pdf/", self.buyer)
        self._assert_unavailable(response)
