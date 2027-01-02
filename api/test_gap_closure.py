"""Regression tests for the frontend-reported backend gaps."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import UserProfile
from api.canonical_jobs import _spec_summary, build_job_engine_payload
from clients.services.managed_clients import create_request_for_client
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import ManagedJob
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest, QuoteRequestMessage, QuoteShareLink
from quotes.ticket_references import resolve_job_ticket_request
from shops.models import Shop

User = get_user_model()


class GapClosureTests(TestCase):
    def setUp(self):
        def user(email, role, **extra):
            return User.objects.create_user(email=email, password="pass12345", role=role, **extra)

        self.buyer = user("gap-buyer@example.com", User.Role.CLIENT)
        self.manager = user("gap-manager@example.com", User.Role.PARTNER)
        self.owner = user("gap-shop@example.com", User.Role.PRODUCTION)
        self.stranger = user("gap-other@example.com", User.Role.CLIENT)
        self.admin = user("gap-admin@example.com", User.Role.ADMIN, is_staff=True, is_superuser=True)
        UserProfile.objects.update_or_create(user=self.manager, defaults={"manager_verified": True, "broker_profile_active": True})
        self.shop = Shop.objects.create(name="Hidden Print Shop", owner=self.owner, is_active=True)

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def request_and_quote(self, **extra):
        qr = QuoteRequest.objects.create(
            created_by=self.manager, created_by_manager=self.manager, assigned_manager=self.manager,
            on_behalf_of=self.buyer, customer_name="Gap Buyer", status=QuoteStatus.QUOTED, **extra,
        )
        quote = Quote.objects.create(
            quote_request=qr, shop=self.shop, created_by=self.manager,
            status=QuoteOfferStatus.SENT, total=Decimal("1500.00"),
        )
        return qr, quote

    def job(self, **extra):
        values = dict(title="Flyer", client=self.buyer, broker=self.manager, assigned_shop=self.shop,
                      status=ManagedJobStatus.IN_PRODUCTION, payment_status=ManagedJobPaymentStatus.CONFIRMED)
        values.update(extra)
        return ManagedJob.objects.create(**values)

    # 1
    def test_walk_in_specs_reach_the_job(self):
        details = {"product_type": "business_card", "quantity": 250, "finished_size": "90x55mm"}
        qr, *_ = create_request_for_client(manager=self.manager, name="Walk In", phone="0712345678",
                                           contact_permitted=True, details=details)
        self.assertTrue(qr.request_reference.startswith("JT-"))
        self.assertTrue(qr.legacy_references)
        self.assertTrue(qr.legacy_references[0].startswith("QR-"))
        self.assertEqual(resolve_job_ticket_request(qr.legacy_references[0]).pk, qr.pk)
        # Also covers rows written before calculator_inputs was stored.
        for drop in (False, True):
            if drop:
                qr.request_snapshot.pop("calculator_inputs")
            job = ManagedJob(title="x", source_quote_request=qr)
            self.assertEqual(_spec_summary(job)["quantity"], 250)
            self.assertEqual(build_job_engine_payload(job)["quantity"], 250)

    def test_missing_specs_do_not_turn_the_job_title_into_a_product(self):
        self.assertNotIn("product_type", _spec_summary(ManagedJob(title="Send this to the client")))

    # 2
    def test_manager_replies_and_the_buyer_receives_it(self):
        _, quote = self.request_and_quote()
        url = f"/api/shop/responses/{quote.id}/reply/"
        self.assertEqual(self.api(self.stranger).post(url, {"message": "hi"}, format="json").status_code, 403)
        response = self.api(self.manager).post(url, {"message": "Matt is fine."}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        message = QuoteRequestMessage.objects.get(quote=quote, body="Matt is fine.")
        self.assertEqual(message.recipient, self.buyer)

    # 3
    def test_manager_shares_without_naming_the_shop(self):
        qr, _ = self.request_and_quote()
        url = f"/api/quotes/{qr.id}/share/"
        response = self.api(self.manager).post(url, {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("Hidden Print Shop", response.data["whatsapp_text"])
        self.assertEqual(QuoteShareLink.objects.count(), 1)
        self.assertEqual(self.api(self.stranger).post(url, {}, format="json").status_code, 404)

    def test_share_without_a_quote_is_a_clear_error(self):
        qr = QuoteRequest.objects.create(created_by=self.manager, assigned_manager=self.manager, customer_name="A")
        for user in (self.manager, self.admin):
            response = self.api(user).post(f"/api/quotes/{qr.id}/share/", {}, format="json")
            self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(Quote.objects.filter(quote_request=qr).exists())

    # 4
    def test_buyer_opens_a_dispute_and_dismissing_restores_the_stage(self):
        job = self.job()
        url = f"/api/managed-jobs/{job.id}/dispute/"
        self.assertEqual(self.api(self.stranger).post(url, {"reason": "x"}, format="json").status_code, 404)
        self.assertEqual(self.api(self.buyer).post(url, {}, format="json").status_code, 400)
        response = self.api(self.buyer).post(url, {"reason": "Wrong colour"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        job.refresh_from_db()
        self.assertEqual((job.status, job.dispute_open, job.payout_hold), (ManagedJobStatus.DISPUTED, True, True))
        tracked = self.api(self.buyer).get(f"/api/dashboard/client/tracked-jobs/{job.id}/")
        self.assertTrue(tracked.data["job"]["dispute_open"], tracked.content)
        self.assertEqual(self.api(self.buyer).post(url, {"reason": "again"}, format="json").status_code, 400)
        listed = self.api(self.admin).get("/api/admin/disputes/")
        self.assertIn("Wrong colour", listed.content.decode())
        resolved = self.api(self.admin).post(f"/api/admin/disputes/{job.id}/resolve/",
                                             {"resolution": "dismiss", "reason": "Checked"}, format="json")
        self.assertEqual(resolved.status_code, 200, resolved.content)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.IN_PRODUCTION)

    def test_unpaid_or_settled_jobs_cannot_be_disputed(self):
        for extra in ({"status": ManagedJobStatus.AWAITING_PAYMENT}, {"payment_status": ManagedJobPaymentStatus.RELEASED}):
            job = self.job(**extra)
            response = self.api(self.buyer).post(f"/api/managed-jobs/{job.id}/dispute/", {"reason": "x"}, format="json")
            self.assertEqual(response.status_code, 400, response.content)

    # 5
    def test_buyer_can_upload_artwork_still_needed_after_accepting(self):
        qr, quote = self.request_and_quote()
        qr.status = QuoteStatus.CLOSED
        qr.save(update_fields=["status"])
        url = f"/api/quote-requests/{qr.id}/attachments/"

        def upload():
            file = SimpleUploadedFile("art.pdf", b"%PDF-1.4 test", content_type="application/pdf")
            return self.api(self.buyer).post(url, {"file": file, "name": "art.pdf"}, format="multipart")

        self.assertEqual(upload().status_code, 403)  # closed with nothing accepted
        quote.status = QuoteOfferStatus.ACCEPTED
        quote.save(update_fields=["status"])
        self.assertEqual(upload().status_code, 201)
        approved = self.api(self.manager).post(f"/api/quote-requests/{qr.id}/artwork/", {"action": "approve"}, format="json")
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(upload().status_code, 403)  # approved: closed again

    # 6
    def test_declining_the_only_offer_marks_the_request_rejected(self):
        qr, quote = self.request_and_quote()
        response = self.api(self.buyer).post(f"/api/client/responses/{quote.id}/reject/", {"reason": "Too high"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        qr.refresh_from_db()
        self.assertEqual(qr.status, QuoteStatus.REJECTED)

    def test_declining_one_of_two_offers_keeps_the_request_open(self):
        qr, quote = self.request_and_quote()
        Quote.objects.create(quote_request=qr, shop=self.shop, status=QuoteOfferStatus.REVISED, total=Decimal("1400"))
        self.api(self.buyer).post(f"/api/client/responses/{quote.id}/reject/", {"reason": "Too high"}, format="json")
        qr.refresh_from_db()
        self.assertEqual(qr.status, QuoteStatus.QUOTED)
