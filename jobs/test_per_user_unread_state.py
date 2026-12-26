"""Per-user unread state: NEW is about *this* viewer, never global.

Spec: an item is NEW for a user until that user views its latest meaningful
update. Evidence pinned here:

- a new quote is unread for the manager; the buyer opening it does not
  clear the manager's state (and vice versa);
- loading a list (or refreshing) never clears unread — only opening the
  detail does, and only for the viewer who opened it;
- a newer meaningful update (manager requests artwork changes, legacy
  job-file revision) makes the item unread again after it was read;
- duplicate event delivery neither duplicates the notification nor
  re-bumps a read item;
- background stage progress never bumps;
- an unauthorized open attempt changes nobody's state;
- the job card (manager/printer detail surface) marks only its viewer.
"""

from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from jobs.audit_services import record_job_status_event
from jobs.choices import JobFileType, ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import JobFile, ManagedJob
from notifications.fanout import emit_event
from notifications.models import Notification
from pricing.models import PlatformFeePolicy
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import ProductionOption, Quote, QuoteFinancialSplit, QuoteRequest
from shops.models import Shop


def _rows(payload):
    if isinstance(payload, list):
        return payload
    for key in ("results", "jobs", "quotes", "items"):
        if isinstance(payload.get(key), list):
            return payload[key]
    return []


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PerUserUnreadStateTestCase(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="unread-buyer@test.com", password="pass12345", role=User.Role.CLIENT, name="Unread Buyer"
        )
        self.other_buyer = User.objects.create_user(
            email="unread-other@test.com", password="pass12345", role=User.Role.CLIENT, name="Other Buyer"
        )
        self.manager = User.objects.create_user(
            email="unread-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
            name="Unread Manager",
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        profile.manager_verified = True
        profile.broker_profile_active = True
        profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        self.shop_owner = User.objects.create_user(
            email="unread-shop@test.com", password="pass12345", role=User.Role.PRODUCTION, name="Unread Shop"
        )
        self.shop = Shop.objects.create(owner=self.shop_owner, name="Unread Shop", slug="unread-shop", is_active=True)
        self.policy = PlatformFeePolicy.objects.create(
            name="Unread policy",
            printer_fee_rate=Decimal("0.0000"),
            broker_margin_fee_rate=Decimal("0.0000"),
            is_active=True,
        )
        self.quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Unread Buyer",
            customer_email=self.buyer.email,
            customer_phone="+254711222333",
            status=QuoteStatus.SUBMITTED,
        )
        po = ProductionOption.objects.create(
            quote_request=self.quote_request, shop=self.shop, production_cost=Decimal("1000.00"), created_by=self.manager
        )
        quote = Quote.objects.create(
            quote_request=self.quote_request,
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
            title="Unread job",
            source_quote_request=self.quote_request,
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

    # -- helpers ---------------------------------------------------------------

    def _as(self, user, role_header=None):
        self.api.force_authenticate(user=user)
        if role_header:
            self.api.credentials(HTTP_X_PRINTY_ACTIVE_ROLE=role_header)
        else:
            self.api.credentials()

    def _quote_unread(self, user, path):
        self._as(user)
        response = self.api.get(path)
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = next(r for r in _rows(response.json()) if r["id"] == self.quote_request.id)
        return row["unread"]

    def _manager_quote_unread(self):
        return self._quote_unread(self.manager, "/api/dashboard/partner/quotes/")

    def _buyer_quote_unread(self):
        return self._quote_unread(self.buyer, "/api/dashboard/client/quotes/")

    def _tracked_unread(self, user=None):
        self._as(user or self.buyer)
        response = self.api.get("/api/dashboard/client/tracked-jobs/?history=1")
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = next(r for r in _rows(response.json()) if r["id"] == self.job.id)
        return row["unread"]

    def _partner_job_unread(self):
        self._as(self.manager)
        response = self.api.get("/api/dashboard/partner/jobs/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        row = next(r for r in _rows(response.json()) if r["id"] == self.job.id)
        return row["unread"]

    def _upload_artwork(self):
        self._as(self.buyer)
        response = self.api.post(
            f"/api/managed-jobs/{self.job.id}/files/artwork/",
            {"file": SimpleUploadedFile("artwork.pdf", b"%PDF-fake-content", content_type="application/pdf")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()["id"]

    def _buyer_opens_job(self):
        self._as(self.buyer)
        response = self.api.get(f"/api/dashboard/client/tracked-jobs/{self.job.id}/")
        self.assertEqual(response.status_code, 200, response.content[:300])

    # -- tests -----------------------------------------------------------------

    def test_quote_unread_per_user_until_opened(self):
        # New quote: unread for the manager (and not yet viewed by the buyer).
        self.assertTrue(self._manager_quote_unread())
        # Listing/refreshing does not clear it.
        self.assertTrue(self._manager_quote_unread(), "list loads must not mark read")

        # Buyer opens the quote detail: buyer's state clears, manager's stays.
        self._as(self.buyer)
        response = self.api.get(f"/api/dashboard/client/quotes/{self.quote_request.id}/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertFalse(self._buyer_quote_unread())
        self.assertTrue(self._manager_quote_unread(), "another user's open must not clear mine")

        # Manager opens the quote detail: now the manager's state clears too.
        self._as(self.manager)
        response = self.api.get(f"/api/dashboard/partner/quotes/{self.quote_request.id}/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertFalse(self._manager_quote_unread())

    def test_job_unread_independent_between_buyer_and_manager(self):
        self._upload_artwork()  # fan-out bumps the manager
        self.assertTrue(self._partner_job_unread())

        self._buyer_opens_job()
        self.assertFalse(self._tracked_unread())
        self.assertTrue(self._partner_job_unread(), "buyer opening the job must not clear the manager")

        # Manager opens the partner detail: manager clears, buyer unaffected.
        self._as(self.manager)
        response = self.api.get(f"/api/dashboard/partner/jobs/{self.job.id}/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertFalse(self._partner_job_unread())
        self.assertFalse(self._tracked_unread())

    def test_meaningful_update_reunreads_after_read(self):
        self._upload_artwork()
        self._buyer_opens_job()
        self.assertFalse(self._tracked_unread())

        # Manager opens the job (their upload bump clears), then acts.
        self._as(self.manager)
        response = self.api.get(f"/api/dashboard/partner/jobs/{self.job.id}/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertFalse(self._partner_job_unread())
        response = self.api.post(
            f"/api/managed-jobs/{self.job.id}/artwork/workflow/",
            {"action": "manager_request_changes", "note": "Please export at 300dpi."},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])

        self.assertTrue(self._tracked_unread(), "a new meaningful update must become unread again")
        # The manager performed the action: their own state is not bumped.
        self.assertFalse(self._partner_job_unread())

    def test_duplicate_event_delivery_does_not_rebump(self):
        extra = {"file_id": 99, "cycle": "approved:99:test"}
        for _ in range(2):
            emit_event("artwork_approved", managed_job=self.job, actor=self.manager, extra=dict(extra))
        created = Notification.objects.filter(
            user=self.buyer, template_key="artwork_approved", managed_job=self.job
        )
        self.assertEqual(created.count(), 1, "duplicate delivery must not duplicate the notification")

        self._buyer_opens_job()
        self.assertFalse(self._tracked_unread())

        emit_event("artwork_approved", managed_job=self.job, actor=self.manager, extra=dict(extra))
        self.assertEqual(created.count(), 1)
        self.assertFalse(self._tracked_unread(), "duplicate delivery must not re-bump a read item")

    def test_unauthorized_open_does_not_mark_read(self):
        # Buyer has a fresh meaningful update (unread), then a stranger tries
        # to open the job: 404, and the owner's state is untouched.
        self._upload_artwork()
        self._as(self.manager)
        self.api.post(
            f"/api/managed-jobs/{self.job.id}/artwork/workflow/",
            {"action": "manager_request_changes", "note": "Fix the bleed."},
            format="json",
        )
        self.assertTrue(self._tracked_unread())

        self._as(self.other_buyer)
        response = self.api.get(f"/api/dashboard/client/tracked-jobs/{self.job.id}/")
        self.assertEqual(response.status_code, 404, response.content[:200])

        self.assertTrue(self._tracked_unread(), "a stranger's failed open must not clear the owner's NEW")

    def test_card_open_marks_only_the_viewer(self):
        self._upload_artwork()
        # Approve + dispatch so the shop owner has a real assignment
        # (dispatch fan-out bumps the printer).
        from jobs.artwork_workflow import manager_approve_artwork
        from jobs.services.dispatch import dispatch_job_to_shop

        manager_approve_artwork(managed_job=self.job, actor=self.manager)
        dispatch_job_to_shop(managed_job=self.job, dispatched_by=self.manager)

        # Printer: assignments list carries unread; opening the card clears
        # only the printer's state.
        self._as(self.shop_owner, role_header="production")
        response = self.api.get("/api/shop/assignments/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        rows = _rows(response.json())
        assignment_row = next((r for r in rows if r.get("managed_job") == self.job.id), None)
        self.assertIsNotNone(assignment_row, "dispatched job must appear in the printer's assignments")
        self.assertIn("unread", assignment_row)
        self.assertTrue(assignment_row["unread"], "fresh dispatch is NEW for the printer")

        card = self.api.get(f"/api/managed-jobs/{self.job.id}/card/")
        self.assertEqual(card.status_code, 200, card.content[:300])
        self.assertFalse(card.json().get("unread"), "card payload reports this viewer as read after opening")

        self._as(self.shop_owner, role_header="production")
        response = self.api.get("/api/shop/assignments/")
        row = next(r for r in _rows(response.json()) if r.get("managed_job") == self.job.id)
        self.assertFalse(row["unread"])

        # The buyer's state is independent: still unread (never opened the job,
        # and the manager's artwork-upload bump targeted the manager only --
        # the buyer has simply never viewed it).
        self.assertTrue(self._tracked_unread())

    def test_background_stage_event_does_not_bump(self):
        self._buyer_opens_job()
        self.assertFalse(self._tracked_unread())

        record_job_status_event(
            managed_job=self.job,
            event_type="stage_started",
            actor=self.shop_owner,
            summary="Production started.",
            metadata={"printer_stage": "printing", "printer_stage_label": "Printing"},
        )
        self.assertFalse(self._tracked_unread(), "routine progress must not create a false NEW")

    def test_legacy_job_file_revision_bumps_buyer(self):
        file_id = self._upload_artwork()
        self._buyer_opens_job()
        self.assertFalse(self._tracked_unread())

        # Legacy (non-fanout) path: job-file revision request by the manager.
        self._as(self.manager, role_header="partner")
        response = self.api.post(
            f"/api/job-files/{file_id}/request-revision/",
            {"note": "Client logo is low-res."},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertTrue(self._tracked_unread(), "legacy job-file events must also bump the buyer's NEW")
