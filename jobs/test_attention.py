"""Computed attention contract: one owner/action/dot for every card role."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import uuid

from django.test import override_settings
from django.utils import timezone

from jobs.action_resolver import resolve_next_step
from jobs.attention import build_attention
from jobs.choices import (
    JobAssignmentStatus,
    JobFileStatus,
    JobFileType,
    JobFileVisibility,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)
from jobs.models import JobAssignment, JobFile, ManagedJob
from jobs.printer_workflow import build_printer_progress
from jobs.quote_next_step import resolve_quote_next_step
from jobs.test_stage1b_actions import Stage1BActionBase
from jobs.ticket_projection import build_ticket
from quotes.choices import CalculatorDraftStatus, QuoteOfferStatus, QuoteStatus
from quotes.models import (
    CalculatorDraft,
    ManagerCalculatorQuote,
    Quote,
    QuoteRequest,
    QuoteRequestAttachment,
)
from quotes.quote_projection import build_quote_card


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AttentionTests(Stage1BActionBase):
    def _job_attention(self, job, role):
        step = resolve_next_step(job, role)
        return step, build_attention(job, role, step)

    def _quote_attention(self, subject, role):
        if isinstance(subject, QuoteRequest):
            step = resolve_quote_next_step(quote_request=subject, viewer_role=role)
        elif isinstance(subject, Quote):
            step = resolve_quote_next_step(quote=subject, viewer_role=role)
        elif isinstance(subject, ManagerCalculatorQuote):
            step = resolve_quote_next_step(calculator_quote=subject, viewer_role=role)
        else:
            step = resolve_quote_next_step(calculator_draft=subject, viewer_role=role)
        return step, build_attention(subject, role, step)

    def _make_request(self, *, status=QuoteStatus.SUBMITTED, snapshot=None):
        return QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Hidden Full Client",
            customer_email="hidden-client@example.test",
            customer_phone="0700000000",
            status=status,
            request_snapshot=snapshot or {},
        )

    def _make_quote(self, request_row, status=QuoteOfferStatus.SENT, **kwargs):
        values = {
            "quote_request": request_row,
            "shop": self.shop,
            "created_by": self.manager,
            "status": status,
            "total": Decimal("1500.00"),
            "sent_at": timezone.now(),
        }
        values.update(kwargs)
        return Quote.objects.create(**values)

    def _make_paid_job(self, request_row, status=ManagedJobStatus.PAYMENT_CONFIRMED):
        return ManagedJob.objects.create(
            managed_reference=f"MJ-ATTN-{ManagedJob.objects.count() + 1}",
            title="Attention job",
            source_quote_request=request_row,
            client=self.buyer,
            created_by=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            status=status,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1500.00"),
            payment_confirmed_at=timezone.now(),
            due_date=timezone.now() + timedelta(hours=80),
            workflow_metadata={
                "artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}
            },
        )

    # --- quote state/role matrix -----------------------------------------
    def test_quote_state_role_attention_matrix(self):
        cases = [
            ("draft_request", "buyer", True, "continue_quote"),
            ("draft_request", "manager", False, None),
            ("submitted_request", "buyer", False, None),
            ("submitted_request", "manager", True, "prepare_quote"),
            ("submitted_request", "printer", False, None),
            ("viewed_request", "manager", True, "prepare_quote"),
            ("awaiting_shop_request", "manager", True, "prepare_quote"),
            ("sent_quote", "buyer", True, "review_quote"),
            ("sent_quote", "manager", False, None),
            ("revised_quote", "buyer", True, "review_quote"),
            ("modified_quote", "buyer", True, "review_quote"),
            ("accepted_quote", "buyer", True, "pay_quote"),
            ("accepted_quote", "manager", False, None),
            ("closed_accepted_quote", "buyer", True, "pay_quote"),
            ("rejected_quote", "buyer", False, None),
            ("rejected_quote", "manager", False, None),
            ("declined_quote", "buyer", False, None),
            ("expired_quote", "manager", False, None),
            ("closed_request", "buyer", False, None),
            ("cancelled_request", "manager", False, None),
            ("rejected_request", "buyer", False, None),
            ("expired_request", "manager", False, None),
        ]
        for state, role, expected_needs, expected_code in cases:
            with self.subTest(state=state, role=role):
                snapshot = {}
                if state == "draft_request":
                    qr = self._make_request(status=QuoteStatus.DRAFT)
                elif state in {"submitted_request", "viewed_request", "awaiting_shop_request"}:
                    status = {
                        "submitted_request": QuoteStatus.SUBMITTED,
                        "viewed_request": QuoteStatus.VIEWED,
                        "awaiting_shop_request": QuoteStatus.AWAITING_SHOP_ACTION,
                    }[state]
                    qr = self._make_request(status=status)
                elif state in {"closed_request", "cancelled_request", "rejected_request", "expired_request"}:
                    status = {
                        "closed_request": QuoteStatus.CLOSED,
                        "cancelled_request": QuoteStatus.CANCELLED,
                        "rejected_request": QuoteStatus.REJECTED,
                        "expired_request": QuoteStatus.EXPIRED,
                    }[state]
                    qr = self._make_request(status=status)
                else:
                    quote_status = {
                        "sent_quote": QuoteOfferStatus.SENT,
                        "revised_quote": QuoteOfferStatus.REVISED,
                        "modified_quote": QuoteOfferStatus.MODIFIED,
                        "accepted_quote": QuoteOfferStatus.ACCEPTED,
                        "closed_accepted_quote": QuoteOfferStatus.ACCEPTED,
                        "rejected_quote": QuoteOfferStatus.REJECTED,
                        "declined_quote": QuoteOfferStatus.DECLINED,
                        "expired_quote": QuoteOfferStatus.EXPIRED,
                    }[state]
                    req_status = (
                        QuoteStatus.CLOSED
                        if state == "closed_accepted_quote"
                        else QuoteStatus.QUOTED
                    )
                    qr = self._make_request(status=req_status)
                    self._make_quote(qr, quote_status)
                _, attention = self._quote_attention(qr, role)
                self.assertEqual(attention["needs_you"], expected_needs)
                self.assertEqual(attention["primary_code"], expected_code)
        # paid-with-job is terminal for every role
        qr = self._make_request(status=QuoteStatus.CLOSED)
        self._make_quote(qr, QuoteOfferStatus.ACCEPTED)
        self._make_paid_job(qr)
        for role in ("buyer", "manager", "printer"):
            with self.subTest(state="paid_with_job", role=role):
                _, attention = self._quote_attention(qr, role)
                self.assertFalse(attention["needs_you"])
                self.assertEqual(attention["reasons"], [])

    def test_calculator_quote_and_draft_attention_matrix(self):
        cases = [
            (ManagerCalculatorQuote.Status.DRAFT, "manager", True, "send_quote"),
            (ManagerCalculatorQuote.Status.DRAFT, "buyer", False, None),
            (ManagerCalculatorQuote.Status.SENT, "buyer", True, "review_quote"),
            (ManagerCalculatorQuote.Status.VIEWED, "manager", False, None),
            (ManagerCalculatorQuote.Status.ACCEPTED, "buyer", True, "pay_quote"),
            (ManagerCalculatorQuote.Status.PAID, "buyer", False, None),
            (ManagerCalculatorQuote.Status.EXPIRED, "manager", False, None),
            (ManagerCalculatorQuote.Status.SUPERSEDED, "buyer", False, None),
            (ManagerCalculatorQuote.Status.VOIDED, "manager", False, None),
        ]
        for status, role, expected_needs, expected_code in cases:
            with self.subTest(status=status, role=role):
                record = ManagerCalculatorQuote.objects.create(
                    manager=self.manager,
                    client_name="Calc Client",
                    status=status,
                    token_hash=uuid.uuid4().hex,
                )
                _, attention = self._quote_attention(record, role)
                self.assertEqual(attention["needs_you"], expected_needs)
                self.assertEqual(attention["primary_code"], expected_code)
        draft = CalculatorDraft.objects.create(
            user=self.buyer,
            title="Saved draft",
            status=CalculatorDraftStatus.DRAFT,
            calculator_inputs_snapshot={"product_type": "flyer"},
            pricing_snapshot={"total": "900.00"},
        )
        step, attention = self._quote_attention(draft, "buyer")
        self.assertEqual(step["next_action"]["key"], "continue_quote")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "continue_quote")
        self.assertEqual(attention["reasons"][0]["target"], f"/app/buyer/orders/{draft.id}")
        archived = CalculatorDraft.objects.create(
            user=self.buyer,
            title="Old draft",
            status=CalculatorDraftStatus.ARCHIVED,
            calculator_inputs_snapshot={"product_type": "flyer"},
            pricing_snapshot={},
        )
        _, attention = self._quote_attention(archived, "buyer")
        self.assertFalse(attention["needs_you"])

    # --- job state/role matrix -------------------------------------------
    def test_job_state_role_attention_matrix(self):
        artwork_accepted = {
            "artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}
        }
        cases = [
            ("draft", "buyer", True, "accept_quote", {"artwork_workflow": {}}),
            ("draft", "manager", False, None, {"artwork_workflow": {}}),
            ("payment_no_art", "buyer", True, "upload_artwork", {"artwork_workflow": {"source": "buyer_upload", "claim_state": "none"}}),
            ("payment_no_art", "manager", False, None, {"artwork_workflow": {"source": "buyer_upload", "claim_state": "none"}}),
            ("payment_art_claim", "manager", True, "review_artwork_claim", {"artwork_workflow": {"source": "manager_holds", "claim_state": "claimed"}}),
            ("payment_art_claim", "buyer", False, None, {"artwork_workflow": {"source": "manager_holds", "claim_state": "claimed"}}),
            ("payment_dispatch", "manager", True, "dispatch_job", artwork_accepted),
            ("payment_dispatch", "buyer", False, None, artwork_accepted),
            ("ready", "manager", True, "coordinate_delivery", artwork_accepted),
            ("ready", "printer", False, None, artwork_accepted),
            ("delivered", "buyer", True, "confirm_delivery", artwork_accepted),
            ("completed", "buyer", False, None, artwork_accepted),
            ("cancelled", "manager", False, None, artwork_accepted),
            ("disputed", "printer", False, None, artwork_accepted),
        ]
        for state, role, expected_needs, expected_code, metadata in cases:
            with self.subTest(state=state, role=role):
                status = {
                    "draft": ManagedJobStatus.DRAFT,
                    "payment_no_art": ManagedJobStatus.PAYMENT_CONFIRMED,
                    "payment_art_claim": ManagedJobStatus.PAYMENT_CONFIRMED,
                    "payment_dispatch": ManagedJobStatus.PAYMENT_CONFIRMED,
                    "ready": ManagedJobStatus.READY,
                    "delivered": ManagedJobStatus.DELIVERED,
                    "completed": ManagedJobStatus.COMPLETED,
                    "cancelled": ManagedJobStatus.CANCELLED,
                    "disputed": ManagedJobStatus.DISPUTED,
                }[state]
                job = self.make_job(status=status, metadata=metadata)
                if state == "ready":
                    self.make_assignment(job, status=JobAssignmentStatus.READY)
                if state == "disputed":
                    job.exception_status = "dispute_open"
                    job.save(update_fields=["exception_status"])
                _, attention = self._job_attention(job, role)
                self.assertEqual(attention["needs_you"], expected_needs)
                self.assertEqual(attention["primary_code"], expected_code)

    def test_manager_artwork_review_and_changes_requested_ownership(self):
        job = self.make_job(
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            metadata={"artwork_workflow": {"source": "buyer_upload", "review_state": "pending"}},
        )
        JobFile.objects.create(
            managed_job=job,
            file_type=JobFileType.ARTWORK,
            visibility=JobFileVisibility.CLIENT,
            status=JobFileStatus.UPLOADED,
            original_filename="art.pdf",
            uploaded_by=self.buyer,
        )
        step, attention = self._job_attention(job, "manager")
        self.assertEqual(step["owner_role"], "manager")
        self.assertEqual(step["next_action"]["key"], "review_artwork")
        self.assertTrue(step["is_mine"])
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "review_artwork")
        self.assertEqual(attention["reasons"][0]["target"], f"/app/manager/jobs/{job.id}")
        buyer_step, buyer_attention = self._job_attention(job, "buyer")
        self.assertEqual(buyer_step["owner_role"], "manager")
        self.assertFalse(buyer_attention["needs_you"])

        # A changes-requested file returns the step to the buyer for replace.
        job.workflow_metadata = {
            "artwork_workflow": {
                "source": "buyer_upload",
                "review_state": "changes_requested",
                "review_file_id": job.job_files.first().id,
            }
        }
        job.save(update_fields=["workflow_metadata", "updated_at"])
        step, attention = self._job_attention(job, "buyer")
        self.assertEqual(step["owner_role"], "buyer")
        self.assertEqual(step["next_action"]["key"], "upload_artwork")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "upload_artwork")

    def test_manager_artwork_claim_owner_and_attention(self):
        job = self.make_job(
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "claimed"}},
        )
        step, attention = self._job_attention(job, "manager")
        self.assertEqual(step["owner_role"], "manager")
        self.assertEqual(step["next_action"]["key"], "none")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "review_artwork_claim")
        self.assertEqual(attention["reasons"][0]["label"], "Accept or decline the artwork claim")
        _, buyer_attention = self._job_attention(job, "buyer")
        self.assertFalse(buyer_attention["needs_you"])

    def test_printer_in_progress_code_and_label_come_from_printer_workflow(self):
        job = self.make_job(status=ManagedJobStatus.IN_PRODUCTION)
        assignment = self.make_assignment(job, status=JobAssignmentStatus.IN_PRODUCTION)
        self.complete_printer_stage(job, "artwork_check", "completed", "Artwork check")
        step, attention = self._job_attention(job, "printer")
        self.assertEqual(step["next_action"]["key"], "start_printing")
        self.assertEqual(step["next_action"]["label"], "Start printing")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "start_printing")

        self.complete_printer_stage(job, "printing", "started", "Printing")
        progress = build_printer_progress(assignment)
        self.assertEqual(progress["next_action"]["label"], "Printing done")
        step, attention = self._job_attention(job, "printer")
        self.assertEqual(step["next_action"]["key"], "advance_production")
        self.assertEqual(step["next_action"]["label"], "Printing done")
        self.assertEqual(attention["primary_code"], "advance_production")

    def test_printer_ready_for_dispatch_attention_is_mark_dispatched(self):
        job, assignment = self.make_qc_job()
        self.complete_printer_stage(job, "quality_check", "completed", "Quality check")
        progress = build_printer_progress(assignment)
        self.assertEqual(progress["next_action"]["stage_key"], "ready_for_dispatch")
        step, attention = self._job_attention(job, "printer")
        self.assertEqual(step["next_action"]["key"], "mark_dispatched")
        self.assertEqual(step["next_action"]["label"], "Mark dispatched")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "mark_dispatched")
        self.assertEqual(attention["reasons"][0]["target"], f"/app/printer/jobs/{assignment.id}")

    def test_printer_acknowledge_artwork_and_proof_upload_details(self):
        job = self.make_job(
            status=ManagedJobStatus.IN_PRODUCTION,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
        )
        assignment = self.make_assignment(job, status=JobAssignmentStatus.IN_PRODUCTION)
        step, attention = self._job_attention(job, "printer")
        self.assertTrue(attention["needs_you"])
        codes = [reason["code"] for reason in attention["reasons"]]
        self.assertIn("acknowledge_artwork", codes)
        self.assertIn("upload_proof", codes)
        self.assertEqual(attention["primary_code"], "advance_production")
        self.assertEqual(attention["reasons"][0]["target"], f"/app/printer/jobs/{assignment.id}")
        proof = JobFile.objects.create(
            managed_job=job,
            assignment=assignment,
            file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REJECTED,
            original_filename="proof.pdf",
            uploaded_by=self.printer,
        )
        self.assertIsNotNone(proof.id)
        _, attention = self._job_attention(job, "printer")
        codes = [reason["code"] for reason in attention["reasons"]]
        self.assertIn("upload_proof", codes)
        labels = [reason["label"] for reason in attention["reasons"] if reason["code"] == "upload_proof"]
        self.assertIn("Upload a new proof", labels)

    def test_manager_and_buyer_proof_review_details(self):
        job = self.make_job(
            status=ManagedJobStatus.IN_PRODUCTION,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
        )
        assignment = self.make_assignment(job, status=JobAssignmentStatus.IN_PRODUCTION)
        proof = JobFile.objects.create(
            managed_job=job,
            assignment=assignment,
            file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REVIEW,
            original_filename="proof.pdf",
            uploaded_by=self.printer,
        )
        _, manager_attention = self._job_attention(job, "manager")
        self.assertTrue(manager_attention["needs_you"])
        self.assertEqual(manager_attention["primary_code"], "review_proof")
        _, buyer_attention = self._job_attention(job, "buyer")
        self.assertFalse(buyer_attention["needs_you"])

        proof.status = JobFileStatus.MANAGER_APPROVED
        proof.save(update_fields=["status", "updated_at"])
        _, buyer_attention = self._job_attention(job, "buyer")
        self.assertTrue(buyer_attention["needs_you"])
        self.assertEqual(buyer_attention["primary_code"], "approve_proof")
        _, manager_attention = self._job_attention(job, "manager")
        self.assertFalse(manager_attention["needs_you"])

    def test_buyer_price_and_date_confirmation_reasons(self):
        qr = self._make_request(status=QuoteStatus.QUOTED)
        quote = self._make_quote(qr, QuoteOfferStatus.SENT)
        qr.price_updated = True
        qr.price_updated_old_total = Decimal("1400.00")
        qr.price_updated_new_total = Decimal("1550.00")
        qr.date_updated = True
        qr.date_updated_old = timezone.now()
        qr.date_updated_new = timezone.now() + timedelta(days=1)
        qr.save(
            update_fields=[
                "price_updated", "price_updated_old_total", "price_updated_new_total",
                "date_updated", "date_updated_old", "date_updated_new", "updated_at",
            ]
        )
        step, attention = self._quote_attention(qr, "buyer")
        self.assertEqual(step["next_action"]["key"], "review_quote")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "review_quote")
        codes = [reason["code"] for reason in attention["reasons"]]
        self.assertIn("confirm_price", codes)
        self.assertIn("confirm_date", codes)
        self.assertTrue(all(r["target"] == f"/app/buyer/orders/{qr.id}?type=request" for r in attention["reasons"]))

    def test_request_level_artwork_review_and_claim_reasons(self):
        qr = self._make_request(status=QuoteStatus.QUOTED)
        self._make_quote(qr, QuoteOfferStatus.SENT)
        QuoteRequestAttachment.objects.create(
            quote_request=qr,
            file="quote_requests/art.pdf",
            name="art.pdf",
        )
        _, manager_attention = self._quote_attention(qr, "manager")
        self.assertTrue(manager_attention["needs_you"])
        self.assertEqual(manager_attention["primary_code"], "request_artwork_review")
        self.assertEqual(
            manager_attention["reasons"][0]["target"], f"/app/manager/quotes/{qr.id}"
        )
        _, buyer_attention = self._quote_attention(qr, "buyer")
        # Manager owns the pending artwork review; buyer has no extra dot here.
        self.assertEqual(buyer_attention["primary_code"], "review_quote")
        self.assertNotIn("upload_artwork", [r["code"] for r in buyer_attention["reasons"]])

        claim_qr = self._make_request(
            status=QuoteStatus.QUOTED,
            snapshot={"artwork_claim": {"state": "with_manager"}},
        )
        self._make_quote(claim_qr, QuoteOfferStatus.SENT)
        _, manager_attention = self._quote_attention(claim_qr, "manager")
        self.assertTrue(manager_attention["needs_you"])
        self.assertEqual(manager_attention["primary_code"], "review_artwork_claim")
        self.assertEqual(
            manager_attention["reasons"][0]["label"],
            "Accept or decline the artwork claim",
        )

    def test_timing_legacy_stage_owner_and_next_action_never_drive_attention(self):
        job = self.make_job(
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            metadata={"artwork_workflow": {"source": "buyer_upload", "claim_state": "none"}},
        )
        # Legacy timing-derived stage owner deliberately disagrees with the resolver.
        ManagedJob.objects.filter(pk=job.pk).update(
            stage_owner="manager",
            current_stage="artwork_approval",
        )
        job.refresh_from_db()
        step, attention = self._job_attention(job, "buyer")
        self.assertEqual(step["next_action"]["key"], "upload_artwork")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "upload_artwork")
        _, manager_attention = self._job_attention(job, "manager")
        self.assertFalse(manager_attention["needs_you"])

    def test_overdue_alone_never_dots(self):
        job = self.make_job(
            status=ManagedJobStatus.ASSIGNED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
            due_date=timezone.now() - timedelta(days=2),
        )
        assignment = self.make_assignment(job, status=JobAssignmentStatus.PENDING)
        step, attention = self._job_attention(job, "manager")
        self.assertFalse(step["is_mine"])
        self.assertFalse(attention["needs_you"])
        self.assertEqual(attention["primary_code"], None)
        # Printer owns the action; overdue isn't what makes the dot true.
        pstep, pattention = self._job_attention(job, "printer")
        self.assertTrue(pstep["is_mine"])
        self.assertEqual(pattention["primary_code"], "accept_job")
        self.assertEqual(pattention["reasons"][0]["target"], f"/app/printer/jobs/{assignment.id}")

    def test_terminal_job_never_dots_even_with_open_detail_reasons(self):
        job = self.make_job(
            status=ManagedJobStatus.COMPLETED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "claimed"}},
        )
        self.make_assignment(job, status=JobAssignmentStatus.COMPLETED)
        JobFile.objects.create(
            managed_job=job,
            file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REVIEW,
            original_filename="proof.pdf",
            uploaded_by=self.printer,
        )
        for role in ("buyer", "manager", "printer"):
            with self.subTest(role=role):
                _, attention = self._job_attention(job, role)
                self.assertFalse(attention["needs_you"])
                self.assertEqual(attention["reasons"], [])
                self.assertIsNone(attention["primary_code"])

    # --- unified quote ticket/card owner/actions ------------------------
    def test_quote_ticket_owner_and_action_match_next_step_every_state(self):
        states = [
            (QuoteStatus.DRAFT, None),
            (QuoteStatus.SUBMITTED, None),
            (QuoteStatus.VIEWED, None),
            (QuoteStatus.AWAITING_SHOP_ACTION, None),
            (QuoteStatus.QUOTED, QuoteOfferStatus.SENT),
            (QuoteStatus.QUOTED, QuoteOfferStatus.REVISED),
            (QuoteStatus.QUOTED, QuoteOfferStatus.MODIFIED),
            (QuoteStatus.ACCEPTED, QuoteOfferStatus.ACCEPTED),
            (QuoteStatus.QUOTED, QuoteOfferStatus.REJECTED),
            (QuoteStatus.QUOTED, QuoteOfferStatus.DECLINED),
            (QuoteStatus.QUOTED, QuoteOfferStatus.EXPIRED),
            (QuoteStatus.CLOSED, None),
            (QuoteStatus.CANCELLED, None),
            (QuoteStatus.REJECTED, None),
            (QuoteStatus.EXPIRED, None),
        ]
        for req_status, quote_status in states:
            with self.subTest(req_status=req_status, quote_status=quote_status):
                qr = self._make_request(status=req_status)
                if quote_status is not None:
                    self._make_quote(qr, quote_status)
                for role in ("buyer", "manager", "printer", "admin"):
                    step = resolve_quote_next_step(quote_request=qr, viewer_role=role)
                    ticket = build_ticket(qr, viewer_role=role)
                    self.assertEqual(ticket["owner"]["role"], step["owner_role"])
                    self.assertEqual(ticket["next_action"]["code"], step["next_action"]["key"])
                    self.assertEqual(ticket["attention"]["needs_you"], build_attention(qr, role, step)["needs_you"])

    def test_quote_request_with_paid_job_ticket_is_terminal_quote_owner(self):
        qr = self._make_request(status=QuoteStatus.CLOSED)
        self._make_quote(qr, QuoteOfferStatus.ACCEPTED)
        self._make_paid_job(qr)
        for role in ("buyer", "manager", "printer"):
            step = resolve_quote_next_step(quote_request=qr, viewer_role=role)
            ticket = build_ticket(qr, viewer_role=role)
            self.assertEqual(step["owner_role"], "none")
            self.assertEqual(ticket["owner"]["role"], "none")
            self.assertEqual(ticket["next_action"]["code"], "none")
            self.assertFalse(ticket["attention"]["needs_you"])

    def test_quote_card_action_matches_single_resolver(self):
        qr = self._make_request(status=QuoteStatus.QUOTED)
        quote = self._make_quote(qr, QuoteOfferStatus.SENT)
        for viewer_role in ("buyer", "manager", "printer", "admin"):
            with self.subTest(viewer_role=viewer_role):
                step = resolve_quote_next_step(quote=quote, viewer_role=viewer_role)
                item = build_quote_card(quote, viewer_role=viewer_role)["quotes"][0]
                self.assertEqual(item["next_action"]["code"], step["next_action"]["key"])
                self.assertEqual(item["next_action"]["actor"], step["owner_role"])
                self.assertEqual(item["next_step"]["owner_role"], step["owner_role"])
                self.assertEqual(item["attention"], build_attention(quote, viewer_role, step))

    # --- role-scoped privacy and target routes ---------------------------
    def test_attention_labels_targets_never_leak_cross_role_identity(self):
        job = self.make_job(
            status=ManagedJobStatus.IN_PRODUCTION,
            title="Secret job",
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
        )
        assignment = self.make_assignment(job, status=JobAssignmentStatus.IN_PRODUCTION)
        JobFile.objects.create(
            managed_job=job,
            assignment=assignment,
            file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REVIEW,
            original_filename="hidden-client-name-proof.pdf",
            uploaded_by=self.printer,
        )
        job.client_total = Decimal("987654.00")
        job.save(update_fields=["client_total", "updated_at"])
        buyer_att = self._job_attention(job, "buyer")[1]
        manager_att = self._job_attention(job, "manager")[1]
        printer_att = self._job_attention(job, "printer")[1]
        buyer_blob = str(buyer_att).lower()
        manager_blob = str(manager_att).lower()
        printer_blob = str(printer_att).lower()
        # Buyer never sees shop identity.
        self.assertNotIn(self.shop.name.lower(), buyer_blob)
        # Printer never sees client identity or totals.
        self.assertNotIn("hidden full client", printer_blob)
        self.assertNotIn("hidden-client@example.test", printer_blob)
        self.assertNotIn("987654", printer_blob)
        # Manager never sees client contact even in attention reasons.
        self.assertNotIn("hidden-client@example.test", manager_blob)
        self.assertNotIn("0700000000", manager_blob)
        # Every target is the viewer's own detail route.
        self.assertTrue(all(r["target"].startswith(f"/app/manager/jobs/{job.id}") for r in manager_att["reasons"]))
        self.assertTrue(all(r["target"].startswith("/app/buyer/orders/") for r in buyer_att["reasons"]))
        self.assertTrue(all(r["target"].startswith(f"/app/printer/jobs/{assignment.id}") for r in printer_att["reasons"]))

    def test_calculator_draft_target_falls_back_to_manager_calculator_fold(self):
        record = ManagerCalculatorQuote.objects.create(
            manager=self.manager,
            client_name="Calc Client",
            status=ManagerCalculatorQuote.Status.DRAFT,
            token_hash=uuid.uuid4().hex,
        )
        step, attention = self._quote_attention(record, "manager")
        self.assertEqual(step["next_action"]["target"], "/app/manager#manager-calculator")
        self.assertTrue(attention["needs_you"])
        self.assertEqual(attention["primary_code"], "send_quote")
        self.assertEqual(attention["reasons"][0]["target"], "/app/manager#manager-calculator")

    # --- endpoint attachment and counts ----------------------------------
    def test_attention_attached_to_list_card_and_assignment_endpoints(self):
        job = self.make_job(
            status=ManagedJobStatus.IN_PRODUCTION,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
        )
        assignment = self.make_assignment(job, status=JobAssignmentStatus.IN_PRODUCTION)
        qr = self._make_request(status=QuoteStatus.SUBMITTED)

        self.api.force_authenticate(self.buyer)
        buyer_jobs = self.api.get("/api/dashboard/client/jobs/")
        self.assertEqual(buyer_jobs.status_code, 200, buyer_jobs.content)
        row = next(r for r in buyer_jobs.json()["results"] if r["id"] == job.id)
        self.assertIn("attention", row)
        buyer_quotes = self.api.get("/api/calculator/buyer-quotes/")
        self.assertEqual(buyer_quotes.status_code, 200, buyer_quotes.content)
        quote_row = next(r for r in buyer_quotes.json() if r.get("quote_request", {}).get("id") == qr.id)
        self.assertIn("attention", quote_row)

        self.api.force_authenticate(self.manager)
        partner_quotes = self.api.get("/api/dashboard/partner/quotes/")
        self.assertEqual(partner_quotes.status_code, 200, partner_quotes.content)
        qrow = next(r for r in partner_quotes.json()["results"] if r["id"] == qr.id)
        self.assertTrue(qrow["attention"]["needs_you"])
        self.assertEqual(qrow["attention"]["primary_code"], "prepare_quote")
        partner_jobs = self.api.get("/api/dashboard/partner/jobs/")
        self.assertEqual(partner_jobs.status_code, 200, partner_jobs.content)
        jrow = next(r for r in partner_jobs.json()["results"] if r["id"] == job.id)
        self.assertIn("attention", jrow)
        calculator = ManagerCalculatorQuote.objects.create(
            manager=self.manager,
            client_name="Calc Client",
            status=ManagerCalculatorQuote.Status.DRAFT,
            token_hash=uuid.uuid4().hex,
        )
        calc_rows = self.api.get("/api/manager-quotes/")
        self.assertEqual(calc_rows.status_code, 200, calc_rows.content)
        calc_row = next(r for r in calc_rows.json()["results"] if r["id"] == calculator.id)
        self.assertEqual(calc_row["attention"]["primary_code"], "send_quote")

        self.api.force_authenticate(self.printer)
        shop_rows = self.api.get("/api/shop/assignments/")
        self.assertEqual(shop_rows.status_code, 200, shop_rows.content)
        arow = next(r for r in shop_rows.json() if r["id"] == assignment.id)
        self.assertIn("attention", arow)
        self.assertTrue(arow["next_step"]["is_mine"])
        self.assertEqual(arow["attention"]["primary_code"], arow["next_step"]["next_action"]["key"])

        card = self.api.get(
            f"/api/managed-jobs/{job.id}/card/",
            HTTP_X_PRINTY_ACTIVE_ROLE="production",
        )
        self.assertEqual(card.status_code, 200, card.content)
        card_item = card.json()["jobs"][0]
        self.assertIn("attention", card_item)
        self.assertIn("attention", card_item["ticket"])

    def test_me_attention_counts_match_card_dots_for_each_role(self):
        job = self.make_job(
            status=ManagedJobStatus.ASSIGNED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
        )
        self.make_assignment(job, status=JobAssignmentStatus.PENDING)
        qr = self._make_request(status=QuoteStatus.SUBMITTED)

        # Buyer: own submitted request waits on manager, assigned job waits on printer -> 0.
        self.api.force_authenticate(self.buyer)
        response = self.api.get("/api/me/attention/", HTTP_X_PRINTY_ACTIVE_ROLE="client")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"total": 0, "jobs": 0, "quotes": 0})

        # Manager: submitted request needs prepare_quote; job waits on printer -> 1 quote.
        self.api.force_authenticate(self.manager)
        response = self.api.get("/api/me/attention/", HTTP_X_PRINTY_ACTIVE_ROLE="partner")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"total": 1, "jobs": 0, "quotes": 1})

        # Printer: pending assignment needs accept_job -> 1 job.
        self.api.force_authenticate(self.printer)
        response = self.api.get("/api/me/attention/", HTTP_X_PRINTY_ACTIVE_ROLE="production")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"total": 1, "jobs": 1, "quotes": 0})

        # Buyer with an actionable quote + job gets both categories.
        paid_job = self.make_job(
            status=ManagedJobStatus.DELIVERED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}},
        )
        self.make_assignment(paid_job, status=JobAssignmentStatus.READY)
        accepted_qr = self._make_request(status=QuoteStatus.QUOTED)
        self._make_quote(accepted_qr, QuoteOfferStatus.ACCEPTED)
        self.api.force_authenticate(self.buyer)
        response = self.api.get("/api/me/attention/", HTTP_X_PRINTY_ACTIVE_ROLE="client")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"total": 2, "jobs": 1, "quotes": 1})

        # Invalid / unheld active role is rejected like the card endpoints.
        denied = self.api.get("/api/me/attention/", HTTP_X_PRINTY_ACTIVE_ROLE="production")
        self.assertEqual(denied.status_code, 403)

    def test_attention_counts_are_bounded_not_per_row(self):
        for index in range(5):
            qr = self._make_request(status=QuoteStatus.SUBMITTED)
            qr.request_reference = f"QR-ATTN-{index}"
            qr.save(update_fields=["request_reference", "updated_at"])
            self._make_paid_job(qr, status=ManagedJobStatus.DELIVERED)
        self.api.force_authenticate(self.manager)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            response = self.api.get("/api/me/attention/", HTTP_X_PRINTY_ACTIVE_ROLE="partner")
        self.assertEqual(response.status_code, 200, response.content)
        # Constant query count (not one batch per fresh row) for the same shape.
        self.assertLess(len(ctx.captured_queries), 30)
