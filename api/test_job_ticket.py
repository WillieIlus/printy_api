"""Job Ticket: JT references + preserved QR aliases, one canonical job
resolver, exactly five customer stages, the role-safe ticket endpoint, and
the formalised manager-QC -> dispatch-authorisation -> physical-dispatch
audit chain.
"""

from decimal import Decimal

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from jobs import test_printer_stage_advance as stage_tests
from jobs.audit_services import (
    EVENT_DISPATCH_AUTHORIZED,
    EVENT_PHYSICAL_DISPATCH,
    EVENT_QC_APPROVED,
)
from jobs.canonical_job import canonical_managed_job_for_request
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.delivery_services import (
    _manager_dispatch_authorisation,
    mark_managed_job_delivered,
)
from jobs.models import JobAssignment, JobStatusEvent, ManagedJob, OrderEvent
from jobs.printer_workflow import (
    PrinterWorkflowError,
    approve_quality_check,
    build_printer_progress,
)
from jobs.ticket_projection import build_ticket
from payments.models import Payment
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import (
    JobTicketReferenceAlias,
    Quote,
    QuoteRequest,
    QuoteRequestMessage,
)
from quotes.ticket_references import (
    build_ticket_reference,
    canonical_reference_for,
    resolve_job_ticket_request,
)
from shops.models import Shop

User = get_user_model()

CUSTOMER_STAGE_KEYS = ["quote", "payment", "artwork", "production", "delivery"]


def _make_request(*, created_by=None, manager=None, shop=None, reference="", status=QuoteStatus.SUBMITTED):
    return QuoteRequest.objects.create(
        created_by=created_by,
        assigned_manager=manager,
        shop=shop,
        customer_name="Ticket Buyer",
        customer_phone="0712345678",
        status=status,
        request_reference=reference,
    )


class TicketReferenceResolutionTests(TestCase):
    def test_canonical_jt_derives_and_resolves(self):
        request = _make_request(reference="")
        reference = request.ticket_reference
        self.assertTrue(reference.startswith("JT-"), reference)
        self.assertTrue(reference.endswith(f"-{request.pk:04d}"), reference)
        self.assertEqual(request.ticket_id, reference)
        # The blank-create path persists the reference, not just the property.
        self.assertTrue(request.request_reference.startswith("JT-"))
        self.assertEqual(resolve_job_ticket_request(request.request_reference).pk, request.pk)
        resolved = resolve_job_ticket_request(reference)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.pk, request.pk)

    def test_legacy_qr_alias_resolves_to_same_ticket_case_insensitively(self):
        request = _make_request(reference="")
        request.request_reference = build_ticket_reference(request.pk, request.created_at)
        request.save(update_fields=["request_reference", "updated_at"])
        JobTicketReferenceAlias.objects.create(
            quote_request=request, reference="QR-20260101-9999"
        )
        for probe in ("QR-20260101-9999", "qr-20260101-9999", " QR-20260101-9999 "):
            resolved = resolve_job_ticket_request(probe)
            self.assertIsNotNone(resolved, probe)
            self.assertEqual(resolved.pk, request.pk)
        self.assertEqual(
            canonical_reference_for("QR-20260101-9999"), request.ticket_reference
        )
        self.assertEqual(request.legacy_references, ["QR-20260101-9999"])

    def test_stored_legacy_qr_still_resolves_before_migration(self):
        request = _make_request(reference="QR-20251224-0042")
        resolved = resolve_job_ticket_request("QR-20251224-0042")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.pk, request.pk)
        # Canonical presentation is already JT even while stored value is QR.
        self.assertTrue(request.ticket_reference.startswith("JT-"))

    def test_id_fallbacks_and_unknown_references(self):
        request = _make_request(reference="")
        self.assertEqual(resolve_job_ticket_request(f"QR-{request.pk}").pk, request.pk)
        self.assertEqual(resolve_job_ticket_request(f"JT-{request.pk}").pk, request.pk)
        self.assertEqual(resolve_job_ticket_request(str(request.pk)).pk, request.pk)
        job = ManagedJob.objects.create(
            title="Ticket reference job",
            source_quote_request=request,
            managed_reference="MJ-TICKET-REF-TEST",
        )
        self.assertEqual(resolve_job_ticket_request(job.managed_reference).pk, request.pk)
        self.assertIsNone(resolve_job_ticket_request(""))
        self.assertIsNone(resolve_job_ticket_request(None))
        self.assertIsNone(resolve_job_ticket_request("JT-999999"))
        self.assertIsNone(resolve_job_ticket_request("NOPE-1"))

    def test_migration_preserves_qr_alias_and_is_idempotent(self):
        import importlib

        migration = importlib.import_module(
            "quotes.migrations.0016_job_ticket_references"
        )
        request = _make_request(reference="QR-20251224-0042")
        blank = _make_request(reference="")

        migration.migrate_references_to_job_ticket(django_apps, None)

        request.refresh_from_db()
        blank.refresh_from_db()
        self.assertTrue(request.request_reference.startswith("JT-"))
        self.assertTrue(request.request_reference.endswith(f"-{request.pk:04d}"))
        self.assertTrue(blank.request_reference.startswith("JT-"))
        self.assertEqual(
            JobTicketReferenceAlias.objects.filter(
                quote_request=request, reference="QR-20251224-0042"
            ).count(),
            1,
        )
        self.assertEqual(resolve_job_ticket_request("QR-20251224-0042").pk, request.pk)
        self.assertEqual(resolve_job_ticket_request(request.request_reference).pk, request.pk)

        stored_after_first = request.request_reference
        migration.migrate_references_to_job_ticket(django_apps, None)
        request.refresh_from_db()
        self.assertEqual(request.request_reference, stored_after_first)
        self.assertEqual(
            JobTicketReferenceAlias.objects.filter(quote_request=request).count(), 1
        )

        migration.restore_legacy_references(django_apps, None)
        request.refresh_from_db()
        blank.refresh_from_db()
        self.assertEqual(request.request_reference, "QR-20251224-0042")
        self.assertEqual(blank.request_reference, "")
        self.assertEqual(JobTicketReferenceAlias.objects.count(), 0)

    def test_migration_halts_on_collision_without_rewriting(self):
        import importlib

        migration = importlib.import_module(
            "quotes.migrations.0016_job_ticket_references"
        )
        first = _make_request(reference="QR-DUPCOLLIDE")
        second = _make_request(reference="QR-DUPCOLLIDE")
        with self.assertRaises(RuntimeError):
            migration.migrate_references_to_job_ticket(django_apps, None)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.request_reference, "QR-DUPCOLLIDE")
        self.assertEqual(second.request_reference, "QR-DUPCOLLIDE")


class CanonicalJobResolutionTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(
            email="canon-buyer@example.com", password="pass", role=User.Role.CLIENT
        )
        self.manager = User.objects.create_user(
            email="canon-manager@example.com", password="pass", role=User.Role.PARTNER
        )
        self.shop = Shop.objects.create(
            owner=self.manager, name="Canon Shop", slug="canon-shop", is_active=True
        )
        self.request = _make_request(created_by=self.buyer, manager=self.manager)
        self.quote = Quote.objects.create(
            quote_request=self.request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            accepted_at=timezone.now(),
            total=Decimal("1800.00"),
        )

    def _job(self, **overrides):
        # managed_reference derives from the source ticket, so duplicate-job
        # fixtures (the anomaly under test) must pass an explicit one.
        import uuid

        defaults = dict(
            title="Canonical candidate",
            source_quote_request=self.request,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            managed_reference=f"MJ-CANON-{uuid.uuid4().hex[:8]}",
        )
        defaults.update(overrides)
        return ManagedJob.objects.create(**defaults)

    def test_paid_payment_job_wins_over_later_duplicate(self):
        paid_job = self._job(source_quote=self.quote)
        Payment.objects.create(
            quote=self.quote,
            payer=self.buyer,
            amount=Decimal("1800.00"),
            status=Payment.STATUS_PAID,
            confirmed_at=timezone.now(),
            managed_job=paid_job,
        )
        later_duplicate = self._job(source_quote=self.quote)
        self.assertEqual(
            canonical_managed_job_for_request(self.request).pk, paid_job.pk
        )
        self.assertNotEqual(later_duplicate.pk, paid_job.pk)

    def test_needs_review_payment_is_not_canonical_paid(self):
        review_job = self._job(source_quote=self.quote)
        Payment.objects.create(
            quote=self.quote,
            payer=self.buyer,
            amount=Decimal("1800.00"),
            status="needs_review",
            managed_job=review_job,
        )
        quote_job = self._job(source_quote=self.quote)
        # needs_review must not be treated as the canonical paid payment.
        self.assertEqual(
            canonical_managed_job_for_request(self.request).pk, quote_job.pk
        )

    def test_accepted_quote_fallback_and_latest_fallback(self):
        request_only = self._job()
        quote_job = self._job(source_quote=self.quote)
        self.assertEqual(
            canonical_managed_job_for_request(self.request).pk, quote_job.pk
        )

        other_request = _make_request(created_by=self.buyer, manager=self.manager)
        first = ManagedJob.objects.create(
            title="First",
            source_quote_request=other_request,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            managed_reference="MJ-CANON-FIRST",
        )
        second = ManagedJob.objects.create(
            title="Second",
            source_quote_request=other_request,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            managed_reference="MJ-CANON-SECOND",
        )
        self.assertEqual(
            canonical_managed_job_for_request(other_request).pk, second.pk
        )
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(request_only.title, "Canonical candidate")

    def test_no_jobs_returns_none_and_creates_nothing(self):
        empty_request = _make_request(created_by=self.buyer, manager=self.manager)
        self.assertIsNone(canonical_managed_job_for_request(empty_request))
        self.assertEqual(ManagedJob.objects.filter(source_quote_request=empty_request).count(), 0)


class CustomerFiveStageTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(
            email="stages-buyer@example.com", password="pass", role=User.Role.CLIENT
        )
        self.manager = User.objects.create_user(
            email="stages-manager@example.com", password="pass", role=User.Role.PARTNER
        )
        self.shop = Shop.objects.create(
            owner=self.manager, name="Stages Shop", slug="stages-shop", is_active=True
        )
        self.request = _make_request(created_by=self.buyer, manager=self.manager)
        self.quote = Quote.objects.create(
            quote_request=self.request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            accepted_at=timezone.now(),
            total=Decimal("900.00"),
        )

    def _ticket_for(self, job):
        return build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)

    def test_exactly_five_customer_stages_in_order(self):
        job = ManagedJob.objects.create(
            title="Stage shape",
            source_quote_request=self.request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            status=ManagedJobStatus.IN_PRODUCTION,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            accepted_at=timezone.now(),
        )
        ticket = self._ticket_for(job)
        self.assertEqual([s["key"] for s in ticket["stages"]], CUSTOMER_STAGE_KEYS)
        self.assertEqual(ticket["stage_count"], 5)
        self.assertIn(ticket["current_stage_key"], CUSTOMER_STAGE_KEYS)
        self.assertEqual(set(ticket["overlays"]), {"finishing", "qc"})

    def test_payment_done_before_artwork_truth_wins_over_position(self):
        job = ManagedJob.objects.create(
            title="Paid awaiting artwork",
            source_quote_request=self.request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            artwork_required=True,
            accepted_at=timezone.now(),
        )
        ticket = self._ticket_for(job)
        states = {s["key"]: s["state"] for s in ticket["stages"]}
        self.assertEqual(states["payment"], "done")
        self.assertEqual(states["artwork"], "current")
        self.assertEqual(states["production"], "upcoming")
        self.assertEqual(ticket["current_stage_key"], "artwork")

    def test_needs_review_is_not_payment_done(self):
        job = ManagedJob.objects.create(
            title="Under review",
            source_quote_request=self.request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            status=ManagedJobStatus.QUOTED,
            payment_status="needs_review",
            accepted_at=timezone.now(),
        )
        ticket = self._ticket_for(job)
        states = {s["key"]: s["state"] for s in ticket["stages"]}
        self.assertNotEqual(states["payment"], "done")

    def test_finishing_and_qc_roll_into_production_overlay(self):
        job = ManagedJob.objects.create(
            title="Ready",
            source_quote_request=self.request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            status=ManagedJobStatus.READY,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            artwork_required=False,
            accepted_at=timezone.now(),
        )
        ticket = self._ticket_for(job)
        states = {s["key"]: s["state"] for s in ticket["stages"]}
        self.assertIn(states["production"], {"done", "current"})
        self.assertIn(ticket["overlays"]["qc"]["state"], {"done", "current"})
        self.assertNotEqual(states["delivery"], "done")

    def test_completed_job_all_five_done(self):
        job = ManagedJob.objects.create(
            title="Done",
            source_quote_request=self.request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            status=ManagedJobStatus.COMPLETED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            accepted_at=timezone.now(),
        )
        ticket = self._ticket_for(job)
        self.assertTrue(all(s["state"] == "done" for s in ticket["stages"]))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class JobTicketEndpointTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="ticket-buyer@example.com", password="pass", role=User.Role.CLIENT, name="Ticket Buyer"
        )
        self.manager = User.objects.create_user(
            email="ticket-manager@example.com", password="pass", role=User.Role.PARTNER, name="Ticket Manager"
        )
        self.printer = User.objects.create_user(
            email="ticket-printer@example.com", password="pass", role=User.Role.PRODUCTION, name="Ticket Printer"
        )
        self.stranger = User.objects.create_user(
            email="ticket-stranger@example.com", password="pass", role=User.Role.CLIENT
        )
        self.shop = Shop.objects.create(
            owner=self.printer, name="Secret Shop XYZ", slug="secret-shop-xyz", is_active=True
        )
        self.request = _make_request(
            created_by=self.buyer, manager=self.manager, shop=self.shop
        )
        self.request.request_reference = build_ticket_reference(
            self.request.pk, self.request.created_at
        )
        self.request.save(update_fields=["request_reference", "updated_at"])
        self.ticket_reference = self.request.request_reference
        JobTicketReferenceAlias.objects.create(
            quote_request=self.request, reference="QR-20260101-4242"
        )

    def _get(self, reference, user=None):
        self.api.force_authenticate(user=user)
        return self.api.get(f"/api/tickets/{reference}/")

    def test_buyer_reads_own_ticket_by_jt_and_legacy_qr(self):
        response = self._get(self.ticket_reference, user=self.buyer)
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["ticket_reference"], self.ticket_reference)
        self.assertEqual(payload["ticket_id"], self.ticket_reference)
        self.assertEqual(payload["reference"], self.ticket_reference)
        self.assertEqual(payload["legacy_references"], ["QR-20260101-4242"])
        self.assertEqual(payload["viewer_role"], "buyer")
        self.assertIsNone(payload["job_id"])
        self.assertEqual(
            [s["key"] for s in payload["ticket"]["stages"]], CUSTOMER_STAGE_KEYS
        )
        self.assertEqual(payload["ticket"]["stage_count"], 5)

        by_qr = self._get("QR-20260101-4242", user=self.buyer)
        self.assertEqual(by_qr.status_code, 200, by_qr.content)
        self.assertEqual(by_qr.json()["quote_request_id"], payload["quote_request_id"])
        self.assertEqual(by_qr.json()["ticket_reference"], self.ticket_reference)

    def test_unknown_anonymous_and_stranger_are_refused(self):
        self.assertEqual(self._get("JT-999999", user=self.buyer).status_code, 404)
        # Account-backed tickets never fall back to anonymous contact access.
        self.assertEqual(self._get(self.ticket_reference, user=None).status_code, 404)
        self.assertEqual(self._get(self.ticket_reference, user=self.stranger).status_code, 403)
        # A public reference alone is not a credential for anyone else either.
        self.assertEqual(self._get("QR-20260101-4242", user=self.stranger).status_code, 403)

    def test_viewing_prejob_ticket_creates_no_managed_job(self):
        self.assertEqual(self._get(self.ticket_reference, user=self.buyer).status_code, 200)
        self.assertEqual(
            ManagedJob.objects.filter(source_quote_request=self.request).count(), 0
        )

    def _make_job(self, **overrides):
        quote = Quote.objects.create(
            quote_request=self.request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            accepted_at=timezone.now(),
            total=Decimal("1800.00"),
        )
        defaults = dict(
            title="Ticket endpoint job",
            source_quote_request=self.request,
            source_quote=quote,
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=self.buyer,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            accepted_at=timezone.now(),
        )
        defaults.update(overrides)
        return ManagedJob.objects.create(**defaults)

    def test_role_projections_do_not_leak_across_parties(self):
        self._make_job()
        buyer_response = self._get(self.ticket_reference, user=self.buyer)
        self.assertEqual(buyer_response.status_code, 200, buyer_response.content)
        self.assertNotIn("Secret Shop XYZ", buyer_response.content.decode())
        self.assertEqual(buyer_response.json()["viewer_role"], "buyer")

        manager_response = self._get(self.ticket_reference, user=self.manager)
        self.assertEqual(manager_response.status_code, 200, manager_response.content)
        self.assertEqual(manager_response.json()["viewer_role"], "manager")
        self.assertIn("Secret Shop XYZ", manager_response.content.decode())

        printer_response = self._get(self.ticket_reference, user=self.printer)
        self.assertEqual(printer_response.status_code, 200, printer_response.content)
        self.assertEqual(printer_response.json()["viewer_role"], "printer")
        self.assertNotIn("ticket-buyer@example.com", printer_response.content.decode())

    def test_thread_federates_pre_and_post_payment_with_audiences(self):
        job = self._make_job()
        QuoteRequestMessage.objects.create(
            quote_request=self.request,
            sender=self.buyer,
            recipient=self.manager,
            sender_role=QuoteRequestMessage.SenderRole.CLIENT,
            recipient_role=QuoteRequestMessage.RecipientRole.MANAGER,
            subject="Question",
            body="before payment question",
        )
        QuoteRequestMessage.objects.create(
            quote_request=self.request,
            quote=job.source_quote,
            managed_job=job,
            sender=self.manager,
            recipient=self.buyer,
            sender_role=QuoteRequestMessage.SenderRole.MANAGER,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            visibility=QuoteRequestMessage.JobVisibility.CLIENT_MANAGER,
            subject="Update",
            body="after payment update",
        )
        QuoteRequestMessage.objects.create(
            quote_request=self.request,
            quote=job.source_quote,
            managed_job=job,
            sender=self.manager,
            recipient=self.printer,
            sender_role=QuoteRequestMessage.SenderRole.MANAGER,
            recipient_role=QuoteRequestMessage.RecipientRole.PRINTER,
            visibility=QuoteRequestMessage.JobVisibility.MANAGER_PRINTER,
            subject="Printer note",
            body="printer only note",
        )

        buyer = self._get(self.ticket_reference, user=self.buyer).json()
        bodies = [item.get("body", "") for item in buyer["thread"]]
        self.assertIn("before payment question", bodies)
        self.assertIn("after payment update", bodies)
        self.assertNotIn("printer only note", bodies)
        self.assertLess(
            bodies.index("before payment question"), bodies.index("after payment update")
        )

        printer = self._get(self.ticket_reference, user=self.printer).json()
        printer_bodies = [item.get("body", "") for item in printer["thread"]]
        self.assertIn("printer only note", printer_bodies)
        self.assertNotIn("after payment update", printer_bodies)
        self.assertNotIn("before payment question", printer_bodies)

        manager = self._get(self.ticket_reference, user=self.manager).json()
        manager_bodies = [item.get("body", "") for item in manager["thread"]]
        self.assertIn("before payment question", manager_bodies)
        self.assertIn("after payment update", manager_bodies)
        self.assertIn("printer only note", manager_bodies)

    def test_handover_code_never_appears_in_ticket_payload(self):
        job = self._make_job(
            status=ManagedJobStatus.DELIVERED,
            handover_code="ZZ9SECRET",
        )
        for user in (self.buyer, self.manager, self.printer):
            response = self._get(self.ticket_reference, user=user)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertNotIn("ZZ9SECRET", response.content.decode())
        self.assertEqual(job.handover_code, "ZZ9SECRET")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class GuestJobTicketEndpointTests(TestCase):
    """Contact-verified guests must not be locked out of their own ticket."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="guest-ticket-manager@example.com",
            password="pass",
            role=User.Role.PARTNER,
            name="Guest Ticket Manager",
        )
        self.printer = User.objects.create_user(
            email="guest-ticket-printer@example.com",
            password="pass",
            role=User.Role.PRODUCTION,
            name="Guest Ticket Printer",
        )
        self.stranger = User.objects.create_user(
            email="guest-ticket-stranger@example.com",
            password="pass",
            role=User.Role.CLIENT,
        )
        self.shop = Shop.objects.create(
            owner=self.printer,
            name="Secret Guest Shop",
            slug="secret-guest-shop",
            is_active=True,
        )
        self.request = _make_request(
            created_by=None,
            manager=self.manager,
            shop=self.shop,
        )
        self.request.customer_email = "guest-buyer@example.com"
        self.request.customer_phone = "0712345678"
        self.request.request_reference = build_ticket_reference(
            self.request.pk, self.request.created_at
        )
        self.request.save(update_fields=["customer_email", "customer_phone", "request_reference", "updated_at"])
        self.ticket_reference = self.request.request_reference
        self.legacy_reference = "QR-20260102-4242"
        JobTicketReferenceAlias.objects.create(
            quote_request=self.request, reference=self.legacy_reference
        )

    def _get(self, reference=None, *, user=None, **params):
        self.api.force_authenticate(user=user)
        reference = reference or self.ticket_reference
        return self.api.get(f"/api/tickets/{reference}/", params)

    def test_guest_can_read_by_phone_email_and_preserved_reference(self):
        for params in (
            {"phone": "0712345678"},
            {"phone": "+254712345678"},
            {"email": "GUEST-BUYER@example.com"},
        ):
            with self.subTest(params=params):
                response = self._get(user=None, **params)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["viewer_role"], "buyer")
                self.assertEqual(response.json()["ticket_reference"], self.ticket_reference)
                self.assertNotIn(self.shop.name, response.content.decode())

        by_alias = self._get(self.legacy_reference, phone="0712345678")
        self.assertEqual(by_alias.status_code, 200, by_alias.content)
        self.assertEqual(by_alias.json()["quote_request_id"], self.request.pk)
        by_bare_id = self._get(str(self.request.pk), phone="0712345678")
        self.assertEqual(by_bare_id.status_code, 200, by_bare_id.content)

    def test_anonymous_failures_are_generic_and_do_not_probe_references(self):
        account_request = _make_request(created_by=self.manager)
        account_request.customer_phone = "0712345678"
        account_request.save(update_fields=["customer_phone", "updated_at"])
        probes = [
            self._get(),
            self._get(phone="0700000000"),
            self._get(email="wrong@example.com"),
            self._get("JT-999999", phone="0712345678"),
            self._get(account_request.ticket_reference, phone="0712345678"),
        ]
        for response in probes:
            self.assertEqual(response.status_code, 404, response.content)
            self.assertEqual(response.json(), {"detail": "Job ticket not found."})

    def test_authenticated_roles_and_stranger_403_are_preserved(self):
        manager = self._get(user=self.manager)
        self.assertEqual(manager.status_code, 200, manager.content)
        self.assertEqual(manager.json()["viewer_role"], "manager")

        printer = self._get(user=self.printer)
        self.assertEqual(printer.status_code, 200, printer.content)
        self.assertEqual(printer.json()["viewer_role"], "printer")

        # A contact in the query string must not turn an authenticated
        # stranger into the guest buyer.
        stranger = self._get(user=self.stranger, phone="0712345678")
        self.assertEqual(stranger.status_code, 403, stranger.content)

    def test_ticket_lookup_is_throttled(self):
        from django.conf import settings

        framework = dict(settings.REST_FRAMEWORK)
        rates = dict(framework.get("DEFAULT_THROTTLE_RATES") or {})
        rates.update(ticket_lookup_ip="1/min", ticket_lookup_reference="1/min")
        framework["DEFAULT_THROTTLE_RATES"] = rates
        with override_settings(REST_FRAMEWORK=framework):
            first = self._get(phone="0712345678")
            second = self._get("JT-999999", phone="0712345678")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 429, second.content)

    def test_guest_job_projection_is_safe_without_an_account_user(self):
        quote = Quote.objects.create(
            quote_request=self.request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            accepted_at=timezone.now(),
            total=Decimal("1800.00"),
        )
        job = ManagedJob.objects.create(
            title="Guest job",
            source_quote_request=self.request,
            source_quote=quote,
            client=None,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=None,
            status=ManagedJobStatus.DELIVERED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            accepted_at=timezone.now(),
            handover_code="GUESTSECRET",
        )
        QuoteRequestMessage.objects.create(
            quote_request=self.request,
            managed_job=job,
            sender=self.manager,
            recipient=None,
            sender_role=QuoteRequestMessage.SenderRole.MANAGER,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            visibility=QuoteRequestMessage.JobVisibility.CLIENT_MANAGER,
            body="Guest job update",
        )
        OrderEvent.objects.create(
            quote_request=self.request,
            managed_job=job,
            actor=self.manager,
            actor_role="manager",
            event_type=OrderEvent.QUOTE_SENT,
            payload={"note": "Guest timeline update"},
        )

        response = self._get(phone="0712345678")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["viewer_role"], "buyer")
        self.assertEqual(payload["job_id"], job.pk)
        self.assertIn("Guest job update", response.content.decode())
        self.assertIn("Guest timeline update", response.content.decode())
        self.assertNotIn(self.shop.name, response.content.decode())
        self.assertNotIn("GUESTSECRET", response.content.decode())


@override_settings(EMAIL_OUTBOX_SEND_ASYNC=False)
class DispatchAuthorityAuditTests(stage_tests.PrinterStageAdvanceTests):
    for _name in [name for name in dir(stage_tests.PrinterStageAdvanceTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def _finished(self):
        job = self._job()
        assignment = self._assignment(job)
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(10):
                self.assertEqual(self._post(assignment).status_code, 200)
        job.refresh_from_db()
        assignment = JobAssignment.objects.get(pk=assignment.pk)
        self.assertEqual(build_printer_progress(assignment)["current_stage"], "quality_check")
        return job, assignment

    def test_manager_qc_records_approval_and_dispatch_authorisation(self):
        job, _assignment = self._finished()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(approve_quality_check(job_id=job.id, actor=self.manager))
        qc_event = JobStatusEvent.objects.filter(
            managed_job=job, event_type=EVENT_QC_APPROVED
        ).first()
        self.assertIsNotNone(qc_event)
        self.assertEqual(qc_event.actor_id, self.manager.id)
        auth_event = JobStatusEvent.objects.filter(
            managed_job=job, event_type=EVENT_DISPATCH_AUTHORIZED
        ).first()
        self.assertIsNotNone(auth_event)
        self.assertEqual(auth_event.actor_id, self.manager.id)
        self.assertIsNone(auth_event.metadata.get("delegated_for_manager_id"))

    def test_printer_can_never_self_approve_qc_or_dispatch(self):
        job, _assignment = self._finished()
        with self.assertRaises(PrinterWorkflowError):
            approve_quality_check(job_id=job.id, actor=self.printer)
        self.assertFalse(
            JobStatusEvent.objects.filter(
                managed_job=job, event_type=EVENT_DISPATCH_AUTHORIZED
            ).exists()
        )

    def test_staff_cover_is_explicit_per_job_delegation(self):
        job, _assignment = self._finished()
        ops_cover = User.objects.create_user(
            email="qc-ops-cover@example.com", password="pass", is_staff=True
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(approve_quality_check(job_id=job.id, actor=ops_cover))
        auth_event = JobStatusEvent.objects.get(
            managed_job=job, event_type=EVENT_DISPATCH_AUTHORIZED
        )
        self.assertEqual(auth_event.actor_id, ops_cover.id)
        self.assertEqual(auth_event.metadata.get("delegated_for_manager_id"), self.manager.id)
        self.assertEqual(auth_event.metadata.get("delegation"), "ops_cover")

    def test_physical_dispatch_after_qc_is_separate_and_not_completion(self):
        job, _assignment = self._finished()
        with self.captureOnCommitCallbacks(execute=True):
            approve_quality_check(job_id=job.id, actor=self.manager)
        job.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            mark_managed_job_delivered(managed_job=job, actor=self.printer, handover_code="K7-4Q")
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.DELIVERED)
        self.assertNotEqual(job.status, ManagedJobStatus.COMPLETED)
        dispatch_event = JobStatusEvent.objects.filter(
            managed_job=job, event_type=EVENT_PHYSICAL_DISPATCH
        ).first()
        self.assertIsNotNone(dispatch_event)
        self.assertEqual(dispatch_event.actor_id, self.printer.id)
        self.assertIn(
            dispatch_event.metadata.get("authorisation_evidence"),
            {"manager_qc_ready", "manager_qc_passed"},
        )
        self.assertNotIn("K74Q", str(dispatch_event.metadata))

    def test_dispatch_without_manager_qc_is_rejected(self):
        job = self._job()
        assignment = self._assignment(job)
        ManagedJob.objects.filter(pk=job.pk).update(status=ManagedJobStatus.IN_PRODUCTION)
        job.refresh_from_db()
        authorised, evidence = _manager_dispatch_authorisation(job, assignment)
        self.assertFalse(authorised)
        self.assertEqual(evidence, "missing_manager_qc")
        with self.assertRaises(ValueError):
            mark_managed_job_delivered(managed_job=job, actor=self.printer)

    def test_job_without_manager_has_no_manager_gate(self):
        job = self._job()
        ManagedJob.objects.filter(pk=job.pk).update(broker=None)
        job.refresh_from_db()
        authorised, evidence = _manager_dispatch_authorisation(job, None)
        self.assertTrue(authorised)
        self.assertEqual(evidence, "no_manager_on_job")
