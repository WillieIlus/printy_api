"""FIX 3 Part C — finishing options from every snapshot shape + event timestamps."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from jobs.buyer_tracking import build_tracked_job, finishing_labels
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.finishing import finishing_labels as shared_finishing_labels
from jobs.models import JobAssignment, JobEvent, ManagedJob
from jobs.printer_workflow import stage_plan
from jobs.timing_services import record_job_event
from quotes.models import QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FinishingStageFixTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="fix3-buyer@example.test", password="pass", role=User.Role.CLIENT
        )
        self.manager = User.objects.create_user(
            email="fix3-manager@example.test", password="pass", role=User.Role.PARTNER
        )
        self.printer = User.objects.create_user(
            email="fix3-printer@example.test", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.printer, name="Fix3 Press", slug="fix3-press", is_active=True
        )

    def _job(self, *, quote_request=None, status=ManagedJobStatus.PAYMENT_CONFIRMED, **kwargs):
        defaults = {
            "title": "Fix3 job",
            "client": self.buyer,
            "created_by": self.buyer,
            "broker": self.manager,
            "assigned_shop": self.shop,
            "source_quote_request": quote_request,
            "status": status,
            "payment_status": ManagedJobPaymentStatus.CONFIRMED,
            "client_total": Decimal("2500.00"),
            "payment_confirmed_at": timezone.now(),
            "due_date": timezone.now() + timedelta(hours=80),
        }
        defaults.update(kwargs)
        return ManagedJob.objects.create(**defaults)

    def _get_tracked(self):
        self.api.force_authenticate(self.buyer)
        response = self.api.get("/api/dashboard/client/tracked-jobs/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["results"][0]

    def test_shared_helper_reads_root_and_calculator_inputs_normalised_and_deduped(self):
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            customer_name="Fix3 Buyer",
            request_snapshot={
                "lamination": "matt-lamination",
                "calculator_inputs": {
                    "lamination": "Matt lamination",
                    "cover_lamination_mode": "both",
                    "finishings": [
                        {"label": "Cutting"},
                        {"name": "cutting"},
                        {"slug": "gloss-lamination"},
                    ],
                },
            },
        )
        job = self._job(quote_request=quote_request)
        labels = finishing_labels(job)
        self.assertEqual(labels, shared_finishing_labels(job))
        self.assertEqual(
            labels,
            ["Matt lamination", "Cutting", "Gloss lamination", "Cover lamination"],
        )

    def test_lamination_only_under_calculator_inputs_creates_printer_and_buyer_finishing(self):
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            customer_name="Fix3 Buyer",
            request_snapshot={"calculator_inputs": {"lamination": "matt-lamination"}},
        )
        job = self._job(
            quote_request=quote_request,
            status=ManagedJobStatus.READY,
            ready_at=timezone.now() - timedelta(minutes=5),
            production_started_at=timezone.now() - timedelta(hours=2),
        )
        assignment = JobAssignment.objects.create(
            managed_job=job, assigned_shop=self.shop, status="accepted"
        )
        plan = stage_plan(assignment=assignment)
        finishing_plans = [step for step in plan if step.key.startswith("finishing:")]
        self.assertEqual(len(finishing_plans), 1)
        self.assertEqual(finishing_plans[0].key, "finishing:matt-lamination")
        self.assertEqual(finishing_plans[0].label, "Matt lamination")

        t_start_early = timezone.now() - timedelta(hours=1, minutes=30)
        t_start_late = timezone.now() - timedelta(hours=1, minutes=20)
        t_complete_early = timezone.now() - timedelta(hours=1)
        t_complete_late = timezone.now() - timedelta(minutes=45)
        record_job_event(
            managed_job=job,
            stage="production",
            event=JobEvent.STAGE_STARTED,
            actor=self.printer,
            actor_role="printer",
            source=JobEvent.SOURCE_PRINTER,
            occurred_at=t_start_early,
            metadata={"printer_stage": "finishing:matt-lamination", "printer_action": "started"},
        )
        record_job_event(
            managed_job=job,
            stage="production",
            event=JobEvent.STAGE_STARTED,
            actor=self.printer,
            actor_role="printer",
            source=JobEvent.SOURCE_PRINTER,
            occurred_at=t_start_late,
            metadata={"printer_stage": "finishing:matt-lamination:2", "printer_action": "started"},
        )
        record_job_event(
            managed_job=job,
            stage="production",
            event=JobEvent.STAGE_COMPLETED,
            actor=self.printer,
            actor_role="printer",
            source=JobEvent.SOURCE_PRINTER,
            occurred_at=t_complete_early,
            metadata={"printer_stage": "finishing:matt-lamination", "printer_action": "completed"},
        )
        record_job_event(
            managed_job=job,
            stage="production",
            event=JobEvent.STAGE_COMPLETED,
            actor=self.printer,
            actor_role="printer",
            source=JobEvent.SOURCE_PRINTER,
            occurred_at=t_complete_late,
            metadata={"printer_stage": "finishing:matt-lamination:2", "printer_action": "completed"},
        )

        row = self._get_tracked()
        stages = {stage["key"]: stage for stage in row["stages"]}
        self.assertIn("finishing", stages)
        self.assertEqual(stages["finishing"]["status"], "done")
        self.assertEqual(stages["finishing"]["started_at"], t_start_early.isoformat())
        self.assertEqual(stages["finishing"]["completed_at"], t_complete_late.isoformat())
        self.assertEqual(row["stage_count"], 7)
        self.assertEqual([step["label"] for step in row["finishing_steps"]], ["Matt lamination"])
        self.assertEqual(row["finishing_steps"][0]["started_at"], t_start_early.isoformat())
        self.assertEqual(row["finishing_steps"][0]["completed_at"], t_complete_late.isoformat())

    def test_job_without_finishing_has_six_stages_and_no_finishing_step(self):
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            customer_name="Fix3 Buyer",
            request_snapshot={"calculator_inputs": {"lamination": "none", "finishings": []}},
        )
        job = self._job(quote_request=quote_request)
        assignment = JobAssignment.objects.create(
            managed_job=job, assigned_shop=self.shop, status="pending"
        )
        plan = stage_plan(assignment=assignment)
        self.assertFalse([step for step in plan if step.key.startswith("finishing:")])

        row = self._get_tracked()
        self.assertEqual(
            [stage["label"] for stage in row["stages"]],
            [
                "Payment received",
                "Artwork check",
                "Printing",
                "Quality check",
                "Out for delivery",
                "Delivered",
            ],
        )
        self.assertNotIn("finishing", [stage["key"] for stage in row["stages"]])
        self.assertEqual(row["stage_count"], 6)
        self.assertEqual(row["finishing_steps"], [])
        self.assertEqual(row["stages"][0]["status"], "done")
        self.assertEqual(row["stages"][1]["status"], "current")
        self.assertEqual(row["stages"][2]["status"], "upcoming")
        self.assertEqual(row["stages"][3]["status"], "upcoming")
        self.assertEqual(row["stages"][4]["status"], "upcoming")
        self.assertEqual(row["stages"][5]["status"], "upcoming")
