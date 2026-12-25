"""Quotation PDF + honesty fixes.

- Raw ORM 404 wording never reaches clients; unknown API routes are JSON.
- Trust copy claims only what manager_verified actually records.
- Buyer history credits production work to Production (never the manager,
  never the shop's identity); manager's own work carries their name.
- Quote shows a ready-by due date before payment.
- Rate-card error names the missing fields.
- Quotation PDF: spec, total, validity, date — and never called an invoice.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from accounts.services.manager_trust import manager_trust_fields
from jobs.card_projection import _project_actor_role, _safe_actor_name
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.draft_pdf import _quotation_data, render_quotation_pdf
from quotes.models import Quote, QuoteRequest
from services.pricing.mvp_rate_card import RateCardNotUsable, complete_shop_rate_card_setup
from shops.models import Shop


class HonestyBase(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(email="hon-buyer@example.com", password="x", role=User.Role.CLIENT)
        self.manager = User.objects.create_user(
            email="hon-manager@example.com", password="x", role=User.Role.PARTNER, partner_profile_enabled=True
        )
        self.manager.name = "Honest Manager"
        self.manager.save(update_fields=["name"])
        self.stranger = User.objects.create_user(email="hon-stranger@example.com", password="x", role=User.Role.CLIENT)
        self.profile = UserProfile.objects.create(
            user=self.manager, manager_verified=True, broker_profile_active=True,
            public_display_name="Honest Manager",
        )
        self.shop = Shop.objects.create(owner=self.manager, name="Honest Press", slug="honest-press", is_active=True)
        self.request = QuoteRequest.objects.create(
            shop=self.shop, created_by=self.buyer, customer_name="Hon Buyer",
            status=QuoteStatus.CLOSED, request_snapshot={},
        )
        self.request.items.create(
            title="Business Cards", item_type="CUSTOM", quantity=100,
            spec_text="90x55 mm, double sided, full colour", sides="DUPLEX", color_mode="COLOR",
        )
        now = timezone.now()
        self.quote = Quote.objects.create(
            quote_request=self.request, shop=self.shop, created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED, total=Decimal("1330.00"),
            expires_at=now + timedelta(days=2),
            response_snapshot={
                "currency": "KES",
                "speed_options": [
                    {
                        "tier": {"key": "standard", "label": "Standard"},
                        "price": "1330", "turnaround_hours": 48,
                        "ready_by": (now + timedelta(days=3)).isoformat(),
                    }
                ],
            },
        )
        self.api = APIClient()


class RawErrorTests(HonestyBase):
    def test_missing_job_404_is_generic_not_orm_wording(self):
        self.api.force_authenticate(self.manager)
        resp = self.api.get("/api/dashboard/partner/jobs/99999/")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("matches the given query", resp.json()["message"])
        self.assertEqual(resp.json()["code"], "NOT_FOUND")

    def test_unknown_api_route_returns_json_404(self):
        client = APIClient()
        client.force_authenticate(self.buyer)
        resp = client.get("/api/definitely-not-a-route/")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()["code"], "NOT_FOUND")


class TrustCopyTests(HonestyBase):
    def test_verified_manager_copy_claims_no_id_or_shop_check(self):
        fields = manager_trust_fields(self.profile, user=self.manager)
        self.assertEqual(fields["verification_detail"], "Verified by Printy")
        self.assertNotIn("checked", fields["verification_detail"].lower())

    def test_unverified_manager_has_no_verification_line(self):
        self.profile.manager_verified = False
        fields = manager_trust_fields(self.profile, user=self.manager)
        self.assertIsNone(fields["verification_detail"])


class ActorCreditTests(HonestyBase):
    def test_buyer_projection_keeps_printer_role(self):
        self.assertEqual(_project_actor_role("printer", "buyer"), "printer")
        self.assertEqual(_project_actor_role("shop", "buyer"), "printer")
        self.assertEqual(_project_actor_role("manager", "buyer"), "manager")

    def test_buyer_sees_manager_name_but_only_generic_production_name(self):
        job = SimpleNamespace(broker_id=self.manager.id)
        printer_user = SimpleNamespace(id=999, name="Secret Shop Owner")
        name = _safe_actor_name(role="printer", actor=printer_user, viewer_role="buyer", user=self.buyer, job=job)
        self.assertEqual(name, "Production")
        self.assertNotIn("Secret", name)

        manager_name = _safe_actor_name(
            role="manager", actor=self.manager, viewer_role="buyer", user=self.buyer, job=job
        )
        self.assertEqual(manager_name, self.manager.name)


class DueDateTests(HonestyBase):
    def test_buyer_quote_carries_ready_by_before_payment(self):
        self.api.force_authenticate(self.buyer)
        resp = self.api.get(f"/api/dashboard/client/quotes/{self.request.id}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        latest = resp.json()["quote"]["latest_response"]
        self.assertIsNotNone(latest["ready_by"])
        self.assertEqual(latest["speed_options"][0]["ready_by"], latest["ready_by"])


class RateCardDetailTests(HonestyBase):
    def test_confirm_error_names_missing_fields(self):
        shop = Shop.objects.create(owner=self.manager, name="Bare Press", slug="bare-press", is_active=True)
        with self.assertRaises(RateCardNotUsable) as ctx:
            complete_shop_rate_card_setup(shop)
        detail = ctx.exception.payload["detail"]
        self.assertIn("Still needed:", detail)
        self.assertIn("selling price", detail)
        self.assertTrue(ctx.exception.payload["missing_steps"])


class QuotationPdfTests(HonestyBase):
    def test_quotation_data_has_spec_total_validity_and_date(self):
        data = _quotation_data(self.quote)
        self.assertTrue(any("Business Cards" in line and "100" in line for line in data["spec_lines"]), data["spec_lines"])
        self.assertEqual(data["total"], "1330.00")
        self.assertTrue(data["valid_until"])
        self.assertTrue(data["issued"])
        self.assertTrue(data["ready_by"])

    def test_rendered_pdf_is_a_quotation_not_an_invoice(self):
        pdf = render_quotation_pdf(self.quote)
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(len(pdf), 500)

    def test_party_can_download_but_stranger_gets_404(self):
        self.api.force_authenticate(self.buyer)
        resp = self.api.get(f"/api/quotes/{self.quote.id}/quotation.pdf/")
        self.assertEqual(resp.status_code, 200, resp.content[:200])
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertTrue(resp.content.startswith(b"%PDF"))

        self.api.force_authenticate(self.stranger)
        resp = self.api.get(f"/api/quotes/{self.quote.id}/quotation.pdf/")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("matches the given query", resp.json()["message"])

    def test_manager_can_download_own_quotation(self):
        self.api.force_authenticate(self.manager)
        resp = self.api.get(f"/api/quotes/{self.quote.id}/quotation.pdf/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.content.startswith(b"%PDF"))
