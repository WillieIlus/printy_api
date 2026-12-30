"""P10 (C04) - one server-computed ticket projection (customer five stages, D10 clock)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from jobs.buyer_tracking import build_tracked_job, tracked_jobs_queryset
from jobs.card_projection import build_job_card
from jobs.choices import (
    JobAssignmentStatus,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)
from jobs.models import JobEvent
from jobs.serializers import ManagedJobPublicTrackingSerializer, ManagedJobSerializer
from jobs.test_stage1a_card import Stage1ABase
from jobs.ticket_projection import build_ticket
from jobs.timing_services import record_job_event
from jobs.views import JobTrackView
from quotes.choices import QuoteStatus
from quotes.models import Quote, QuoteRequest


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class P10TicketProjectionTests(Stage1ABase):
    def _make_paid_job(self, **overrides):
        defaults = dict(
            status=ManagedJobStatus.IN_PRODUCTION,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            artwork_required=False,
            accepted_at=timezone.now() - timedelta(days=2),
            payment_confirmed_at=timezone.now() - timedelta(days=2),
            dispatched_at=timezone.now() - timedelta(days=1, hours=20),
            production_started_at=timezone.now() - timedelta(days=1),
            due_date=timezone.now() + timedelta(days=2),
        )
        defaults.update(overrides)
        return self.make_job(**defaults)

    def _assert_ticket_shape(self, ticket):
        self.assertIsInstance(ticket, dict)
        for key in [
            "stage_count",
            "current_stage_key",
            "stage_index",
            "stages",
            "started_at",
            "due_at",
            "server_now",
            "progress",
            "owner",
            "next_action",
            "waiting_since",
            "overdue_level",
            "clock_rule",
        ]:
            self.assertIn(key, ticket)
        self.assertEqual(ticket["stage_count"], 5)
        self.assertEqual(len(ticket["stages"]), 5)
        self.assertEqual(
            [s["key"] for s in ticket["stages"]],
            ["quote", "payment", "artwork", "production", "delivery"],
        )
        # Finishing/QC are Production overlays, never customer stages.
        self.assertIn("overlays", ticket)
        self.assertEqual(set(ticket["overlays"]), {"finishing", "qc"})
        for s in ticket["stages"]:
            self.assertIn("key", s)
            self.assertIn("label", s)
            self.assertIn("state", s)
            self.assertIn(s["state"], {"done", "current", "upcoming"})
            self.assertIn("entered_at", s)
            self.assertIn("exited_at", s)
            self.assertIn("duration_seconds", s)
        # Exactly one current stage.
        currents = [s for s in ticket["stages"] if s["state"] == "current"]
        self.assertEqual(len(currents), 1)
        self.assertEqual(ticket["current_stage_key"], currents[0]["key"])
        self.assertEqual(ticket["stage_index"], ["quote", "payment", "artwork", "production", "delivery"].index(ticket["current_stage_key"]) + 1)
        self.assertIn(ticket["progress"]["mode"], {"stage", "time"})
        self.assertIsInstance(ticket["progress"]["percent"], int)
        self.assertGreaterEqual(ticket["progress"]["percent"], 0)
        self.assertLessEqual(ticket["progress"]["percent"], 100)
        self.assertIn("paused", ticket["progress"])
        self.assertIn(ticket["owner"]["role"], {"buyer", "manager", "printer", "none"})
        self.assertIn("label", ticket["owner"])
        self.assertIn("is_mine", ticket["owner"])
        self.assertIn("label", ticket["next_action"])

    def test_ticket_shape_and_five_stages(self):
        job = self._make_paid_job()
        ticket = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        self._assert_ticket_shape(ticket)
        self.assertEqual(ticket["current_stage_key"], "production")

    def test_pre_job_quote_request_maps_to_quote_current_rest_upcoming(self):
        qr = QuoteRequest.objects.create(
            created_by=self.buyer,
            customer_name="Card Buyer",
            status=QuoteStatus.SUBMITTED,
            request_snapshot={},
        )
        ticket = build_ticket(qr, viewer_role="buyer", viewer_user=self.buyer)
        self._assert_ticket_shape(ticket)
        self.assertEqual(ticket["current_stage_key"], "quote")
        self.assertEqual(ticket["stages"][0]["state"], "current")
        self.assertTrue(all(s["state"] == "upcoming" for s in ticket["stages"][1:]))
        self.assertEqual(ticket["progress"]["mode"], "stage")
        self.assertIsNone(ticket["started_at"])

    def test_d10_clock_starts_when_paid_and_no_artwork_required(self):
        job = self._make_paid_job(artwork_required=False)
        ticket = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        self.assertEqual(ticket["clock_rule"], "paid_and_artwork_approved")
        self.assertIsNotNone(ticket["started_at"])
        self.assertEqual(ticket["progress"]["mode"], "time")
        self.assertIsInstance(ticket["progress"]["elapsed_seconds"], int)
        self.assertIsInstance(ticket["progress"]["remaining_seconds"], int)

    def test_d10_before_payment_no_time_clock(self):
        job = self.make_job(
            status=ManagedJobStatus.QUOTED,
            payment_status=ManagedJobPaymentStatus.PENDING,
            artwork_required=False,
            payment_confirmed_at=None,
            due_date=timezone.now() + timedelta(days=2),
        )
        ticket = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        self.assertIsNone(ticket["started_at"])
        self.assertEqual(ticket["progress"]["mode"], "stage")
        self.assertIsNone(ticket["progress"]["elapsed_seconds"])

    def test_d10_buyer_owned_move_pauses_overdue(self):
        # Quoted job awaiting buyer acceptance/payment: buyer owns next move.
        job = self.make_job(
            status=ManagedJobStatus.QUOTED,
            payment_status=ManagedJobPaymentStatus.PENDING,
            artwork_required=False,
            payment_confirmed_at=None,
            accepted_at=None,
            due_date=timezone.now() - timedelta(hours=5),  # past due
        )
        ticket = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        self.assertTrue(ticket["progress"]["paused"])
        self.assertEqual(ticket["progress"]["overdue_seconds"], 0)
        self.assertIn(ticket["overdue_level"], {"waiting_on_buyer", "on_track"})
        # waiting_since is a real timestamp or null, never invented string garbage.
        if ticket["waiting_since"] is not None:
            self.assertIn("T", ticket["waiting_since"])

    def test_no_timestamps_are_invented_for_unknown_stages(self):
        job = self._make_paid_job()
        ticket = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        # Finishing/QC have no real model timestamps in this fixture; must be null.
        # They now live in the Production overlays, not the customer stages.
        finishing = ticket["overlays"]["finishing"]
        qc = ticket["overlays"]["qc"]
        self.assertIsNone(finishing["entered_at"])
        self.assertIsNone(finishing["exited_at"])
        self.assertIsNone(qc["entered_at"])
        self.assertIsNone(qc["exited_at"])

    def test_golden_same_job_across_surfaces(self):
        job = self._make_paid_job()
        record_job_event(
            managed_job=job,
            stage="production",
            event=JobEvent.STAGE_STARTED,
            actor=self.manager,
            actor_role="manager",
            occurred_at=timezone.now() - timedelta(days=1),
        )

        direct = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        card = build_job_card(job, viewer_role="buyer", user=self.buyer)["jobs"][0]["ticket"]
        tracked = build_tracked_job(job)["ticket"]

        factory = APIRequestFactory()
        req = factory.get("/")
        req.user = self.buyer
        ser = ManagedJobSerializer(job, context={"request": req}).data["ticket"]
        pub = ManagedJobPublicTrackingSerializer(job, context={"request": req}).data["ticket"]

        for ticket in [card, tracked, ser, pub]:
            self._assert_ticket_shape(ticket)
            self.assertEqual(ticket["current_stage_key"], direct["current_stage_key"])
            self.assertEqual(ticket["stage_count"], 5)
            self.assertEqual([s["key"] for s in ticket["stages"]], [s["key"] for s in direct["stages"]])
            self.assertEqual([s["state"] for s in ticket["stages"]], [s["state"] for s in direct["stages"]])
            self.assertEqual(ticket["clock_rule"], direct["clock_rule"])
            self.assertEqual(ticket["overdue_level"], direct["overdue_level"])

    def test_track_role_aware_and_signed_out_include_ticket_and_keep_legacy_fields(self):
        job = self._make_paid_job()
        # Ensure the quote request has a phone for signed-out track verification.
        qr = job.source_quote_request
        qr.customer_phone = "0712345678"
        qr.save(update_fields=["customer_phone"])

        factory = APIRequestFactory()
        view = JobTrackView.as_view()

        # Signed-out (phone-verified)
        code = job.managed_reference
        from django.contrib.auth.models import AnonymousUser
        req = factory.get(f"/api/jobs/{code}/track/", {"phone": "0712345678"})
        req.user = AnonymousUser()
        resp = view(req, code=code)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("ticket", resp.data)
        self._assert_ticket_shape(resp.data["ticket"])
        # Legacy 5-stage timeline kept
        self.assertIn("stages", resp.data)
        self.assertIn("current_stage", resp.data)
        self.assertIn("current_stage_label", resp.data)

        # Role-aware (buyer)
        req2 = factory.get(f"/api/jobs/{code}/track/")
        force_authenticate(req2, user=self.buyer)
        resp2 = view(req2, code=code)
        self.assertEqual(resp2.status_code, 200)
        self.assertIn("ticket", resp2.data)
        self._assert_ticket_shape(resp2.data["ticket"])
        # Legacy 5-stage fields kept
        self.assertIn("timeline", resp2.data)
        self.assertIn("timing", resp2.data)
        self.assertIn("stages", resp2.data["timeline"])

    def test_no_printer_identity_or_money_leak_in_buyer_and_public_ticket(self):
        job = self._make_paid_job()
        # Add assignment so printer exists
        from jobs.models import JobAssignment
        JobAssignment.objects.create(
            managed_job=job,
            assigned_shop=self.shop,
            status=JobAssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        for role, user in [("buyer", self.buyer), ("public", None)]:
            ticket = build_ticket(job, viewer_role=role, viewer_user=user)
            blob = str(ticket).lower()
            self.assertNotIn("card-printer@example.com", blob)
            self.assertNotIn("card test press", blob)
            self.assertNotIn("printer_payout", blob)
            self.assertNotIn("production_cost", blob)
            self.assertNotIn("margin", blob)
            # Owner label must not expose printer identity to buyer/public.
            if ticket["owner"]["role"] == "printer":
                self.fail("printer role must be masked for buyer/public")

    def test_buyer_tracked_jobs_prefetch_keeps_queries_bounded(self):
        for i in range(3):
            self._make_paid_job(title=f"Job {i}")
        qs = tracked_jobs_queryset(user=self.buyer)
        jobs = list(qs)
        self.assertGreaterEqual(len(jobs), 3)

        # Prefetch cache is present for job_events.
        with self.assertNumQueries(0):
            for job in jobs:
                list(job.job_events.all())

        # Building tickets with prefetched events must not issue job_event queries.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            for job in jobs:
                ticket = build_ticket(
                    job,
                    viewer_role="buyer",
                    viewer_user=self.buyer,
                    events=list(job.job_events.all()),
                )
                self.assertEqual(ticket["stage_count"], 5)
        event_queries = [q["sql"] for q in ctx.captured_queries if "job_event" in q["sql"].lower()]
        self.assertEqual(event_queries, [])
