"""Admin desk read endpoints: list, search, filter, pagination, detail, permissions."""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from jobs.choices import (
    JobAssignmentStatus,
    ManagedJobExceptionStatus,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)
from jobs.models import JobAssignment, ManagedJob, ManagedJobPayout
from payments.models import Payment
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteItem, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AdminDeskEndpointsTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.admin = User.objects.create_user(
            email="desk-admin@example.com",
            password="pass",
            name="Desk Admin",
            role=User.Role.SUPER_ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.buyer = User.objects.create_user(
            email="desk-buyer@example.com",
            password="pass",
            name="Desk Buyer",
            role=User.Role.CLIENT,
        )
        self.manager = User.objects.create_user(
            email="desk-manager@example.com",
            password="pass",
            name="Desk Manager",
            role=User.Role.PARTNER,
        )
        self.printer = User.objects.create_user(
            email="desk-printer@example.com",
            password="pass",
            name="Desk Printer",
            role=User.Role.PRODUCTION,
        )
        UserProfile.objects.create(user=self.manager, manager_verified=True, broker_profile_active=True)
        self.shop = Shop.objects.create(
            owner=self.printer,
            name="Desk Press",
            slug="desk-press",
            is_active=True,
            is_public=True,
            city="Nairobi",
        )
        self.quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            customer_name="Desk Buyer",
            customer_email="desk-buyer@example.com",
            customer_phone="0700000001",
            assigned_manager=self.manager,
            shop=self.shop,
            status=QuoteStatus.QUOTED,
            request_reference="QR-DESK-1",
        )
        self.item = QuoteItem.objects.create(
            quote_request=self.quote_request,
            title="Business cards",
            quantity=500,
            line_total=Decimal("2500.00"),
        )
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("2500.00"),
            sent_at=timezone.now(),
            quote_reference="Q-DESK-1",
        )
        self.item.quote = self.quote
        self.item.save(update_fields=["quote"])
        self.job = ManagedJob.objects.create(
            managed_reference="MJ-DESK-1",
            title="Desk job",
            source_quote_request=self.quote_request,
            source_quote=self.quote,
            client=self.buyer,
            created_by=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            status=ManagedJobStatus.IN_PRODUCTION,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("2500.00"),
            broker_payout=Decimal("300.00"),
            printy_fee=Decimal("200.00"),
            payment_confirmed_at=timezone.now(),
            dispute_open=True,
            exception_status=ManagedJobExceptionStatus.DISPUTE_OPEN,
            disputed_at=timezone.now(),
        )
        self.assignment = JobAssignment.objects.create(
            managed_job=self.job,
            assigned_shop=self.shop,
            status=JobAssignmentStatus.ACCEPTED,
            shop_payout=Decimal("2000.00"),
        )
        self.payment = Payment.objects.create(
            quote=self.quote,
            managed_job=self.job,
            payer=self.buyer,
            amount=Decimal("2500.00"),
            status=Payment.STATUS_PAID,
            method=Payment.METHOD_MPESA,
            account_reference="PAY-DESK-1",
            mpesa_receipt_number="RCPT123",
            confirmed_at=timezone.now(),
        )
        self.payout = ManagedJobPayout.objects.create(
            managed_job=self.job,
            assignment=self.assignment,
            recipient=self.printer,
            recipient_role=ManagedJobPayout.RECIPIENT_ROLE_SHOP,
            amount=Decimal("2000.00"),
            status=ManagedJobPayout.STATUS_FAILED,
            failure_reason="Daraja down",
        )

    def as_admin(self):
        self.api.force_authenticate(self.admin)
        return self.api

    def test_non_admin_refused_on_new_admin_endpoints(self):
        paths = [
            "/api/admin/users/",
            "/api/admin/shops/",
            "/api/admin/quote-requests/",
            "/api/admin/quotes/",
            "/api/admin/jobs/",
            "/api/admin/payments/",
        ]
        for user in (self.buyer, self.manager, self.printer):
            self.api.force_authenticate(user)
            for path in paths:
                with self.subTest(user=user.email, path=path):
                    self.assertEqual(self.api.get(path).status_code, 403)

    def test_users_list_search_pagination_and_detail(self):
        api = self.as_admin()
        response = api.get("/api/admin/users/", {"page": 1, "page_size": 2})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], 4)
        self.assertEqual(body["total_pages"], 2)
        self.assertEqual(len(body["results"]), 2)
        search = api.get("/api/admin/users/", {"search": "desk-buyer"})
        self.assertEqual(search.json()["count"], 1)
        self.assertEqual(search.json()["results"][0]["email"], "desk-buyer@example.com")
        detail = api.get(f"/api/admin/users/{self.manager.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        data = detail.json()
        self.assertEqual(data["managed_jobs"][0]["id"], self.job.id)
        self.assertEqual(data["quotes"][0]["id"], self.quote.id)
        self.assertEqual(data["can_toggle_broker_active"], True)
        self.assertEqual(api.get("/api/admin/users/999999/").status_code, 404)

    def test_shops_list_filter_and_detail(self):
        api = self.as_admin()
        listing = api.get("/api/admin/shops/", {"search": "desk press"})
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.json()["count"], 1)
        self.assertEqual(listing.json()["results"][0]["owner_email"], "desk-printer@example.com")
        pending = api.get("/api/admin/shops/", {"status": "pending"})
        self.assertEqual(pending.json()["count"], 1)
        detail = api.get(f"/api/admin/shops/{self.shop.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["owner"]["email"], "desk-printer@example.com")
        self.assertEqual(detail.json()["managed_jobs"][0]["id"], self.job.id)

    def test_quote_requests_quotes_jobs_payments_list_and_detail(self):
        api = self.as_admin()
        qr_list = api.get("/api/admin/quote-requests/", {"search": "Business cards"})
        self.assertEqual(qr_list.status_code, 200, qr_list.content)
        self.assertEqual(qr_list.json()["count"], 1)
        qr_detail = api.get(f"/api/admin/quote-requests/{self.quote_request.id}/")
        self.assertEqual(qr_detail.status_code, 200, qr_detail.content)
        self.assertEqual(qr_detail.json()["items"][0]["title"], "Business cards")
        self.assertEqual(qr_detail.json()["quotes"][0]["reference"], "Q-DESK-1")

        quote_list = api.get("/api/admin/quotes/", {"search": "Q-DESK-1"})
        self.assertEqual(quote_list.status_code, 200, quote_list.content)
        self.assertEqual(quote_list.json()["count"], 1)
        quote_detail = api.get(f"/api/admin/quotes/{self.quote.id}/")
        self.assertEqual(quote_detail.status_code, 200, quote_detail.content)
        self.assertEqual(quote_detail.json()["managed_jobs"][0]["id"], self.job.id)

        jobs_active = api.get("/api/admin/jobs/", {"status": "active"})
        self.assertEqual(jobs_active.status_code, 200, jobs_active.content)
        self.assertEqual(jobs_active.json()["count"], 1)
        jobs_completed = api.get("/api/admin/jobs/", {"status": "completed"})
        self.assertEqual(jobs_completed.json()["count"], 0)
        job_detail = api.get(f"/api/admin/jobs/{self.job.id}/")
        self.assertEqual(job_detail.status_code, 200, job_detail.content)
        job_data = job_detail.json()
        self.assertEqual(job_data["reference"], "MJ-DESK-1")
        self.assertIn("card", job_data)
        self.assertEqual(job_data["money_summary"]["job_id"], self.job.id)

        pay_list = api.get("/api/admin/payments/", {"status": "paid", "search": "RCPT123"})
        self.assertEqual(pay_list.status_code, 200, pay_list.content)
        self.assertEqual(pay_list.json()["count"], 1)
        pay_detail = api.get(f"/api/admin/payments/{self.payment.id}/")
        self.assertEqual(pay_detail.status_code, 200, pay_detail.content)
        self.assertEqual(pay_detail.json()["managed_job"]["id"], self.job.id)

    def test_ops_details_payout_dispute_verification(self):
        api = self.as_admin()
        payouts = api.get("/api/admin/payouts/", {"status": "failed", "page": 1, "page_size": 10})
        self.assertEqual(payouts.status_code, 200, payouts.content)
        self.assertEqual(payouts.json()["count"], 1)
        self.assertEqual(payouts.json()["results"][0]["recipient_email"], "desk-printer@example.com")
        payout_detail = api.get(f"/api/admin/payouts/{self.payout.id}/")
        self.assertEqual(payout_detail.status_code, 200, payout_detail.content)
        self.assertEqual(payout_detail.json()["job"]["id"], self.job.id)
        self.assertEqual(payout_detail.json()["recipient"]["email"], "desk-printer@example.com")

        disputes = api.get("/api/admin/disputes/", {"search": "MJ-DESK-1"})
        self.assertEqual(disputes.status_code, 200, disputes.content)
        self.assertEqual(disputes.json()["count"], 1)
        dispute_detail = api.get(f"/api/admin/disputes/{self.job.id}/")
        self.assertEqual(dispute_detail.status_code, 200, dispute_detail.content)
        self.assertEqual(dispute_detail.json()["job_id"], self.job.id)

        manager_detail = api.get(f"/api/admin/verifications/managers/{self.manager.id}/")
        self.assertEqual(manager_detail.status_code, 200, manager_detail.content)
        self.assertEqual(manager_detail.json()["email"], "desk-manager@example.com")
        printer_detail = api.get(f"/api/admin/verifications/printers/{self.shop.id}/")
        self.assertEqual(printer_detail.status_code, 200, printer_detail.content)
        self.assertEqual(printer_detail.json()["id"], self.shop.id)
        self.assertEqual(api.get("/api/admin/verifications/managers/999999/").status_code, 404)
