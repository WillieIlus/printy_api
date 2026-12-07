"""End-to-end receiving regressions: buyer gets the quote, manager gets the request."""

from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from notifications.models import Notification
from pricing.models import QuantityPricingTier
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import CalculatorDraft, Quote, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ReceivingFlowRegressionTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="receive-buyer@test.com",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Receive Buyer",
        )
        self.manager = User.objects.create_user(
            email="receive-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Receive Manager",
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "manager_public_opt_in": True, "broker_profile_active": True},
        )
        self.shop_owner = User.objects.create_user(
            email="receive-shop@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
            name="Receive Shop",
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Receive Shop",
            slug="receive-shop",
            is_active=True,
            standard_turnaround_hours=48,
        )
        QuantityPricingTier.objects.create(
            name="Receive tier",
            min_sheets=1,
            max_sheets=None,
            multiplier=Decimal("1.50"),
            minimum_order_floor=Decimal("700.00"),
        )

    def _draft(self):
        draft = CalculatorDraft.objects.create(
            user=self.buyer,
            title="Receive draft",
            calculator_inputs_snapshot={
                "product_type": "business_card",
                "quantity": 100,
                "finished_size": "90x50mm",
            },
            request_details_snapshot={"customer_name": "Receive Buyer"},
        )
        return draft

    def test_manager_appears_in_the_buyer_manager_picker(self):
        self.api.force_authenticate(user=self.buyer)
        intake = self.api.get(
            "/api/intake/recommended-managers/",
            {"product_type": "business_card", "quantity": 100},
        )
        self.assertEqual(intake.status_code, 200, intake.content)
        self.assertIn(self.manager.id, [row["id"] for row in intake.json()["results"]])

    def test_let_printy_assign_routes_to_a_real_manager(self):
        self.api.force_authenticate(user=self.buyer)
        draft = self._draft()
        sent = self.api.post(
            f"/api/calculator/drafts/{draft.id}/send/",
            {"manager_selection_mode": "printy_auto"},
            format="json",
        )
        self.assertEqual(sent.status_code, 201, sent.content)
        request_id = sent.json()[0]["id"]
        quote_request = QuoteRequest.objects.get(pk=request_id)
        self.assertEqual(quote_request.assigned_manager_id, self.manager.id)
        self.assertEqual(quote_request.manager_selection_mode, QuoteRequest.MANAGER_SELECTION_PRINTY_AUTO)

    def test_let_printy_assign_without_a_real_manager_queues_the_request(self):
        self.manager.profile.manager_verified = False
        self.manager.profile.accepts_new_jobs = False
        self.manager.profile.save(
            update_fields=["manager_verified", "accepts_new_jobs", "updated_at"]
        )
        self.api.force_authenticate(user=self.buyer)
        draft = self._draft()

        sent = self.api.post(
            f"/api/calculator/drafts/{draft.id}/send/",
            {"manager_selection_mode": "printy_auto"},
            format="json",
        )
        self.assertEqual(sent.status_code, 201, sent.content)
        request_id = sent.json()[0]["id"]
        quote_request = QuoteRequest.objects.get(pk=request_id)

        self.assertNotEqual(quote_request.assigned_manager_id, self.manager.id)
        self.assertTrue(quote_request.assigned_manager.profile.is_system_account)
        assignment = quote_request.request_snapshot["assignment"]
        self.assertTrue(assignment["needs_manager_match"])
        self.assertEqual(assignment["match_status"], "waiting_for_manager")
        self.assertTrue(assignment["manager_match_due_at"])
        self.assertTrue(
            Notification.objects.filter(
                user=self.buyer,
                object_type="quote_request",
                object_id=request_id,
            ).exists()
        )

    def test_manager_receives_the_request_the_buyer_sent_to_them(self):
        self.api.force_authenticate(user=self.buyer)
        draft = self._draft()
        sent = self.api.post(
            f"/api/calculator/drafts/{draft.id}/send/",
            {
                "selected_manager_id": self.manager.id,
                "manager_selection_mode": "client_selected",
            },
            format="json",
        )
        self.assertEqual(sent.status_code, 201, sent.content)
        request_id = sent.json()[0]["id"]

        self.api.force_authenticate(user=self.manager)
        listed = self.api.get("/api/dashboard/partner/quotes/")
        self.assertEqual(listed.status_code, 200, listed.content)
        ids = [row["id"] for row in listed.json()["results"]]
        self.assertIn(request_id, ids)

    def test_buyer_receives_the_quote_the_manager_sent(self):
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Receive Buyer",
            customer_email=self.buyer.email,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={"source": "manager_led_intake"},
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={
                "pricing": {"grand_total": "1000.00"},
                "totals": {"grand_total": "1000.00"},
                "customer_pricing": {"final_client_price": "1000.00"},
            },
        )
        self.api.force_authenticate(user=self.manager)
        with self.captureOnCommitCallbacks(execute=True):
            sent = self.api.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {"broker_margin_value": "75", "speed_tier": "standard"},
                format="json",
            )
        self.assertEqual(sent.status_code, 200, sent.content)

        self.api.force_authenticate(user=self.buyer)
        feed = self.api.get("/api/calculator/buyer-quotes/")
        self.assertEqual(feed.status_code, 200, feed.content)
        rows = [row for row in feed.json() if row["item_type"] == "quote_request" and row["quote_request"]["id"] == quote_request.id]
        self.assertTrue(rows, feed.json())
        latest = rows[0]["quote_request"]["latest_response"]
        self.assertIsNotNone(latest)
        self.assertEqual(latest["id"], quote.id)
        quote.refresh_from_db()
        self.assertEqual(Decimal(str(latest["total"])), quote.total)

        inbox = self.api.get("/api/client/responses/")
        self.assertEqual(inbox.status_code, 200, inbox.content)
        self.assertIn(quote.id, [row["id"] for row in inbox.json()])

    def test_buyer_on_behalf_of_sees_the_quote_in_the_buyer_feed(self):
        quote_request = QuoteRequest.objects.create(
            created_by=self.manager,
            assigned_manager=self.manager,
            on_behalf_of=self.buyer,
            customer_name="Receive Buyer",
            customer_email=self.buyer.email,
            status=QuoteStatus.QUOTED,
            request_snapshot={"source": "partner_quote_builder"},
        )
        Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            client_quote_status="sent",
            sent_at="2026-12-06T00:00:00Z",
            sent_to_client_at="2026-12-06T00:00:00Z",
            total=Decimal("1000.00"),
            response_snapshot={"pricing": {"grand_total": "1000.00"}},
        )

        self.api.force_authenticate(user=self.buyer)
        feed = self.api.get("/api/calculator/buyer-quotes/")
        self.assertEqual(feed.status_code, 200, feed.content)
        ids = [row["quote_request"]["id"] for row in feed.json() if row["item_type"] == "quote_request"]
        self.assertIn(quote_request.id, ids)
