"""A manager requesting artwork changes must be visible to the buyer.

Incident: the manager clicked "Request artwork changes", the buyer saw
nothing actionable — the tracked job still said "Artwork awaiting manager
approval", no upload control was offered, the manager's note appeared
nowhere on the job page, and the card history showed a blank "Job updated".
The notification existed (fan-out) but carried no note text.

These tests pin the buyer-facing projections: tracked/list artwork state,
the card problem entry, the card thread, and the rendered notification.
"""

from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import ManagedJob
from pricing.models import PlatformFeePolicy
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import ProductionOption, Quote, QuoteFinancialSplit, QuoteRequest
from shops.models import Shop

NOTE = "Logo is blurry — please upload a print-quality PDF."


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ArtworkChangesVisibilityTestCase(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="vis-buyer@test.com", password="pass12345", role=User.Role.CLIENT
        )
        self.manager = User.objects.create_user(
            email="vis-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        profile.manager_verified = True
        profile.broker_profile_active = True
        profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        self.shop_owner = User.objects.create_user(
            email="vis-shop@test.com", password="pass12345", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(owner=self.shop_owner, name="Vis Shop", slug="vis-shop", is_active=True)
        self.policy = PlatformFeePolicy.objects.create(
            name="Vis policy",
            printer_fee_rate=Decimal("0.0000"),
            broker_margin_fee_rate=Decimal("0.0000"),
            is_active=True,
        )
        qr = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Vis Buyer",
            customer_email=self.buyer.email,
            customer_phone="+254711222333",
            status=QuoteStatus.CLOSED,
        )
        po = ProductionOption.objects.create(
            quote_request=qr, shop=self.shop, production_cost=Decimal("1000.00"), created_by=self.manager
        )
        quote = Quote.objects.create(
            quote_request=qr,
            shop=self.shop,
            production_option=po,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            total=Decimal("1500.00"),
        )
        QuoteFinancialSplit.objects.create(
            quote=quote,
            policy_used=self.policy,
            production_option=po,
            production_cost=Decimal("1000.00"),
            broker_client_price=Decimal("1500.00"),
            gross_margin=Decimal("500.00"),
            printer_side_fee=Decimal("0.00"),
            broker_margin_fee=Decimal("0.00"),
            printy_fee=Decimal("0.00"),
            shop_payout=Decimal("1000.00"),
            broker_payout=Decimal("500.00"),
            client_total=Decimal("1500.00"),
            max_allowed_client_price=Decimal("5000.00"),
            applied_markup_multiple=Decimal("1.5000"),
        )
        self.job = ManagedJob.objects.create(
            title="Vis job",
            source_quote_request=qr,
            source_quote=quote,
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=self.buyer,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1500.00"),
            printy_fee=Decimal("0.00"),
            broker_payout=Decimal("500.00"),
        )

    def _upload_artwork(self):
        self.api.force_authenticate(user=self.buyer)
        response = self.api.post(
            f"/api/managed-jobs/{self.job.id}/files/artwork/",
            {"file": SimpleUploadedFile("artwork.pdf", b"%PDF-fake-content", content_type="application/pdf")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])

    def _request_changes(self):
        self._upload_artwork()
        self.api.force_authenticate(user=self.manager)
        response = self.api.post(
            f"/api/managed-jobs/{self.job.id}/artwork/workflow/",
            {"action": "manager_request_changes", "note": NOTE},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.api.force_authenticate(user=self.buyer)

    def _tracked(self):
        response = self.api.get(f"/api/dashboard/client/tracked-jobs/{self.job.id}/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()["job"]

    def _card(self, user):
        self.api.force_authenticate(user=user)
        response = self.api.get(f"/api/managed-jobs/{self.job.id}/card/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        cards = response.json().get("jobs") or []
        self.assertTrue(cards, response.content[:300])
        return cards[0]

    def test_awaiting_approval_before_any_decision(self):
        self._upload_artwork()
        job = self._tracked()
        self.assertEqual(job["artwork_status_label"], "Artwork awaiting manager approval")
        self.assertFalse(job["artwork_changes_requested"])
        self.assertEqual(job["artwork_review_note"], "")

    def test_tracked_state_after_manager_requests_changes(self):
        self._request_changes()
        job = self._tracked()
        self.assertEqual(job["artwork_status_label"], "Your manager requested changes to your artwork")
        self.assertTrue(job["artwork_required"], "buyer must be offered the upload action again")
        self.assertTrue(job["artwork_changes_requested"])
        self.assertEqual(job["artwork_review_note"], NOTE)
        self.assertTrue(job["artwork_reviewed_at"])

    def test_buyer_list_row_carries_changes_state(self):
        self._request_changes()
        response = self.api.get("/api/dashboard/client/jobs/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        rows = response.json()
        rows = rows.get("results") or rows.get("jobs") or (rows if isinstance(rows, list) else [])
        row = next(r for r in rows if r["id"] == self.job.id)
        self.assertTrue(row["artwork_changes_requested"])
        self.assertEqual(row["artwork_review_note"], NOTE)
        self.assertTrue(row["artwork_required"])

    def test_buyer_card_problem_and_thread(self):
        self._request_changes()
        card = self._card(self.buyer)
        problem = card.get("problem") or {}
        self.assertEqual(problem.get("kind"), "artwork_changes")
        self.assertEqual(problem.get("note"), NOTE)
        thread = card.get("thread") or []
        entries = [e for e in thread if e.get("title") == "Changes requested"]
        self.assertTrue(entries, f"thread titles: {[e.get('title') for e in thread]}")
        self.assertIn(NOTE, entries[0].get("body") or "")

    def test_manager_card_has_no_buyer_problem(self):
        self._request_changes()
        card = self._card(self.manager)
        self.assertIsNone(card.get("problem"))

    def test_notification_body_carries_the_note(self):
        self._request_changes()
        response = self.api.get("/api/me/notifications/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertIn(b"Artwork changes requested", response.content)
        self.assertIn(NOTE.encode(), response.content)
