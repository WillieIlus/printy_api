"""Dispatch-only action: physical dispatch recorded separately from delivery.

``record_dispatch`` (resolver + ``actions/next`` + service) records that the
finished parcel was handed over — with the manager QC / dispatch
authorisation evidence PR #44 formalised — WITHOUT marking the job
delivered or completing it. The buyer then confirms receipt with the
handover code. The legacy combined ``mark_dispatched`` /
``coordinate_delivery`` step remains accepted by the endpoint for older
callers and still marks delivered.
"""

from django.utils import timezone

from jobs import test_printer_stage_advance as stage_tests
from jobs.action_resolver import resolve_next_step
from jobs.audit_services import EVENT_PHYSICAL_DISPATCH
from jobs.choices import ManagedJobStatus
from jobs.delivery_services import (
    confirm_managed_job_completed,
    mark_managed_job_delivered,
    record_managed_job_physical_dispatch,
)
from jobs.models import JobAssignment, JobEvent, JobStatusEvent, ManagedJob
from jobs.timing_services import record_job_event
from jobs.printer_workflow import approve_quality_check, build_printer_progress
from jobs.ticket_projection import build_ticket
from rest_framework.test import APIClient


class PhysicalDispatchActionTests(stage_tests.PrinterStageAdvanceTests):
    # Reuse the printer-stage fixtures (users, finished-job builder) without
    # re-running that class's own test methods under this class.
    for _name in [name for name in dir(stage_tests.PrinterStageAdvanceTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.api = APIClient()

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

    def _qc_approved(self):
        job, assignment = self._finished()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(approve_quality_check(job_id=job.id, actor=self.manager))
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.READY)
        return job, assignment

    def _post_action(self, *, user, role, job, code, **extra):
        self.api.force_authenticate(user)
        return self.api.post(
            f"/api/managed-jobs/{job.id}/actions/next/",
            {"code": code, **extra},
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE=role,
        )

    def _dispatch_events(self, job):
        return JobStatusEvent.objects.filter(
            managed_job=job, event_type=EVENT_PHYSICAL_DISPATCH
        )

    def test_resolver_offers_record_dispatch_at_ready(self):
        job, _assignment = self._qc_approved()
        manager_step = resolve_next_step(job, "manager")
        self.assertEqual(manager_step["next_action"]["key"], "record_dispatch")
        self.assertTrue(manager_step["is_mine"])
        buyer_step = resolve_next_step(job, "buyer")
        self.assertEqual(buyer_step["next_action"]["key"], "none")

    def test_record_dispatch_endpoint_dispatches_without_delivering(self):
        job, _assignment = self._qc_approved()
        response = self._post_action(user=self.manager, role="partner", job=job, code="record_dispatch")
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        self.assertIsNotNone(job.physical_dispatched_at)
        self.assertEqual(job.physical_dispatched_by, self.manager)
        # Dispatch is not delivery: status and delivered_at are untouched.
        self.assertEqual(job.status, ManagedJobStatus.READY)
        self.assertIsNone(job.delivered_at)
        self.assertIsNone(job.completed_at)
        self.assertEqual(len(job.handover_code), 6)
        events = list(self._dispatch_events(job))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor_id, self.manager.id)
        self.assertIn(
            events[0].metadata.get("authorisation_evidence"),
            {"manager_qc_ready", "manager_qc_passed"},
        )
        self.assertNotIn(job.handover_code, str(events[0].metadata))

    def test_buyer_owns_receipt_confirmation_after_dispatch(self):
        job, _assignment = self._qc_approved()
        record_managed_job_physical_dispatch(managed_job=job, actor=self.manager)
        job.refresh_from_db()
        buyer_step = resolve_next_step(job, "buyer")
        self.assertEqual(buyer_step["next_action"]["key"], "confirm_delivery")
        self.assertTrue(buyer_step["is_mine"])
        manager_step = resolve_next_step(job, "manager")
        self.assertNotEqual(manager_step["next_action"]["key"], "record_dispatch")

    def test_buyer_confirm_completes_after_record_dispatch(self):
        job, _assignment = self._qc_approved()
        record_managed_job_physical_dispatch(managed_job=job, actor=self.manager)
        job.refresh_from_db()
        code = job.handover_code
        confirm_managed_job_completed(managed_job=job, actor=self.buyer, handover_code=code.lower())
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.COMPLETED)
        self.assertIsNotNone(job.completed_at)
        # Receipt confirmation completes the job; delivered_at (the legacy
        # mark-dispatched stamp) is not backfilled by this path.
        self.assertIsNone(job.delivered_at)

    def test_record_dispatch_before_manager_qc_is_rejected(self):
        job, _assignment = self._finished()  # at quality_check, not approved
        with self.assertRaises(ValueError):
            record_managed_job_physical_dispatch(managed_job=job, actor=self.manager)
        job.refresh_from_db()
        self.assertIsNone(job.physical_dispatched_at)
        self.assertFalse(self._dispatch_events(job).exists())
        # Through the endpoint the code is not even the current action.
        response = self._post_action(user=self.manager, role="partner", job=job, code="record_dispatch")
        self.assertEqual(response.status_code, 409, response.content)

    def test_record_dispatch_is_idempotent_and_never_changes_the_code(self):
        job, _assignment = self._qc_approved()
        record_managed_job_physical_dispatch(managed_job=job, actor=self.manager, handover_code="K7-4Q")
        job.refresh_from_db()
        first_at, first_code = job.physical_dispatched_at, job.handover_code
        self.assertEqual(first_code, "K74Q")
        record_managed_job_physical_dispatch(managed_job=job, actor=self.printer, handover_code="ZZ99-1")
        job.refresh_from_db()
        self.assertEqual(job.physical_dispatched_at, first_at)
        self.assertEqual(job.handover_code, first_code)
        self.assertEqual(self._dispatch_events(job).count(), 1)

    def test_legacy_code_after_record_dispatch_cannot_jump_to_delivered(self):
        job, _assignment = self._qc_approved()
        response = self._post_action(
            user=self.manager, role="partner", job=job, code="record_dispatch", handover_code="K7-4Q"
        )
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        dispatched_at = job.physical_dispatched_at
        # Once dispatch is recorded the manager no longer owns an action:
        # the legacy combined code is refused, so delivery cannot be jumped
        # to — the buyer receipt step owns completion from here.
        response = self._post_action(user=self.manager, role="partner", job=job, code="mark_dispatched")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["current_action"], "none")
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.READY)
        self.assertEqual(job.handover_code, "K74Q")
        self.assertEqual(job.physical_dispatched_at, dispatched_at)
        self.assertEqual(self._dispatch_events(job).count(), 1)

    def test_record_dispatch_after_legacy_delivery_is_a_noop(self):
        job, _assignment = self._qc_approved()
        mark_managed_job_delivered(managed_job=job, actor=self.manager, handover_code="K7-4Q")
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.DELIVERED)
        self.assertIsNotNone(job.physical_dispatched_at)
        record_managed_job_physical_dispatch(managed_job=job, actor=self.manager, handover_code="ZZ99-1")
        job.refresh_from_db()
        self.assertEqual(job.handover_code, "K74Q")
        self.assertEqual(self._dispatch_events(job).count(), 1)

    def test_ticket_offers_record_dispatch_and_delivery_is_not_done(self):
        job, _assignment = self._qc_approved()
        ticket = build_ticket(job, viewer_role="manager", viewer_user=self.manager)
        self.assertEqual(ticket["next_action"]["code"], "record_dispatch")
        states = {s["key"]: s["state"] for s in ticket["stages"]}
        self.assertNotEqual(states["delivery"], "done")
        record_managed_job_physical_dispatch(managed_job=job, actor=self.manager)
        job.refresh_from_db()
        ticket = build_ticket(job, viewer_role="buyer", viewer_user=self.buyer)
        states = {s["key"]: s["state"] for s in ticket["stages"]}
        self.assertNotEqual(states["delivery"], "done")
        self.assertEqual(ticket["next_action"]["code"], "confirm_delivery")

    def test_printer_ready_for_dispatch_offers_record_dispatch(self):
        job, assignment = self._finished()
        # The printer completes the quality_check stage (submission — the
        # same event the Stage1B fixtures record); the next printer stage
        # is ready_for_dispatch while the job is still finishing. The
        # resolver offers the dispatch-only action there.
        record_job_event(
            managed_job=job,
            stage="production",
            event=JobEvent.STAGE_COMPLETED,
            actor=self.printer,
            actor_role="printer",
            source=JobEvent.SOURCE_PRINTER,
            metadata={
                "printer_stage": "quality_check",
                "printer_stage_label": "Quality check",
                "printer_action": "completed",
                "printer_action_label": "Quality check",
            },
        )
        job.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(build_printer_progress(assignment)["current_stage"], "ready_for_dispatch")
        step = resolve_next_step(job, "printer")
        self.assertEqual(step["next_action"]["key"], "record_dispatch")
        record_managed_job_physical_dispatch(managed_job=job, actor=self.printer)
        job.refresh_from_db()
        self.assertIsNotNone(job.physical_dispatched_at)
        self.assertEqual(job.physical_dispatched_by, self.printer)
        self.assertNotEqual(job.status, ManagedJobStatus.DELIVERED)
        self.assertIsNone(job.delivered_at)
