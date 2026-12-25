"""The manager approves the finished work before it can be sent."""

from django.core import mail
from django.test import override_settings

from jobs.choices import JobAssignmentStatus, ManagedJobExceptionStatus, ManagedJobStatus
from jobs.listing import assignment_flags, job_flags
from jobs.models import JobAssignment, ManagedJob
from jobs import test_printer_stage_advance as stage_tests
from jobs.printer_workflow import build_printer_progress
from notifications.models import Notification


@override_settings(EMAIL_OUTBOX_SEND_ASYNC=False)
class QualityCheckTests(stage_tests.PrinterStageAdvanceTests):
    # Only the fixtures are shared; the inherited tests already run in their own class.
    for _name in [name for name in dir(stage_tests.PrinterStageAdvanceTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def _finished(self, **kwargs):
        """A job whose printer has done everything they can."""
        job = self._job(**kwargs)
        assignment = self._assignment(job)
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(10):
                self.assertEqual(self._post(assignment).status_code, 200)
        job.refresh_from_db()
        assignment = JobAssignment.objects.get(pk=assignment.pk)
        self.assertEqual(build_printer_progress(assignment)["current_stage"], "quality_check")
        return job, assignment

    def _send(self, job, user):
        self.api.force_authenticate(user)
        return self.api.post(
            f"/api/managed-jobs/{job.id}/delivery/mark-delivered/", {"handover_code": "ABC234"}, format="json"
        )

    def _staff_manager(self):
        self.manager.is_staff = True
        self.manager.save()
        return self.manager

    def _keys(self, user):
        return set(Notification.objects.filter(user=user).values_list("template_key", flat=True))

    def test_finished_work_waits_for_the_manager(self):
        job, assignment = self._finished()
        self.assertEqual((job.current_stage, job.stage_owner), ("qc", "manager"))
        self.assertTrue(job_flags(job=job, role="partner")["needs_attention"])
        assignment.managed_job = job
        self.assertFalse(assignment_flags(assignment=assignment)["needs_attention"])
        row = Notification.objects.get(user=self.manager, template_key="quality_check_needed")
        self.assertEqual((row.action_key, row.resolved_at), ("pass_qc", None))
        self.assertEqual([m.subject for m in mail.outbox if m.to == [self.manager.email]][-1], "Printy: Finished work to check")

    def test_nobody_can_send_it_before_the_check(self):
        job, assignment = self._finished()
        response = self._send(job, self.printer)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("quality check", response.json()["detail"])
        self.assertEqual(self._send(job, self._staff_manager()).status_code, 400)
        self.api.force_authenticate(self.printer)
        skipped = self.api.post(f"/api/job-assignments/{assignment.id}/mark-ready/", {}, format="json")
        self.assertEqual(skipped.status_code, 400)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.FINISHING)

    def test_approval_makes_it_ready_and_tells_the_printer_and_the_client(self):
        job, assignment = self._finished()
        with self.captureOnCommitCallbacks(execute=True):
            response = self._approve(job)
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual((job.status, assignment.status), (ManagedJobStatus.READY, JobAssignmentStatus.READY))
        self.assertIsNotNone(job.ready_at)
        self.assertIn("qc_passed", self._keys(self.printer))
        self.assertIn("ready", self._keys(self.buyer))
        self.assertIsNotNone(
            Notification.objects.get(user=self.manager, template_key="quality_check_needed").resolved_at
        )
        titles = [row["title"] for row in response.json()["card"]["jobs"][0]["thread"]]
        self.assertIn("Quality check passed", titles)
        self.assertEqual(self._send(job, self.printer).status_code, 200)

    def test_only_the_jobs_own_manager_approves(self):
        job, _ = self._finished()
        for user in (self.printer, self.buyer, self.other_printer):
            self.assertIn(self._approve(job, user=user).status_code, (403, 409))
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.FINISHING)

    def test_printer_cannot_self_approve_via_service(self):
        # Defence in depth (access audit): even if some caller reaches the
        # service directly, the printer/buyer cannot pass their own work —
        # only the job's broker (or staff) can.
        from jobs.printer_workflow import PrinterWorkflowError, approve_quality_check

        job, _assignment = self._finished()
        for actor in (self.printer, self.buyer, self.other_printer):
            with self.assertRaises(PrinterWorkflowError):
                approve_quality_check(job_id=job.id, actor=actor)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.FINISHING)
        self.assertTrue(approve_quality_check(job_id=job.id, actor=self.manager))

    def test_unfinished_work_and_an_open_issue_cannot_be_approved(self):
        job = self._job()
        assignment = self._assignment(job)
        for _ in range(3):
            self._post(assignment)
        self.assertEqual(self._approve(job).status_code, 409)
        for _ in range(7):
            self._post(assignment)
        ManagedJob.objects.filter(pk=job.pk).update(exception_status=ManagedJobExceptionStatus.PRODUCTION_ISSUE)
        self.assertEqual(self._approve(job).status_code, 400)

    def test_work_sent_back_is_checked_again(self):
        job, assignment = self._finished()
        manager = self._staff_manager()
        self.api.force_authenticate(manager)
        back = self.api.post(
            f"/api/managed-jobs/{job.id}/problem/", {"action": "print_again", "note": "Too dark"}, format="json"
        )
        self.assertEqual(back.status_code, 200, back.content)
        self.assertFalse(
            Notification.objects.filter(user=manager, action_key="pass_qc", resolved_at__isnull=True).exists()
        )
        self.assertEqual(self._approve(job).status_code, 409)
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(8):
                self._post(assignment)
        self.assertEqual(
            Notification.objects.filter(user=manager, template_key="quality_check_needed").count(), 2
        )
        self.assertEqual(self._approve(job).status_code, 200)

    def test_the_printer_can_undo_until_the_manager_decided(self):
        job, assignment = self._finished()
        self.assertEqual(self._undo(assignment).status_code, 200)
        self.assertFalse(
            Notification.objects.filter(user=self.manager, action_key="pass_qc", resolved_at__isnull=True).exists()
        )
        self.assertEqual(self._approve(job).status_code, 409)
        self._post(assignment)
        self.assertEqual(self._approve(job).status_code, 200)
        self.assertFalse(build_printer_progress(JobAssignment.objects.get(pk=assignment.pk))["can_undo"])
        self.assertEqual(self._undo(assignment).status_code, 400)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.READY)

    def test_without_a_manager_the_printer_checks_and_sends(self):
        job = self._job()
        ManagedJob.objects.filter(pk=job.pk).update(broker=None)
        assignment = self._assignment(ManagedJob.objects.get(pk=job.pk))
        for _ in range(10):
            self.assertEqual(self._post(assignment).status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.READY)
        self.assertEqual(self._send(job, self.printer).status_code, 200)
