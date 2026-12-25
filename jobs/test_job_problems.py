"""The manager handles a problem: production continues, print again, deliver again."""

from accounts.models import UserProfile
from jobs.choices import JobAssignmentStatus, ManagedJobExceptionStatus, ManagedJobStatus
from jobs.models import JobAssignment, ManagedJob
from jobs.printer_workflow import build_printer_progress
from jobs.test_printer_stage_advance import PrinterStageAdvanceTests as Base
from notifications.models import Notification


class JobProblemTests(Base):
    # Only the fixtures are shared; the inherited tests already run in their own class.
    for _name in [name for name in dir(Base) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        UserProfile.objects.update_or_create(
            user=self.manager, defaults={"manager_verified": True, "broker_profile_active": True}
        )

    def _problem(self, job, action, note="", user=None):
        self.api.force_authenticate(user or self.manager)
        with self.captureOnCommitCallbacks(execute=True):
            return self.api.post(f"/api/managed-jobs/{job.id}/problem/", {"action": action, "note": note}, format="json")

    def _card(self, job, user):
        self.api.force_authenticate(user)
        return self.api.get(f"/api/managed-jobs/{job.id}/card/").json()["jobs"][0]

    def _printed(self):
        job = self._job()
        assignment = self._assignment(job)
        for _ in range(12):
            if build_printer_progress(assignment)["next_action"].get("action") in (None, "none", ""):
                break
            self.assertEqual(self._post(assignment).status_code, 200)
            assignment = JobAssignment.objects.get(pk=assignment.pk)
        self.assertEqual(self._approve(job).status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.READY)
        return job, JobAssignment.objects.get(pk=assignment.pk)

    def _keys(self, user):
        return list(Notification.objects.filter(user=user).values_list("template_key", flat=True))

    def test_print_again_returns_the_job_to_the_printer(self):
        job, assignment = self._printed()
        self.assertEqual(self._problem(job, "print_again").status_code, 400)  # a reason is needed
        response = self._problem(job, "print_again", "Colours too dark on the back")
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        assignment = JobAssignment.objects.get(pk=assignment.pk)
        self.assertEqual((job.status, assignment.status), (ManagedJobStatus.ASSIGNED, JobAssignmentStatus.ACCEPTED))
        self.assertIsNone(job.ready_at)
        self.assertEqual(build_printer_progress(assignment)["next_action"]["label"], "Start printing")
        self.assertEqual(self._card(job, self.printer)["problem"]["note"], "Colours too dark on the back")
        self.assertIsNone(self._card(job, self.buyer)["problem"])
        self.assertIn("sent_back_to_print", self._keys(self.printer))
        # The second run goes through every step again, and then nothing is open.
        for _ in range(8):
            self._post(assignment)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.FINISHING)
        self.assertEqual(self._approve(job).status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, ManagedJobStatus.READY)
        self.assertIsNone(self._card(job, self.manager)["problem"])

    def test_reported_issue_is_shown_to_the_manager_and_can_be_closed(self):
        job = self._job()
        assignment = self._assignment(job)
        self._post(assignment)
        self.api.force_authenticate(self.printer)
        self.api.post(f"/api/job-assignments/{assignment.id}/report-issue/", {"note": "Paper is late"}, format="json")
        problem = self._card(job, self.manager)["problem"]
        self.assertEqual((problem["kind"], problem["note"]), ("production", "Paper is late"))
        self.assertIsNone(self._card(job, self.buyer)["problem"])
        self.assertEqual(self._problem(job, "continue").status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.exception_status, ManagedJobExceptionStatus.CLEAR)
        self.assertFalse(job.production_issue_flag or job.ops_review_required)
        self.assertIsNone(self._card(job, self.manager)["problem"])
        self.assertEqual(self._problem(job, "continue").status_code, 400)

    def test_failed_delivery_goes_out_again_with_the_same_code(self):
        job, _ = self._printed()
        self.assertEqual(self._problem(job, "delivery_failed", "Nobody home").status_code, 400)
        self.api.force_authenticate(self.manager)
        self.api.post(f"/api/managed-jobs/{job.id}/delivery/mark-delivered/", {"handover_code": "ABC234"}, format="json")
        self.assertEqual(self._problem(job, "delivery_failed", "Nobody home").status_code, 200)
        self.assertEqual(self._card(job, self.buyer)["problem"]["note"], "Nobody home")
        self.assertEqual(self._problem(job, "delivery_failed", "Again").status_code, 400)
        self.assertEqual(self._problem(job, "deliver_again").status_code, 200)
        self.assertIsNone(self._card(job, self.buyer)["problem"])
        self.assertIn("delivery_failed", self._keys(self.buyer))
        self.assertIn("delivery_rearranged", self._keys(self.buyer))
        self.api.force_authenticate(self.buyer)
        done = self.api.post(f"/api/managed-jobs/{job.id}/delivery/confirm/", {"handover_code": "ABC234"}, format="json")
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(ManagedJob.objects.get(pk=job.pk).status, ManagedJobStatus.COMPLETED)

    def test_nobody_else_decides_and_a_dispute_stops_it(self):
        job, _ = self._printed()
        for user in (self.printer, self.buyer, self.other_printer):
            self.assertEqual(self._problem(job, "print_again", "x", user=user).status_code, 404)
        ManagedJob.objects.filter(pk=job.pk).update(dispute_open=True)
        self.assertEqual(self._problem(job, "print_again", "x").status_code, 400)

    def test_a_dispute_pauses_the_printer_until_it_is_resolved(self):
        job = self._job()
        assignment = self._assignment(job)
        self._post(assignment)
        self.api.force_authenticate(self.buyer)
        opened = self.api.post(f"/api/managed-jobs/{job.id}/dispute/", {"reason": "Please cancel"}, format="json")
        self.assertEqual(opened.status_code, 201, opened.content)
        assignment = JobAssignment.objects.get(pk=assignment.pk)
        before = assignment.status
        self.assertEqual(self._post(assignment).status_code, 400)
        self.api.force_authenticate(self.printer)
        for step in ("undo", "mark-in-production", "mark-finishing", "mark-ready", "report-issue"):
            response = self.api.post(f"/api/job-assignments/{assignment.id}/{step}/", {"note": "x"}, format="json")
            self.assertEqual(response.status_code, 400, step)
        job.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual((job.status, job.dispute_open, assignment.status), (ManagedJobStatus.DISPUTED, True, before))
        row = next(item for item in self._rows() if item["id"] == assignment.id)
        self.assertEqual((row["next_allowed_actions"], row["printer_action"]["label"], row["can_undo"]), ([], "", False))
        # Once Printy dismisses it, the job goes on where it stopped.
        admin = self.other_printer
        admin.is_staff = admin.is_superuser = True
        admin.save()
        self.api.force_authenticate(admin)
        resolved = self.api.post(f"/api/admin/disputes/{job.id}/resolve/", {"resolution": "dismiss"}, format="json")
        self.assertEqual(resolved.status_code, 200, resolved.content)
        self.assertEqual(self._post(assignment).status_code, 200)

    def _rows(self):
        self.api.force_authenticate(self.printer)
        data = self.api.get("/api/shop/assignments/").json()
        return data["results"] if isinstance(data, dict) else data
