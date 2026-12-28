"""Row 8: server-computed manager QC gate and speed carry-through on cards.

The job card carries ``qc`` (state, waiting_on, blockers, can_approve) and
``speed`` (label/time only). The buyer tracking projection also carries
``speed``. Every role sees the same gate; only the job's manager can approve.
"""

import json
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone

from jobs import test_printer_stage_advance as stage_tests
from jobs.choices import ManagedJobExceptionStatus, ManagedJobStatus
from jobs.models import JobAssignment, ManagedJob
from jobs.printer_workflow import build_printer_progress
from quotes.models import Quote


@override_settings(EMAIL_OUTBOX_SEND_ASYNC=False)
class QcAndSpeedVisibilityTests(stage_tests.PrinterStageAdvanceTests):
    for _name in [name for name in dir(stage_tests.PrinterStageAdvanceTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    # --- helpers ----------------------------------------------------------
    def _card(self, job, user, role):
        self.api.force_authenticate(user)
        return self.api.get(f"/api/managed-jobs/{job.id}/card/", HTTP_X_PRINTY_ACTIVE_ROLE=role)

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

    def _approve(self, job):
        with self.captureOnCommitCallbacks(execute=True):
            return super()._approve(job)

    # --- QC gate transitions ---------------------------------------------
    def test_qc_not_started_before_production(self):
        job = self._job()
        self._assignment(job)
        card = self._card(job, self.manager, "partner")
        self.assertEqual(card.status_code, 200, card.content)
        qc = card.json()["jobs"][0]["qc"]
        self.assertTrue(qc["required"])
        self.assertEqual(qc["state"], "not_started")
        self.assertFalse(qc["can_approve"])
        self.assertIsNone(qc["action_code"])
        self.assertEqual(qc["blockers"], [])

    def test_qc_waits_for_printer_then_manager(self):
        job = self._job()
        assignment = self._assignment(job)
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(3):
                self.assertEqual(self._post(assignment).status_code, 200)
        working = self._card(job, self.manager, "partner").json()["jobs"][0]["qc"]
        self.assertEqual(working["state"], "waiting_for_printer")
        self.assertEqual(working["waiting_on"], "printer")
        self.assertFalse(working["can_approve"])

        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(7):
                self.assertEqual(self._post(assignment).status_code, 200)
        job.refresh_from_db()
        assignment = JobAssignment.objects.get(pk=assignment.pk)
        self.assertEqual(build_printer_progress(assignment)["current_stage"], "quality_check")
        manager_qc = self._card(job, self.manager, "partner").json()["jobs"][0]["qc"]
        self.assertEqual(manager_qc["state"], "waiting_for_manager")
        self.assertEqual(manager_qc["waiting_on"], "manager")
        self.assertTrue(manager_qc["printer_finished"])
        self.assertFalse(manager_qc["manager_approved"])
        self.assertTrue(manager_qc["can_approve"])
        self.assertEqual(manager_qc["action_code"], "pass_qc")
        self.assertEqual([b["code"] for b in manager_qc["blockers"]], ["quality_check_pending"])

        # The same gate is shown to every role, but only the manager can pass it.
        buyer_qc = self._card(job, self.buyer, "client").json()["jobs"][0]["qc"]
        printer_qc = self._card(job, self.printer, "production").json()["jobs"][0]["qc"]
        for qc in (buyer_qc, printer_qc):
            self.assertEqual(qc["state"], "waiting_for_manager")
            self.assertFalse(qc["can_approve"])
            self.assertIsNone(qc["action_code"])

    def test_qc_passed_after_manager_approval(self):
        job, _assignment = self._finished()
        self.assertEqual(self._approve(job).status_code, 200)
        job.refresh_from_db()
        qc = self._card(job, self.manager, "partner").json()["jobs"][0]["qc"]
        self.assertEqual(qc["state"], "passed")
        self.assertEqual(qc["waiting_on"], "none")
        self.assertTrue(qc["manager_approved"])
        self.assertTrue(qc["passed_at"])
        self.assertFalse(qc["can_approve"])
        self.assertEqual(qc["blockers"], [])

        buyer_qc = self._card(job, self.buyer, "client").json()["jobs"][0]["qc"]
        self.assertEqual(buyer_qc["state"], "passed")
        printer_qc = self._card(job, self.printer, "production").json()["jobs"][0]["qc"]
        self.assertEqual(printer_qc["state"], "passed")
        self.assertEqual(printer_qc["label"], "Quality check passed")

    def test_open_production_issue_blocks_approval(self):
        job, _assignment = self._finished()
        ManagedJob.objects.filter(pk=job.pk).update(
            exception_status=ManagedJobExceptionStatus.PRODUCTION_ISSUE
        )
        job.refresh_from_db()
        qc = self._card(job, self.manager, "partner").json()["jobs"][0]["qc"]
        self.assertEqual(qc["state"], "waiting_for_manager")
        self.assertTrue(qc["printer_finished"])
        self.assertFalse(qc["can_approve"])
        self.assertIsNone(qc["action_code"])
        self.assertIn("production_issue_open", [b["code"] for b in qc["blockers"]])
        self.assertNotIn("quality_check_pending", [b["code"] for b in qc["blockers"]])

    def test_dispute_pauses_qc(self):
        job, _assignment = self._finished()
        ManagedJob.objects.filter(pk=job.pk).update(status=ManagedJobStatus.DISPUTED)
        job.refresh_from_db()
        qc = self._card(job, self.manager, "partner").json()["jobs"][0]["qc"]
        self.assertEqual(qc["state"], "waiting_for_manager")
        self.assertFalse(qc["can_approve"])
        self.assertIsNone(qc["action_code"])
        self.assertIn("dispute_open", [b["code"] for b in qc["blockers"]])

    def test_qc_not_required_without_manager(self):
        job = self._job()
        ManagedJob.objects.filter(pk=job.pk).update(broker=None)
        job.refresh_from_db()
        qc = self._card(job, self.printer, "production").json()["jobs"][0]["qc"]
        self.assertFalse(qc["required"])
        self.assertEqual(qc["state"], "not_required")
        self.assertEqual(qc["waiting_on"], "none")
        self.assertFalse(qc["can_approve"])

    # --- speed carry-through ---------------------------------------------
    def _attach_speed_quote(self, job):
        request = job.source_quote_request
        snapshot = {
            "speed": {
                "key": "faster",
                "label": "Faster +50%",
                "turnaround_hours": 24,
                "ready_by": "2026-12-30T10:00:00+00:00",
                "ready_label": "Ready in about 24 working hours",
                "surcharge_percent": 50,
                "tier": {"key": "faster", "label": "Faster +50%"},
            },
            "speed_options": [
                {"key": "faster", "label": "Faster +50%", "price": "2250.00", "production_total": "1500.00"}
            ],
            "production_total": "1500.00",
            "cost_breakdown": {"secret_margin": "750.00"},
        }
        quote = Quote.objects.create(
            quote_request=request,
            shop=self.shop,
            created_by=self.manager,
            status=Quote.ACCEPTED,
            total=Decimal("2250.00"),
            response_snapshot=json.loads(json.dumps(snapshot)),
            expires_at=timezone.now(),
        )
        ManagedJob.objects.filter(pk=job.pk).update(source_quote=quote, speed_tier="faster")
        job.refresh_from_db()
        return job, quote

    def test_speed_carries_to_buyer_card_and_tracking_without_money(self):
        job = self._job()
        self._assignment(job)
        job, _quote = self._attach_speed_quote(job)

        card = self._card(job, self.buyer, "client")
        self.assertEqual(card.status_code, 200, card.content)
        speed = card.json()["jobs"][0]["speed"]
        self.assertEqual(speed["key"], "faster")
        self.assertEqual(speed["label"], "Faster +50%")
        self.assertEqual(speed["turnaround_hours"], 24)
        self.assertNotIn("surcharge_percent", speed)
        self.assertNotIn("secret_margin", card.content.decode())
        self.assertNotIn("production_total", card.content.decode())

        self.api.force_authenticate(self.buyer)
        tracked = self.api.get(f"/api/dashboard/client/tracked-jobs/{job.id}/")
        self.assertEqual(tracked.status_code, 200, tracked.content)
        tracked_speed = tracked.json()["job"]["speed"]
        self.assertEqual(tracked_speed["label"], "Faster +50%")
        self.assertEqual(tracked_speed["turnaround_hours"], 24)
        self.assertNotIn("secret_margin", tracked.content.decode())

    def test_speed_falls_back_to_request_snapshot_then_tier_key(self):
        job = self._job()
        self._assignment(job)
        request = job.source_quote_request
        request.speed_tier = "faster"
        request.speed_snapshot = {
            "tier": {"key": "faster", "label": "Faster +50%"},
            "turnaround_hours": 12,
        }
        request.save(update_fields=["speed_tier", "speed_snapshot", "updated_at"])
        job.refresh_from_db()
        card = self._card(job, self.buyer, "client").json()["jobs"][0]
        self.assertEqual(card["speed"]["key"], "faster")
        self.assertEqual(card["speed"]["label"], "Faster +50%")
        self.assertEqual(card["speed"]["turnaround_hours"], 12)

        # With no snapshot at all the frozen tier key still yields a label.
        request.speed_snapshot = {}
        request.save(update_fields=["speed_snapshot", "updated_at"])
        card = self._card(job, self.buyer, "client").json()["jobs"][0]
        self.assertEqual(card["speed"]["key"], "faster")
        self.assertTrue(card["speed"]["label"])
        self.assertIsNone(card["speed"]["turnaround_hours"])

        # No speed anywhere -> None, never an invented label.
        request.speed_tier = ""
        request.save(update_fields=["speed_tier", "updated_at"])
        ManagedJob.objects.filter(pk=job.pk).update(speed_tier="")
        job.refresh_from_db()
        card = self._card(job, self.buyer, "client").json()["jobs"][0]
        self.assertIsNone(card["speed"])
