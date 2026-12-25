"""1.3 notification fan-out, deep links and /me/changes polling tests."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from jobs.assignment_services import (
    accept_assignment,
    mark_assignment_in_production,
    mark_assignment_ready,
    reject_assignment,
    report_assignment_issue,
)
from jobs.artwork_workflow import (
    claim_artwork_with_manager,
    manager_accept_artwork_claim,
    manager_approve_artwork,
    manager_decline_artwork_claim,
    manager_mark_holds_artwork,
    manager_request_artwork_changes,
    record_artwork_uploaded,
)
from jobs.choices import (
    JobAssignmentStatus,
    JobFileStatus,
    JobFileType,
    JobFileVisibility,
    ManagedJobExceptionStatus,
    ManagedJobStatus,
)
from jobs.delivery_services import confirm_managed_job_completed, mark_managed_job_delivered
from jobs.file_services import create_job_file
from jobs.models import JobAssignment, JobFile, ManagedJob
from notifications.fanout import emit_event, resolve_actions
from notifications.models import Notification
from notifications.rendering import render_notification, resolve_target_url
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FanoutBase(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="fan-buyer@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Secret Full Buyer",
            phone="0700111222",
        )
        self.manager = User.objects.create_user(
            email="fan-manager@example.test",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Fan Manager",
        )
        self.printer = User.objects.create_user(
            email="fan-printer@example.test",
            password="pass12345",
            role=User.Role.PRODUCTION,
            name="Fan Printer",
        )
        self.other = User.objects.create_user(
            email="fan-other@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Unrelated User",
        )
        self.shop = Shop.objects.create(
            owner=self.printer,
            name="Secret Print Shop",
            slug="fan-secret-shop",
            is_active=True,
        )

    def make_job(self, *, status=ManagedJobStatus.PAYMENT_CONFIRMED, metadata=None, **kwargs):
        values = {
            "managed_reference": f"MJ-FAN-{ManagedJob.objects.count() + 1}",
            "title": "Secret Client Business Cards",
            "client": self.buyer,
            "broker": self.manager,
            "assigned_shop": self.shop,
            "created_by": self.buyer,
            "status": status,
            "payment_status": "confirmed",
            "client_total": Decimal("987654.00"),
            "payment_confirmed_at": timezone.now(),
            "due_date": timezone.now() + timedelta(hours=80),
            "workflow_metadata": metadata
            if metadata is not None
            else {
                "artwork_workflow": {"source": "buyer_upload", "claim_state": "none"}
            },
        }
        values.update(kwargs)
        return ManagedJob.objects.create(**values)

    def make_assignment(self, job, status=JobAssignmentStatus.IN_PRODUCTION):
        return JobAssignment.objects.create(
            managed_job=job,
            assigned_shop=self.shop,
            status=status,
        )

    def make_artwork_file(self, job):
        return JobFile.objects.create(
            managed_job=job,
            file_type=JobFileType.ARTWORK,
            visibility=JobFileVisibility.CLIENT,
            status=JobFileStatus.UPLOADED,
            original_filename="client-secret-artwork.pdf",
            uploaded_by=self.buyer,
        )

    def make_request(self, *, status=QuoteStatus.SUBMITTED, snapshot=None):
        return QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Secret Full Buyer",
            customer_email=self.buyer.email,
            customer_phone="0700111222",
            status=status,
            request_snapshot=snapshot or {},
            request_reference=f"QR-FAN-{QuoteRequest.objects.count() + 1}",
        )

    def make_quote(self, request_row, status=QuoteOfferStatus.SENT):
        return Quote.objects.create(
            quote_request=request_row,
            shop=self.shop,
            created_by=self.manager,
            status=status,
            total=Decimal("1500.00"),
            sent_at=timezone.now(),
        )

    def structured(self, **filters):
        return Notification.objects.filter(role__isnull=False, **filters)

    def emit(self, event_key, *, job=None, request=None, actor=None, extra=None):
        with self.captureOnCommitCallbacks(execute=True):
            emit_event(
                event_key,
                managed_job=job,
                quote_request=request,
                actor=actor if actor is not None else self.other,
                extra=extra,
            )


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EventMatrixTests(FanoutBase):
    def _assert_event(self, event_key, *, job=None, request=None, actor=None,
                      expected_roles, expected_actions=None, extra=None):
        expected_actions = expected_actions or {}
        self.emit(event_key, job=job, request=request, actor=actor, extra=extra)
        rows = list(self.structured(template_key=event_key))
        self.assertEqual({row.role for row in rows}, set(expected_roles), event_key)
        by_role = {row.role: row for row in rows}
        for role in expected_roles:
            row = by_role[role]
            self.assertEqual(row.action_key, expected_actions.get(role, ""), f"{event_key}:{role}")
            if expected_actions.get(role):
                self.assertEqual(row.priority, Notification.PRIORITY_ACTION_REQUIRED)
            else:
                self.assertEqual(row.priority, Notification.PRIORITY_INFORMATIONAL)
            self.assertNotEqual(row.user_id, getattr(actor, "id", None))
            target = resolve_target_url(row)
            self.assertTrue(target and target.startswith("/app/"), (event_key, role, target))
            rendered = render_notification(row, user=row.user)
            self.assertTrue(rendered["title"])
            self.assertTrue(rendered["body"])
        return rows

    def test_every_event_matrix_row_has_right_recipients_role_action_and_deep_link(self):
        accepted = {"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}}
        # payment confirmed -> manager, buyer (buyer action: upload artwork)
        job = self.make_job()
        self._assert_event(
            "payment_confirmed", job=job,
            expected_roles={"manager", "buyer"},
            expected_actions={"buyer": "upload_artwork"},
        )
        # buyer uploads artwork -> manager review
        job = self.make_job(
            metadata={"artwork_workflow": {"source": "buyer_upload", "review_state": "pending"}}
        )
        self.make_artwork_file(job)
        self._assert_event(
            "artwork_uploaded", job=job, expected_roles={"manager"},
            expected_actions={"manager": "review_artwork"},
        )
        # buyer claims manager holds artwork -> manager claim action
        job = self.make_job(
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "claimed"}}
        )
        self._assert_event(
            "artwork_claim_created", job=job, expected_roles={"manager"},
            expected_actions={"manager": "review_artwork_claim"},
        )
        # artwork approved -> buyer
        job = self.make_job(metadata=accepted)
        self._assert_event("artwork_approved", job=job, expected_roles={"buyer"})
        # changes requested -> buyer action
        job = self.make_job(
            metadata={"artwork_workflow": {"source": "buyer_upload", "review_state": "changes_requested"}}
        )
        self.make_artwork_file(job)
        self._assert_event(
            "artwork_changes_requested", job=job, expected_roles={"buyer"},
            expected_actions={"buyer": "upload_artwork"},
        )
        # dispatch/reassign -> printer accept action
        job = self.make_job(status=ManagedJobStatus.ASSIGNED, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.PENDING)
        self._assert_event(
            "job_dispatched", job=job, actor=self.manager,
            expected_roles={"printer"}, expected_actions={"printer": "accept_job"},
        )
        # printer accepts -> manager, buyer
        job = self.make_job(status=ManagedJobStatus.ASSIGNED, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.ACCEPTED)
        self._assert_event(
            "printer_accepted", job=job, actor=self.printer,
            expected_roles={"manager", "buyer"},
        )
        # printer rejects -> manager reassign action, never buyer
        job = self.make_job(
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            metadata=accepted,
            assigned_shop=None,
            assignment_status="reassignment_required",
        )
        self._assert_event(
            "printer_rejected", job=job, actor=self.printer,
            expected_roles={"manager"}, expected_actions={"manager": "reassign_job"},
        )
        # printing started -> manager, buyer
        job = self.make_job(status=ManagedJobStatus.IN_PRODUCTION, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.IN_PRODUCTION)
        self._assert_event(
            "printing_started", job=job, actor=self.printer,
            expected_roles={"manager", "buyer"},
        )
        # proof uploaded -> manager review proof action
        job = self.make_job(status=ManagedJobStatus.IN_PRODUCTION, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.IN_PRODUCTION)
        JobFile.objects.create(
            managed_job=job, file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REVIEW,
            original_filename="secret-proof.pdf", uploaded_by=self.printer,
        )
        self._assert_event(
            "proof_uploaded", job=job, actor=self.printer,
            expected_roles={"manager"}, expected_actions={"manager": "review_proof"},
        )
        # QC passed by the manager -> printer
        job = self.make_job(status=ManagedJobStatus.READY, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.READY)
        self._assert_event("qc_passed", job=job, actor=self.manager, expected_roles={"printer"})
        # ready -> manager coordinate delivery action, buyer informational
        job = self.make_job(status=ManagedJobStatus.READY, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.READY)
        self._assert_event(
            "ready", job=job, actor=self.printer, expected_roles={"manager", "buyer"},
            expected_actions={"manager": "coordinate_delivery"},
        )
        # issue reported -> manager
        job = self.make_job(status=ManagedJobStatus.IN_PRODUCTION, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.IN_PRODUCTION)
        self._assert_event("issue_reported", job=job, actor=self.printer, expected_roles={"manager"})
        # delivered -> buyer confirm receipt action, manager informational
        job = self.make_job(status=ManagedJobStatus.DELIVERED, metadata=accepted)
        self.make_assignment(job, JobAssignmentStatus.READY)
        self._assert_event(
            "delivered", job=job, actor=self.printer, expected_roles={"buyer", "manager"},
            expected_actions={"buyer": "confirm_delivery"},
        )
        # completed / cancelled / disputed -> all involved, informational
        for event_key, status in (
            ("completed", ManagedJobStatus.COMPLETED),
            ("cancelled", ManagedJobStatus.CANCELLED),
            ("disputed", ManagedJobStatus.DISPUTED),
        ):
            job = self.make_job(status=status, metadata=accepted)
            self.make_assignment(job, JobAssignmentStatus.COMPLETED)
            self._assert_event(event_key, job=job, actor=self.other,
                               expected_roles={"manager", "printer", "buyer"})

        # quote request submitted -> manager prepare quote action
        request = self.make_request()
        self._assert_event(
            "quote_request_submitted", request=request,
            expected_roles={"manager"}, expected_actions={"manager": "prepare_quote"},
        )
        # quote sent / revised / price / date updated -> buyer review/confirm action
        for event_key, extra_fields, expected_action in (
            ("quote_sent", {}, "review_quote"),
            ("quote_revised", {}, "review_quote"),
            ("quote_price_updated", {"price_updated": True}, "confirm_price"),
            ("quote_date_updated", {"date_updated": True}, "confirm_date"),
        ):
            request = self.make_request(status=QuoteStatus.QUOTED)
            self.make_quote(request, QuoteOfferStatus.SENT)
            for field, value in extra_fields.items():
                setattr(request, field, value)
            if extra_fields:
                request.save(update_fields=[*extra_fields, "updated_at"])
            self._assert_event(
                event_key, request=request, expected_roles={"buyer"},
                expected_actions={"buyer": expected_action},
                extra={"cycle": event_key},
            )
        # quote accepted / paid -> manager
        request = self.make_request(status=QuoteStatus.CLOSED)
        self.make_quote(request, QuoteOfferStatus.ACCEPTED)
        self._assert_event("quote_accepted", request=request, expected_roles={"manager"})
        request = self.make_request(status=QuoteStatus.CLOSED)
        self.make_quote(request, QuoteOfferStatus.ACCEPTED)
        self.make_job(source_quote_request=request)
        self._assert_event("quote_paid", request=request, expected_roles={"manager"})
        # declined / expired / cancelled -> manager + buyer
        for event_key, status in (
            ("quote_declined", QuoteStatus.REJECTED),
            ("quote_expired", QuoteStatus.EXPIRED),
            ("quote_request_cancelled", QuoteStatus.CANCELLED),
        ):
            request = self.make_request(status=status)
            self._assert_event(event_key, request=request,
                               expected_roles={"manager", "buyer"})

    def test_no_actor_self_notify(self):
        job = self.make_job()
        self._assert_event(
            "payment_confirmed", job=job, actor=self.buyer,
            expected_roles={"manager"},
        )
        request = self.make_request()
        self._assert_event(
            "quote_request_submitted", request=request, actor=self.manager,
            expected_roles=set(),
        )

    def test_idempotency_and_legitimate_cycle(self):
        job = self.make_job()
        self.emit("payment_confirmed", job=job)
        first = self.structured(template_key="payment_confirmed")
        self.assertEqual(first.count(), 2)
        self.emit("payment_confirmed", job=job)
        self.assertEqual(first.count(), 2)
        # A legitimate new cycle (same event/object after state changes) notifies again.
        self.emit("payment_confirmed", job=job, extra={"cycle": "cycle-2"})
        self.assertEqual(first.count(), 4)
        key_values = set(first.values_list("idempotency_key", flat=True))
        self.assertTrue(any(":cycle-2" in key for key in key_values))

    def test_fanout_failure_never_breaks_underlying_action(self):
        job = self.make_job(status=ManagedJobStatus.READY)
        self.make_assignment(job, JobAssignmentStatus.READY)
        with mock.patch("notifications.fanout.notify", side_effect=RuntimeError("boom")):
            with self.captureOnCommitCallbacks(execute=True):
                mark_managed_job_delivered(managed_job=job, actor=self.printer, handover_code="K7-4Q")
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.DELIVERED)
        self.assertFalse(self.structured(managed_job=job, template_key="delivered").exists())

    def test_resolve_actions_marks_matching_only(self):
        job = self.make_job(status=ManagedJobStatus.IN_PRODUCTION)
        self.make_assignment(job, JobAssignmentStatus.IN_PRODUCTION)
        JobFile.objects.create(
            managed_job=job, file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REVIEW,
            original_filename="proof.pdf", uploaded_by=self.printer,
        )
        self.emit("proof_uploaded", job=job, actor=self.printer)
        manager_row = self.structured(template_key="proof_uploaded").get()
        self.assertIsNone(manager_row.resolved_at)
        changed = resolve_actions(job, ["review_proof"])
        manager_row.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertIsNotNone(manager_row.resolved_at)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StateHookAndPrivacyTests(FanoutBase):
    def test_assignment_and_delivery_hooks_emit_expected_structured_rows(self):
        accepted = {"artwork_workflow": {"source": "manager_holds", "claim_state": "accepted"}}
        job = self.make_job(status=ManagedJobStatus.ASSIGNED, metadata=accepted)
        assignment = self.make_assignment(job, JobAssignmentStatus.PENDING)
        accept_assignment(assignment=assignment, actor=self.printer)
        rows = self.structured(template_key="printer_accepted")
        self.assertEqual({r.role for r in rows}, {"manager", "buyer"})
        self.assertFalse(rows.filter(user=self.printer).exists())

        reject_job = self.make_job(status=ManagedJobStatus.ASSIGNED, metadata=accepted)
        reject_assignment_obj = self.make_assignment(reject_job, JobAssignmentStatus.PENDING)
        reject_assignment(assignment=reject_assignment_obj, actor=self.printer)
        reject_rows = self.structured(template_key="printer_rejected")
        self.assertEqual({r.role for r in reject_rows}, {"manager"})
        self.assertTrue(reject_rows.filter(action_key="reassign_job").exists())
        self.assertFalse(reject_rows.filter(user=self.buyer).exists())

        acknowledged = {"artwork_workflow": {**accepted["artwork_workflow"], "printer_acknowledged_at": "2026-12-24T08:00:00+00:00"}}
        job2 = self.make_job(status=ManagedJobStatus.IN_PRODUCTION, metadata=acknowledged)
        assignment2 = self.make_assignment(job2, JobAssignmentStatus.ACCEPTED)
        mark_assignment_in_production(assignment=assignment2, actor=self.printer)
        self.assertTrue(self.structured(template_key="printing_started").exists())
        with self.assertRaises(ValueError):  # the shop cannot approve its own work
            mark_assignment_ready(assignment=assignment2, actor=self.printer)
        mark_assignment_ready(assignment=assignment2, actor=self.manager)

        delivered_job = self.make_job(status=ManagedJobStatus.READY, metadata=accepted)
        self.make_assignment(delivered_job, JobAssignmentStatus.READY)
        mark_managed_job_delivered(managed_job=delivered_job, actor=self.printer, handover_code="K7-4Q")
        delivered_rows = self.structured(template_key="delivered")
        self.assertEqual({r.role for r in delivered_rows}, {"buyer", "manager"})
        self.assertTrue(delivered_rows.filter(role="buyer", action_key="confirm_delivery").exists())

        buyer = self.buyer
        authed = APIClient()
        authed.force_authenticate(user=buyer)
        # Complete through the service as the buyer.
        confirm_managed_job_completed(managed_job=delivered_job, actor=buyer, handover_code="K7-4Q")
        completed_rows = self.structured(template_key="completed", managed_job=delivered_job)
        self.assertEqual({r.role for r in completed_rows}, {"manager", "printer"})

    def test_artwork_and_proof_hooks_and_privacy(self):
        job = self.make_job(status=ManagedJobStatus.PAYMENT_CONFIRMED)
        file_obj = create_job_file(
            managed_job=job,
            uploaded_by=self.buyer,
            original_filename="secret-art.pdf",
            file_type=JobFileType.ARTWORK,
            visibility=JobFileVisibility.CLIENT,
        )
        record_artwork_uploaded(managed_job=job, actor=self.buyer)
        upload_rows = self.structured(template_key="artwork_uploaded", managed_job=job)
        self.assertEqual({r.role for r in upload_rows}, {"manager"})
        manager_row = upload_rows.get()
        self.assertEqual(manager_row.action_key, "review_artwork")
        self.assertEqual(resolve_target_url(manager_row), f"/app/manager/jobs/{job.id}")

        manager_request_artwork_changes(managed_job=job, actor=self.manager, reason="fix bleed")
        change_rows = self.structured(template_key="artwork_changes_requested", managed_job=job)
        self.assertEqual({r.role for r in change_rows}, {"buyer"})
        buyer_row = change_rows.get()
        self.assertEqual(buyer_row.action_key, "upload_artwork")
        self.assertEqual(resolve_target_url(buyer_row), f"/app/buyer/orders/{job.id}")
        manager_request_row = self.structured(template_key="artwork_uploaded", managed_job=job).get()
        manager_request_row.refresh_from_db()
        self.assertIsNotNone(manager_request_row.resolved_at)

        job2 = self.make_job(status=ManagedJobStatus.IN_PRODUCTION)
        self.make_assignment(job2, JobAssignmentStatus.IN_PRODUCTION)
        JobFile.objects.create(
            managed_job=job2, file_type=JobFileType.PROOF,
            visibility=JobFileVisibility.PARTNER,
            status=JobFileStatus.MANAGER_REVIEW,
            original_filename="hidden-client-proof.pdf", uploaded_by=self.printer,
        )
        with self.captureOnCommitCallbacks(execute=True):
            emit_event("proof_uploaded", managed_job=job2, actor=self.printer)
        rows = list(self.structured(template_key="proof_uploaded", managed_job=job2))
        self.assertEqual({r.role for r in rows}, {"manager"})
        # Privacy across role-scoped rendered text and deep links.
        for row in list(self.structured(template_key__in=["artwork_uploaded", "artwork_changes_requested", "proof_uploaded"])):
            rendered = render_notification(row, user=row.user)
            raw = f"{rendered['title']} {rendered['body']} {rendered['action_url']}".lower()
            if row.role == "buyer":
                self.assertNotIn("secret print shop", raw)
            if row.role == "printer":
                self.assertNotIn("secret full buyer", raw)
                self.assertNotIn("987654", raw)
            if row.role == "manager":
                self.assertNotIn(self.buyer.email.lower(), raw)
                self.assertNotIn("0700111222", raw)
                self.assertNotIn("secret full buyer", raw)

    def test_claim_approve_and_artwork_printer_ack_paths(self):
        job = self.make_job(
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "none"}},
        )
        claim_artwork_with_manager(managed_job=job, actor=self.buyer)
        claim_rows = self.structured(template_key="artwork_claim_created", managed_job=job)
        self.assertTrue(claim_rows.filter(role="manager", action_key="review_artwork_claim").exists())
        manager_accept_artwork_claim(managed_job=job, actor=self.manager)
        self.assertTrue(self.structured(template_key="artwork_approved", managed_job=job, role="buyer").exists())
        claim_row = claim_rows.get()
        claim_row.refresh_from_db()
        self.assertIsNotNone(claim_row.resolved_at)

        job2 = self.make_job(
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            metadata={"artwork_workflow": {"source": "manager_holds", "claim_state": "none"}},
        )
        claim_artwork_with_manager(managed_job=job2, actor=self.buyer)
        manager_decline_artwork_claim(managed_job=job2, actor=self.manager, reason="not ours")
        self.assertTrue(
            self.structured(template_key="artwork_changes_requested", managed_job=job2, role="buyer").exists()
        )

    def test_quote_hooks_and_deep_links(self):
        request = self.make_request(status=QuoteStatus.SUBMITTED)
        with self.captureOnCommitCallbacks(execute=True):
            emit_event("quote_request_submitted", quote_request=request, actor=self.buyer)
        row = self.structured(template_key="quote_request_submitted", quote_request=request).get()
        self.assertEqual(row.role, "manager")
        self.assertEqual(row.action_key, "prepare_quote")
        self.assertEqual(resolve_target_url(row), f"/app/manager/quotes/{request.id}")

        request.status = QuoteStatus.QUOTED
        request.save(update_fields=["status", "updated_at"])
        quote = self.make_quote(request, QuoteOfferStatus.SENT)
        with self.captureOnCommitCallbacks(execute=True):
            emit_event("quote_sent", quote_request=request, actor=self.manager, extra={"quote_id": quote.id})
        buyer_row = self.structured(template_key="quote_sent", quote_request=request).get()
        self.assertEqual(buyer_row.role, "buyer")
        self.assertEqual(buyer_row.action_key, "review_quote")
        self.assertEqual(resolve_target_url(buyer_row), f"/app/buyer/orders/{request.id}?type=request")

        from quotes.guardrails import expire_quote

        request.due_date = timezone.now()
        quote.expires_at = timezone.now() - timedelta(minutes=1)
        quote.save(update_fields=["expires_at", "updated_at"])
        with self.captureOnCommitCallbacks(execute=True):
            expire_quote(quote=quote, notify_manager=False)
        expired_rows = self.structured(template_key="quote_expired", quote_request=request)
        self.assertEqual({r.role for r in expired_rows}, {"manager", "buyer"})


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChangesFeedTests(FanoutBase):
    def test_changes_cursor_dedupe_unread_attention_and_user_isolation(self):
        job = self.make_job(status=ManagedJobStatus.DELIVERED)
        self.make_assignment(job, JobAssignmentStatus.READY)
        self.emit("delivered", job=job, actor=self.printer)
        first = list(self.structured(template_key="delivered"))
        buyer_row = next(row for row in first if row.user_id == self.buyer.id)
        max_id = buyer_row.id

        self.api.force_authenticate(self.buyer)
        response = self.api.get(
            "/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client"
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["cursor"], max_id)
        self.assertEqual(body["unread_count"], Notification.objects.filter(user=self.buyer, read_at__isnull=True).count())
        self.assertEqual(body["attention_total"], 1)
        self.assertEqual(len(body["changed"]), 1)
        item = body["changed"][0]
        self.assertEqual(item["object_type"], "managed_job")
        self.assertEqual(item["object_id"], job.id)
        self.assertEqual(item["managed_job_id"], job.id)
        self.assertEqual(item["event"], "delivered")
        self.assertEqual(item["notification_id"], max_id)

        # A second event on the same object advances cursor but de-dupes when since=0.
        self.emit("ready", job=job, actor=self.printer, extra={"cycle": "second"})
        second_id = self.structured(template_key="ready").order_by("-id").values_list("id", flat=True).first()
        self.assertGreater(second_id, max_id)
        deduped = self.api.get("/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client").json()
        self.assertEqual(len(deduped["changed"]), 1)
        self.assertEqual(deduped["changed"][0]["notification_id"], second_id)
        self.assertEqual(deduped["cursor"], second_id)
        advanced = self.api.get(f"/api/me/changes/?since={max_id}", HTTP_X_PRINTY_ACTIVE_ROLE="client").json()
        self.assertEqual(len(advanced["changed"]), 1)
        self.assertEqual(advanced["changed"][0]["notification_id"], second_id)

        # Other user sees none of this user's notifications.
        self.api.force_authenticate(self.other)
        other_body = self.api.get(
            "/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client"
        ).json()
        self.assertEqual(other_body["changed"], [])
        self.assertEqual(other_body["cursor"], 0)

    def test_changes_etag_304_path_is_cheap(self):
        job = self.make_job(status=ManagedJobStatus.DELIVERED)
        self.make_assignment(job, JobAssignmentStatus.READY)
        self.emit("delivered", job=job, actor=self.printer)
        self.api.force_authenticate(self.buyer)
        first = self.api.get("/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client")
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        cursor = first.json()["cursor"]
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            second = self.api.get(
                f"/api/me/changes/?since={cursor}",
                HTTP_X_PRINTY_ACTIVE_ROLE="client",
                HTTP_IF_NONE_MATCH=etag,
            )
        self.assertEqual(second.status_code, 304)
        self.assertLessEqual(len(ctx.captured_queries), 4)
        # New notification changes the ETag and returns 200.
        self.emit("ready", job=job, actor=self.printer, extra={"cycle": "etag-change"})
        third = self.api.get(
            f"/api/me/changes/?since={cursor}",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
            HTTP_IF_NONE_MATCH=etag,
        )
        self.assertEqual(third.status_code, 200)
        self.assertNotEqual(third["ETag"], etag)

    def test_changes_cap_and_throttle(self):
        for index in range(105):
            Notification.objects.create(
                user=self.buyer,
                notification_type=Notification.JOB_STATUS_UPDATED,
                object_type="managed_job",
                object_id=10000 + index,
                template_key="ready",
                role="buyer",
            )
        self.api.force_authenticate(self.buyer)
        body = self.api.get(
            "/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client"
        ).json()
        self.assertEqual(len(body["changed"]), 100)
        self.assertEqual(body["changed"][0]["object_id"], 10104)

        cache.clear()
        with mock.patch("api.changes_views.ChangesPollThrottle.get_rate", return_value="1/min"):
            first = self.api.get("/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client")
            self.assertEqual(first.status_code, 200)
            second = self.api.get("/api/me/changes/?since=0", HTTP_X_PRINTY_ACTIVE_ROLE="client")
            self.assertEqual(second.status_code, 429)
