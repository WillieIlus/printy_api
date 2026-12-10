"""Order handoff timeline: receipts, delivery/seen ticks and authorization."""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from jobs.artwork_workflow import (
    manager_approve_artwork,
    manager_mark_holds_artwork,
    manager_request_artwork_changes,
    record_artwork_uploaded,
)
from jobs.choices import (
    JobFileStatus,
    JobFileType,
    JobFileVisibility,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)
from jobs.delivery_services import mark_managed_job_delivered
from jobs.models import JobFile, ManagedJob, OrderEvent, OrderEventReceipt
from jobs.order_events import record_order_event
from pricing.models import PlatformFeePolicy
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import ProductionOption, Quote, QuoteFinancialSplit, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OrderTimelineTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="timeline-buyer@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Timeline Buyer",
        )
        self.outsider = User.objects.create_user(
            email="timeline-outsider@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Outsider",
        )
        self.manager = User.objects.create_user(
            email="timeline-manager@example.test",
            password="pass12345",
            role=User.Role.PARTNER,
            name="Timeline Manager",
        )
        self.printer = User.objects.create_user(
            email="timeline-printer@example.test",
            password="pass12345",
            role=User.Role.PRODUCTION,
            name="Timeline Printer",
        )
        self.shop = Shop.objects.create(
            owner=self.printer,
            name="Timeline Press",
            slug="timeline-press",
            is_active=True,
        )
        self.policy = PlatformFeePolicy.objects.create(
            name="Timeline policy",
            printer_fee_rate=Decimal("0.0000"),
            broker_margin_fee_rate=Decimal("0.0000"),
            is_active=True,
        )
        self.request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Timeline Buyer",
            customer_email=self.buyer.email,
            status=QuoteStatus.QUOTED,
        )
        production_option = ProductionOption.objects.create(
            quote_request=self.request,
            shop=self.shop,
            production_cost=Decimal("1000.00"),
            created_by=self.manager,
        )
        self.quote = Quote.objects.create(
            quote_request=self.request,
            shop=self.shop,
            production_option=production_option,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1500.00"),
        )
        QuoteFinancialSplit.objects.create(
            quote=self.quote,
            policy_used=self.policy,
            production_option=production_option,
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
            title="Timeline job",
            source_quote_request=self.request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=self.buyer,
            status=ManagedJobStatus.READY,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1500.00"),
            printy_fee=Decimal("0.00"),
            broker_payout=Decimal("500.00"),
        )

    def _quote_sent_event(self) -> OrderEvent:
        return record_order_event(
            event_type="quote_sent",
            actor=self.manager,
            actor_role="manager",
            quote_request=self.request,
            quote=self.quote,
            recipient_roles=("buyer",),
            payload={"total": "1500.00"},
        )

    def _get(self, path, user):
        self.api.force_authenticate(user=user)
        return self.api.get(path)

    def _post(self, path, user):
        self.api.force_authenticate(user=user)
        return self.api.post(path, {}, format="json")

    def test_receipt_walks_sent_delivered_and_seen(self):
        event = self._quote_sent_event()
        self.assertEqual(OrderEventReceipt.objects.filter(event=event).count(), 1)

        sender = self._get(f"/api/managed-jobs/{self.job.id}/timeline/", self.manager)
        self.assertEqual(sender.status_code, 200)
        payload = sender.json()["events"][0]
        self.assertEqual(payload["event_type"], "quote_sent")
        self.assertTrue(payload["is_sender"])
        self.assertTrue(payload["payload"]["actor_is_viewer"])
        self.assertEqual(payload["receipts"][0]["recipient_user_id"], self.buyer.id)
        self.assertIsNone(payload["receipts"][0]["delivered_at"])

        recipient = self._get(f"/api/managed-jobs/{self.job.id}/timeline/", self.buyer)
        self.assertEqual(recipient.status_code, 200)
        recipient_payload = recipient.json()["events"][0]
        self.assertFalse(recipient_payload["is_sender"])
        self.assertFalse(recipient_payload["payload"]["actor_is_viewer"])
        self.assertEqual(recipient_payload["receipts"], [])
        receipt = OrderEventReceipt.objects.get(event=event, recipient=self.buyer)
        self.assertIsNotNone(receipt.delivered_at)
        self.assertIsNone(receipt.seen_at)

        sender = self._get(f"/api/managed-jobs/{self.job.id}/timeline/", self.manager)
        self.assertIsNotNone(sender.json()["events"][0]["receipts"][0]["delivered_at"])
        self.assertIsNone(sender.json()["events"][0]["receipts"][0]["seen_at"])

        seen = self._post(f"/api/managed-jobs/{self.job.id}/timeline/mark-seen/", self.buyer)
        self.assertEqual(seen.status_code, 200)
        self.assertEqual(seen.json()["updated"], 1)
        receipt.refresh_from_db()
        first_seen = receipt.seen_at
        self.assertIsNotNone(first_seen)

        again = self._post(f"/api/managed-jobs/{self.job.id}/timeline/mark-seen/", self.buyer)
        self.assertEqual(again.json()["updated"], 0)
        receipt.refresh_from_db()
        self.assertEqual(receipt.seen_at, first_seen)

        sender = self._get(f"/api/managed-jobs/{self.job.id}/timeline/", self.manager)
        self.assertIsNotNone(sender.json()["events"][0]["receipts"][0]["seen_at"])

    def test_quote_request_timeline_is_visible_to_its_parties_only(self):
        self._quote_sent_event()

        buyer = self._get(f"/api/quote-requests/{self.request.id}/timeline/", self.buyer)
        self.assertEqual(buyer.status_code, 200)
        self.assertEqual(len(buyer.json()["events"]), 1)

        manager = self._get(f"/api/quote-requests/{self.request.id}/timeline/", self.manager)
        self.assertEqual(manager.status_code, 200)

        outsider = self._get(f"/api/quote-requests/{self.request.id}/timeline/", self.outsider)
        self.assertEqual(outsider.status_code, 403)

        admin = self._get(f"/api/managed-jobs/{self.job.id}/timeline/", self.outsider)
        self.assertEqual(admin.status_code, 403)
        self.assertEqual(
            self._post(f"/api/managed-jobs/{self.job.id}/timeline/mark-seen/", self.outsider).status_code,
            403,
        )

    def test_artwork_upload_notifies_the_manager_and_approval_notifies_the_buyer(self):
        record_artwork_uploaded(self.job, actor=self.buyer)
        uploaded = OrderEvent.objects.get(event_type="artwork_uploaded")
        self.assertTrue(
            OrderEventReceipt.objects.filter(event=uploaded, recipient=self.manager).exists()
        )
        self.assertFalse(
            OrderEventReceipt.objects.filter(event=uploaded, recipient=self.buyer).exists()
        )

        JobFile.objects.create(
            managed_job=self.job,
            uploaded_by=self.buyer,
            original_filename="cards.pdf",
            file_type=JobFileType.ARTWORK,
            visibility=JobFileVisibility.CLIENT,
            status=JobFileStatus.UPLOADED,
        )
        manager_approve_artwork(self.job, actor=self.manager)
        approved = OrderEvent.objects.get(event_type="artwork_approved")
        self.assertTrue(
            OrderEventReceipt.objects.filter(event=approved, recipient=self.buyer).exists()
        )

        manager_request_artwork_changes(self.job, actor=self.manager, reason="Bleed is short.")
        rejected = OrderEvent.objects.get(event_type="artwork_rejected")
        self.assertTrue(
            OrderEventReceipt.objects.filter(event=rejected, recipient=self.buyer).exists()
        )

    def test_manager_holds_claim_is_an_approval_for_the_buyer(self):
        manager_mark_holds_artwork(self.job, actor=self.manager, note="Originals are with us.")
        approved = OrderEvent.objects.get(event_type="artwork_approved")
        self.assertTrue(
            OrderEventReceipt.objects.filter(event=approved, recipient=self.buyer).exists()
        )
        self.assertEqual(approved.actor_role, "manager")

    def test_dispatch_writes_a_buyer_receipt(self):
        mark_managed_job_delivered(managed_job=self.job, actor=self.manager)
        dispatched = OrderEvent.objects.get(event_type="dispatched")
        self.assertTrue(
            OrderEventReceipt.objects.filter(event=dispatched, recipient=self.buyer).exists()
        )
