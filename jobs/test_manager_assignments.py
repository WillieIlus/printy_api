"""Manager choice/switch feature tests (law 52-58)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from api.test_manager_recommendations import _seed_market_pricing
from jobs.manager_assignments import (
    ManagerAssignmentError,
    assign_manager,
    choose_for_me,
    switch_manager,
)
from jobs.manager_response_stats import manager_response_stats
from jobs.models import JobManagerAssignment, ManagedJob
from quotes.acceptance import accept_quote_for_payment
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import (
    EmailOutbox,
    ManagerCalculatorQuote,
    Quote,
    QuoteRequest,
)
from shops.models import Shop


FULL_NAME = "Zawadi Mwangi"
EMAIL = "zawadi.mwangi@example.test"
PHONE = "+254722123456"


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    EMAIL_OUTBOX_AUTO_SEND=False,
    PRINTY_RECOMMENDED_MANAGERS_CACHE_SECONDS=0,
)
class ManagerAssignmentTestCase(TestCase):
    def setUp(self):
        _seed_market_pricing()
        self.manager_counter = 0
        self.client_user = User.objects.create_user(
            email=EMAIL,
            password="pass",
            role=User.Role.CLIENT,
            name=FULL_NAME,
        )
        client_profile, _ = UserProfile.objects.get_or_create(user=self.client_user)
        client_profile.phone = PHONE
        client_profile.phone_normalized = "254722123456"
        client_profile.save(
            update_fields=["phone", "phone_normalized", "updated_at"]
        )
        self.manager1 = self._manager("Manager One")
        self.manager2 = self._manager("Manager Two")
        self.manager3 = self._manager("Manager Three")
        self.manager4 = self._manager("Manager Four")
        self.job = self._job()

    def _manager(
        self,
        name,
        *,
        verified=True,
        accepts_new_jobs=True,
        max_concurrent_jobs=3,
        email=None,
    ):
        self.manager_counter += 1
        user = User.objects.create_user(
            email=email or f"manager{self.manager_counter}@example.test",
            password="pass",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name=name,
        )
        UserProfile.objects.create(
            user=user,
            public_display_name=name,
            manager_verified=verified,
            manager_verified_at=timezone.now() if verified else None,
            manager_public_opt_in=True,
            manager_speciality="Same-day cards",
            accepts_new_jobs=accepts_new_jobs,
            max_concurrent_jobs=max_concurrent_jobs,
        )
        return user

    def _payload(self):
        return {
            "product_type": "business_card",
            "quantity": 100,
            "finished_size": "90x55mm",
            "requested_paper_category": "gloss",
            "requested_gsm": 300,
            "print_sides": "SIMPLEX",
            "color_mode": "COLOR",
            "turnaround_hours": 200,
        }

    def _job(self, *, client=None, phone=PHONE):
        self._job_counter = getattr(self, "_job_counter", 0) + 1
        client = client or self.client_user
        qr = QuoteRequest.objects.create(
            created_by=client,
            on_behalf_of=client,
            customer_name=FULL_NAME,
            customer_email=EMAIL,
            customer_phone=phone,
            status=QuoteStatus.SUBMITTED,
            request_reference=f"QR-TEST-{self._job_counter:03d}",
            request_snapshot=self._payload(),
        )
        return ManagedJob.objects.create(
            client=client,
            source_quote_request=qr,
            title="Business cards",
        )

    def _assign_direct(
        self,
        job,
        manager,
        *,
        status=JobManagerAssignment.Status.PENDING,
        deadline_delta=timedelta(minutes=30),
        assigned_delta=timedelta(minutes=0),
        responded_at=None,
        voided_at=None,
        voided_reason=None,
    ):
        now = timezone.now()
        assignment = JobManagerAssignment.objects.create(
            job=job,
            manager=manager,
            status=status,
            assigned_at=now + assigned_delta,
            deadline_at=now + deadline_delta,
            responded_at=responded_at,
            voided_at=voided_at,
            voided_reason=voided_reason,
            assigned_by=JobManagerAssignment.AssignedBy.CLIENT,
        )
        job.broker = manager
        job.save(update_fields=["broker", "updated_at"])
        return assignment

    def _api(self, user=None):
        api = APIClient()
        if user is not None:
            api.force_authenticate(user=user)
        return api

    def _url(self, job, suffix, *, prefix="jobs"):
        return f"/api/{prefix}/{job.pk}/{suffix}/"

    # --- choose / options -------------------------------------------------
    def test_choose_for_me_picks_same_manager_as_homepage_recommendation(self):
        homepage = APIClient().post(
            "/api/public/recommended-managers/",
            self._payload(),
            format="json",
        )
        self.assertEqual(homepage.status_code, 200)
        recommended = homepage.json()["tiers"]["standard"]["managers"][0]
        self.assertTrue(recommended["recommended"])

        response = self._api(self.client_user).post(
            self._url(self.job, "choose-for-me"), {}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["assigned_by"], "printy_auto")
        self.assertEqual(
            body["assignment"]["manager_id"],
            UserProfile.objects.get(public_id=recommended["public_id"]).user_id,
        )

    def test_options_exclude_unverified_and_previously_voided_managers(self):
        unverified = self._manager("Unverified Manager", verified=False)
        self._assign_direct(
            self.job,
            self.manager2,
            status=JobManagerAssignment.Status.VOIDED,
            voided_at=timezone.now(),
            voided_reason="no_response",
        )
        response = self._api(self.client_user).get(
            self._url(self.job, "manager-options")
        )
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()["results"]
        ids = {row["id"] for row in rows}
        self.assertNotIn(unverified.id, ids)
        self.assertNotIn(self.manager2.id, ids)
        self.assertIn(self.manager1.id, ids)
        self.assertTrue(all(row["verified"] is True for row in rows))
        for row in rows:
            for key in (
                "id",
                "display_name",
                "photo",
                "verified",
                "availability",
                "ready_by",
                "estimated_buyer_price",
                "job_count",
                "on_time_pct",
            ):
                self.assertIn(key, row)

    def test_assign_manager_client_pick_sets_assigned_by_client(self):
        response = self._api(self.client_user).post(
            self._url(self.job, "assign-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["assigned_by"], "client")
        self.assertEqual(body["manager_id"], self.manager2.id)

    # --- switch eligibility ----------------------------------------------
    def test_switch_blocked_before_deadline(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=timedelta(minutes=10)
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "response_window_open")
        self.assertEqual(
            JobManagerAssignment.objects.filter(
                job=self.job, status=JobManagerAssignment.Status.PENDING
            ).count(),
            1,
        )

    def test_switch_allowed_after_deadline_voids_previous(self):
        old = self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        old.refresh_from_db()
        self.assertEqual(old.status, JobManagerAssignment.Status.VOIDED)
        self.assertEqual(old.voided_reason, "no_response")
        self.assertIsNotNone(old.voided_at)
        new = JobManagerAssignment.objects.get(
            job=self.job, status=JobManagerAssignment.Status.PENDING
        )
        self.assertEqual(new.manager_id, self.manager2.id)
        self.assertEqual(new.assigned_by, "client")
        self.assertGreater(new.deadline_at, timezone.now())
        self.job.refresh_from_db()
        self.assertEqual(self.job.broker_id, self.manager2.id)

    def test_switch_allowed_after_decline_immediately(self):
        old = self._assign_direct(
            self.job,
            self.manager1,
            status=JobManagerAssignment.Status.DECLINED,
            deadline_delta=timedelta(minutes=25),
            responded_at=timezone.now(),
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        old.refresh_from_db()
        self.assertEqual(old.status, JobManagerAssignment.Status.VOIDED)
        self.assertEqual(old.voided_reason, "declined")
        self.assertEqual(
            JobManagerAssignment.objects.get(
                job=self.job, status=JobManagerAssignment.Status.PENDING
            ).manager_id,
            self.manager2.id,
        )

    def test_manager_decline_endpoint_marks_assignment_declined(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=timedelta(minutes=25)
        )
        response = self._api(self.manager1).post(
            self._url(self.job, "manager-assignment/decline"),
            {"reason": "Cannot take this one"},
            format="json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["status"], "declined")
        self.assertIsNotNone(response.json()["responded_at"])
        # Switch is immediately allowed without waiting for the deadline.
        switched = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(switched.status_code, 200, switched.content)

    def test_switch_blocked_after_accept(self):
        self._assign_direct(
            self.job,
            self.manager1,
            status=JobManagerAssignment.Status.ACCEPTED,
            deadline_delta=-timedelta(minutes=5),
            responded_at=timezone.now() - timedelta(minutes=10),
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "manager_already_responded")

    def test_switch_blocked_after_quote(self):
        self._assign_direct(
            self.job,
            self.manager1,
            status=JobManagerAssignment.Status.QUOTED,
            deadline_delta=-timedelta(minutes=5),
            responded_at=timezone.now() - timedelta(minutes=10),
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "manager_already_responded")

    def test_switch_blocked_after_payment(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        self.job.payment_status = "confirmed"
        self.job.save(update_fields=["payment_status", "updated_at"])
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "job_already_paid")

    @override_settings(MAX_MANAGER_SWITCHES_PER_JOB=2)
    def test_switch_blocked_at_switch_limit(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        api = self._api(self.client_user)
        first = api.post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(first.status_code, 200, first.content)
        JobManagerAssignment.objects.filter(
            job=self.job, status=JobManagerAssignment.Status.PENDING
        ).update(deadline_at=timezone.now() - timedelta(minutes=1))
        second = api.post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager3.id},
            format="json",
        )
        self.assertEqual(second.status_code, 200, second.content)
        JobManagerAssignment.objects.filter(
            job=self.job, status=JobManagerAssignment.Status.PENDING
        ).update(deadline_at=timezone.now() - timedelta(minutes=1))
        third = api.post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager4.id},
            format="json",
        )
        self.assertEqual(third.status_code, 409)
        self.assertEqual(third.json()["code"], "switch_limit_reached")

    def test_switch_blocked_for_manager_added_client(self):
        added_client = User.objects.create_user(
            email="added-client@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Added Client",
        )
        profile, _ = UserProfile.objects.get_or_create(user=added_client)
        profile.origin_manager = self.manager1
        profile.save(update_fields=["origin_manager", "updated_at"])
        job = self._job(client=added_client)
        self._assign_direct(
            job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        response = self._api(added_client).post(
            self._url(job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "manager_added_client_exempt")

    # --- quotes voided ----------------------------------------------------
    def test_previous_quote_voided_and_not_payable_after_switch(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        shop = Shop.objects.first()
        quote = Quote.objects.create(
            quote_request=self.job.source_quote_request,
            shop=shop,
            created_by=self.manager1,
            status=QuoteOfferStatus.SENT,
            client_quote_status="sent",
            total=Decimal("1000.00"),
            sent_at=timezone.now(),
        )
        calc = ManagerCalculatorQuote.objects.create(
            manager=self.manager1,
            shop=shop,
            quote_request=self.job.source_quote_request,
            quote=quote,
            status=ManagerCalculatorQuote.Status.SENT,
            client_price=Decimal("1000.00"),
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        quote.refresh_from_db()
        calc.refresh_from_db()
        self.assertEqual(quote.status, QuoteOfferStatus.DECLINED)
        self.assertEqual(quote.client_quote_status, "voided")
        self.assertEqual(calc.status, ManagerCalculatorQuote.Status.VOIDED)
        with self.assertRaises(ValidationError):
            accept_quote_for_payment(
                quote=quote, accepted_by=self.client_user
            )
        accept = self._api(self.client_user).post(
            f"/api/quote-requests/{self.job.source_quote_request_id}/accept/",
            {"sent_quote_id": quote.id},
            format="json",
        )
        self.assertEqual(accept.status_code, 400)

    # --- single active assignment ----------------------------------------
    def test_only_one_active_assignment_per_job(self):
        first = self._assign_direct(
            self.job, self.manager1, deadline_delta=timedelta(minutes=30)
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                JobManagerAssignment.objects.create(
                    job=self.job,
                    manager=self.manager2,
                    status=JobManagerAssignment.Status.PENDING,
                    assigned_at=timezone.now(),
                    deadline_at=timezone.now() + timedelta(minutes=30),
                    assigned_by=JobManagerAssignment.AssignedBy.CLIENT,
                )
        self.assertEqual(first.status, JobManagerAssignment.Status.PENDING)
        self.assertEqual(
            JobManagerAssignment.objects.filter(
                job=self.job,
                status__in=JobManagerAssignment.ACTIVE_STATUSES,
            ).count(),
            1,
        )
        # A repeated direct assignment to the same active manager is idempotent.
        again = self._api(self.client_user).post(
            self._url(self.job, "assign-manager"),
            {"manager_id": self.manager1.id},
            format="json",
        )
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["created"])
        self.assertEqual(
            JobManagerAssignment.objects.filter(
                job=self.job,
                status__in=JobManagerAssignment.ACTIVE_STATUSES,
            ).count(),
            1,
        )

    # --- guest + roles ----------------------------------------------------
    def test_guest_authorization_uses_track_job_phone_mechanism(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        guest = APIClient()
        wrong = guest.post(
            self._url(self.job, "switch-manager") + "?phone=0700000000",
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(wrong.status_code, 403)
        ok = guest.post(
            self._url(self.job, "switch-manager") + "?phone=0722123456",
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_guest_authorization_by_job_code_path(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        code = self.job.source_quote_request.request_reference
        guest = APIClient()
        response = guest.post(
            f"/api/jobs/{code}/switch-manager/?phone=0722123456",
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_non_owner_manager_and_printer_get_403(self):
        other_client = User.objects.create_user(
            email="other-client@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Other Client",
        )
        printer = User.objects.create_user(
            email="printer@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
            name="Printer",
        )
        for user in (other_client, self.manager2, printer):
            job = self._job()
            self._assign_direct(
                job, self.manager1, deadline_delta=-timedelta(minutes=5)
            )
            response = self._api(user).post(
                self._url(job, "switch-manager"),
                {"manager_id": self.manager2.id},
                format="json",
            )
            self.assertEqual(response.status_code, 403, user)
            results = self._api(user).get(self._url(job, "manager-options"))
            self.assertEqual(results.status_code, 403, user)

    # --- stats + command --------------------------------------------------
    @override_settings(MIN_JOBS_FOR_PUBLIC_ONTIME=3)
    def test_no_response_vs_switched_by_client_counted_correctly(self):
        now = timezone.now()
        # Switch is neutral: not counted as a miss or in the denominator.
        job_a = self._job()
        self._assign_direct(
            job_a,
            self.manager2,
            status=JobManagerAssignment.Status.SWITCHED_BY_CLIENT,
            deadline_delta=-timedelta(minutes=5),
        )
        job_b = self._job()
        self._assign_direct(
            job_b, self.manager2, status=JobManagerAssignment.Status.NO_RESPONSE
        )
        job_c = self._job()
        self._assign_direct(
            job_c,
            self.manager2,
            status=JobManagerAssignment.Status.NO_RESPONSE,
        )
        stats = manager_response_stats(self.manager2)
        self.assertEqual(stats["no_response_count"], 2)
        self.assertEqual(stats["switched_by_client_count"], 1)
        self.assertEqual(stats["on_time_pct"], 0.0)

    @override_settings(MIN_JOBS_FOR_PUBLIC_ONTIME=5)
    def test_on_time_pct_null_below_min_jobs_for_public_ontime(self):
        UserProfile.objects.filter(user=self.manager2).update(max_concurrent_jobs=20)
        for _ in range(4):
            job = self._job()
            self._assign_direct(
                job,
                self.manager2,
                status=JobManagerAssignment.Status.NO_RESPONSE,
            )
        stats = manager_response_stats(self.manager2)
        self.assertIsNone(stats["on_time_pct"])
        options = self._api(self.client_user).get(
            self._url(self.job, "manager-options")
        )
        self.assertEqual(options.status_code, 200)
        row = next(r for r in options.json()["results"] if r["id"] == self.manager2.id)
        self.assertIsNone(row["on_time_pct"])
        with override_settings(MIN_JOBS_FOR_PUBLIC_ONTIME=4):
            stats = manager_response_stats(self.manager2)
            self.assertEqual(stats["on_time_pct"], 0.0)
            options = self._api(self.client_user).get(
                self._url(self.job, "manager-options")
            )
            row = next(
                r for r in options.json()["results"] if r["id"] == self.manager2.id
            )
            self.assertEqual(row["on_time_pct"], 0.0)

    def test_flag_overdue_assignments_command(self):
        old = self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        self.assertEqual(old.status, JobManagerAssignment.Status.PENDING)
        call_command("flag_overdue_assignments")
        old.refresh_from_db()
        self.assertEqual(old.status, JobManagerAssignment.Status.NO_RESPONSE)

    # --- notifications + privacy -----------------------------------------
    def test_notifications_use_email_outbox_without_client_contact(self):
        self._assign_direct(
            self.job, self.manager1, deadline_delta=-timedelta(minutes=5)
        )
        response = self._api(self.client_user).post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        old_mail = EmailOutbox.objects.get(
            recipient=self.manager1,
            context__kind="manager_assignment_voided",
        )
        self.assertIn("You missed the response window for job", old_mail.body)
        self.assertIn("the client moved to another manager", old_mail.body)
        new_mail = EmailOutbox.objects.get(
            recipient=self.manager2,
            context__kind="manager_assignment_request",
        )
        self.assertIn("Respond by:", new_mail.body)
        for mail in (old_mail, new_mail):
            blob = f"{mail.subject} {mail.body}".lower()
            self.assertNotIn("mwangi", blob)
            self.assertNotIn(EMAIL.lower(), blob)
            self.assertNotIn("254722123456", blob)

    def test_no_contact_or_shop_or_cost_data_in_any_response_payload(self):
        api = self._api(self.client_user)
        assert_clean = self._assert_clean_payload
        options = api.get(self._url(self.job, "manager-options"))
        self.assertEqual(options.status_code, 200)
        assert_clean(options.json())
        chosen = api.post(self._url(self.job, "choose-for-me"), {}, format="json")
        self.assertEqual(chosen.status_code, 200)
        assert_clean(chosen.json())
        JobManagerAssignment.objects.filter(
            job=self.job, status=JobManagerAssignment.Status.PENDING
        ).update(deadline_at=timezone.now() - timedelta(minutes=1))
        switched = api.post(
            self._url(self.job, "switch-manager"),
            {"manager_id": self.manager2.id},
            format="json",
        )
        self.assertEqual(switched.status_code, 200)
        assert_clean(switched.json())

    def _assert_clean_payload(self, payload):
        blob = str(payload)
        lowered = blob.lower()
        for forbidden in (
            FULL_NAME.lower(),
            "mwangi",
            EMAIL.lower(),
            "254722123456",
            "+254722123456",
            "recommendation shop",
            "recommendation-shop",
            "production_cost",
            "printy_fee",
            "broker_payout",
            "shop_payout",
            "shop_id",
            "shop_slug",
            "customer_phone",
            "customer_email",
        ):
            self.assertNotIn(forbidden, lowered)
