"""Law 7.2 artwork-is-a-workflow-step and law 7.7 track-job lookups."""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from jobs.artwork_workflow import (
    PAYMENT_BLOCK_AWAITING_APPROVAL,
    PAYMENT_BLOCK_AWAITING_MANAGER,
    PAYMENT_BLOCK_UPLOAD,
    artwork_payment_block_reason,
    artwork_satisfied,
    manager_approve_artwork,
)
from jobs.assignment_services import accept_assignment, mark_assignment_in_production
from jobs.choices import JobFileType, ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import JobAssignment, JobEvent, JobFile, ManagedJob
from jobs.services.dispatch import dispatch_job_to_shop
from pricing.models import PlatformFeePolicy
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import ProductionOption, Quote, QuoteFinancialSplit, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ArtworkWorkflowLaw72TestCase(TestCase):
    def setUp(self):
        self.api_client = APIClient()
        self.client_user = User.objects.create_user(
            email="law72-client@example.com",
            password="pass12345",
            role=User.Role.CLIENT,
        )
        self.other_client = User.objects.create_user(
            email="law72-other-client@example.com",
            password="pass12345",
            role=User.Role.CLIENT,
        )
        self.manager = User.objects.create_user(
            email="law72-manager@example.com",
            password="pass12345",
            role=User.Role.PARTNER,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        self.other_manager = User.objects.create_user(
            email="law72-other-manager@example.com",
            password="pass12345",
            role=User.Role.PARTNER,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        for manager in (self.manager, self.other_manager):
            profile, _ = UserProfile.objects.get_or_create(user=manager)
            profile.manager_verified = True
            profile.broker_profile_active = True
            profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        self.shop_owner = User.objects.create_user(
            email="law72-shop@example.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Law 72 Shop",
            slug="law-72-shop",
            is_active=True,
        )
        self.policy = PlatformFeePolicy.objects.create(
            name="Law 72 policy",
            printer_fee_rate=Decimal("0.0000"),
            broker_margin_fee_rate=Decimal("0.0000"),
            is_active=True,
        )
        self.managed_job = self._managed_job()

    def _managed_job(self) -> ManagedJob:
        quote_request = QuoteRequest.objects.create(
            created_by=self.client_user,
            assigned_manager=self.manager,
            customer_name="Law 72 Client",
            customer_email=self.client_user.email,
            customer_phone="+254711222333",
            status=QuoteStatus.CLOSED,
        )
        production_option = ProductionOption.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            production_cost=Decimal("1000.00"),
            created_by=self.manager,
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            production_option=production_option,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            total=Decimal("1500.00"),
        )
        QuoteFinancialSplit.objects.create(
            quote=quote,
            policy_used=self.policy,
            production_option=production_option,
            production_cost=Decimal("1000.00"),
            broker_client_price=Decimal("1500.00"),
            gross_margin=Decimal("500.00"),
            printer_side_fee=Decimal("0.00"),
            broker_margin_fee=Decimal("0.00"),
            printy_fee=Decimal("0.00"),
            shop_payout=Decimal("1000.00"),
            broker_payout=Decimal("500.00"),
            client_total=Decimal("1500.00"),
            max_allowed_client_price=Decimal("5000.00"),
            applied_markup_multiple=Decimal("1.5000"),
        )
        return ManagedJob.objects.create(
            title="Law 72 job",
            source_quote_request=quote_request,
            source_quote=quote,
            client=self.client_user,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=self.client_user,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1500.00"),
            printy_fee=Decimal("0.00"),
            broker_payout=Decimal("500.00"),
        )

    def _workflow(self, user, action, **payload):
        self.api_client.force_authenticate(user=user)
        return self.api_client.post(
            f"/api/managed-jobs/{self.managed_job.id}/artwork/workflow/",
            {"action": action, **payload},
            format="json",
        )

    def _stk_push(self, user=None):
        self.api_client.force_authenticate(user=user or self.client_user)
        return self.api_client.post(
            f"/api/managed-jobs/{self.managed_job.id}/payments/mpesa/stk-push/",
            {"phone_number": "+254700000000"},
            format="json",
        )

    def _upload_artwork(self):
        JobFile.objects.create(
            managed_job=self.managed_job,
            uploaded_by=self.client_user,
            file_type=JobFileType.ARTWORK,
            original_filename="artwork.pdf",
        )

    # --- payment initiation gate (law 7.2) --------------------------------

    def test_payment_initiation_blocked_without_artwork(self):
        response = self._stk_push()

        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["detail"], PAYMENT_BLOCK_UPLOAD)
        self.assertEqual(body["artwork_payment_block_reason"], PAYMENT_BLOCK_UPLOAD)

    def test_payment_initiation_blocked_while_manager_acceptance_pending(self):
        self._workflow(self.client_user, "claim")

        response = self._stk_push()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], PAYMENT_BLOCK_AWAITING_MANAGER)

    def test_uploaded_artwork_needs_manager_approval_then_clears_block(self):
        self._upload_artwork()

        self.assertFalse(artwork_satisfied(self.managed_job))
        self.assertEqual(
            artwork_payment_block_reason(self.managed_job),
            PAYMENT_BLOCK_AWAITING_APPROVAL,
        )
        manager_approve_artwork(managed_job=self.managed_job, actor=self.manager)
        self.managed_job.refresh_from_db()
        self.assertTrue(artwork_satisfied(self.managed_job))
        self.assertIsNone(artwork_payment_block_reason(self.managed_job))
        response = self._stk_push()
        # Past the artwork gate: no pending payment exists yet.
        self.assertEqual(response.json()["detail"], "No pending or processing payment found for this managed job.")

    def test_replacing_approved_artwork_requires_a_new_approval(self):
        self._upload_artwork()
        manager_approve_artwork(managed_job=self.managed_job, actor=self.manager)
        self.assertTrue(artwork_satisfied(self.managed_job))

        JobFile.objects.create(
            managed_job=self.managed_job,
            uploaded_by=self.client_user,
            file_type=JobFileType.ARTWORK,
            original_filename="artwork-v2.pdf",
        )
        self.managed_job.refresh_from_db()
        self.assertFalse(artwork_satisfied(self.managed_job))
        self.assertEqual(
            artwork_payment_block_reason(self.managed_job),
            PAYMENT_BLOCK_AWAITING_APPROVAL,
        )
        response = self._stk_push()
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["detail"], PAYMENT_BLOCK_AWAITING_APPROVAL)

    def test_manager_can_approve_uploaded_artwork_through_the_api(self):
        self._upload_artwork()
        response = self._workflow(self.manager, "manager_approve")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["artwork_workflow"]
        self.assertEqual(payload["review_state"], "approved")
        self.managed_job.refresh_from_db()
        self.assertTrue(artwork_satisfied(self.managed_job))
        self.assertIsNone(artwork_payment_block_reason(self.managed_job))

    def test_buyer_cannot_approve_their_own_artwork(self):
        self._upload_artwork()
        response = self._workflow(self.client_user, "manager_approve")
        self.assertEqual(response.status_code, 403, response.content)

    # --- buyer claim / manager accept (law 7.2) ---------------------------

    def test_manager_accept_clears_payment_block(self):
        self._workflow(self.client_user, "claim")
        response = self._workflow(self.manager, "manager_accept")

        self.assertEqual(response.status_code, 200)
        payload = response.json()["artwork_workflow"]
        self.assertEqual(payload["claim_state"], "accepted")
        self.assertTrue(payload["satisfied"])
        self.assertIsNone(payload["payment_block_reason"])
        self.managed_job.refresh_from_db()
        self.assertTrue(artwork_satisfied(self.managed_job))

    def test_manager_decline_returns_buyer_to_upload_block(self):
        self._workflow(self.client_user, "claim")
        response = self._workflow(self.manager, "manager_decline", reason="No artwork on file.")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["artwork_workflow"]["claim_state"], "declined")
        self.assertEqual(artwork_payment_block_reason(self.managed_job), PAYMENT_BLOCK_UPLOAD)

    def test_manager_can_mark_holds_without_buyer_claim(self):
        response = self._workflow(self.manager, "manager_holds")

        self.assertEqual(response.status_code, 200)
        payload = response.json()["artwork_workflow"]
        self.assertEqual(payload["claim_state"], "accepted")
        self.assertTrue(payload["satisfied"])

    # --- role authorization -------------------------------------------------

    def test_unrelated_client_cannot_claim(self):
        response = self._workflow(self.other_client, "claim")
        self.assertEqual(response.status_code, 403)

    def test_unrelated_manager_cannot_accept(self):
        self._workflow(self.client_user, "claim")
        response = self._workflow(self.other_manager, "manager_accept")
        self.assertEqual(response.status_code, 403)

    def test_buyer_cannot_accept_own_claim(self):
        self._workflow(self.client_user, "claim")
        response = self._workflow(self.client_user, "manager_accept")
        self.assertEqual(response.status_code, 403)

    # --- stage owner (law 6.4) ---------------------------------------------

    def test_stage_owner_is_buyer_then_manager(self):
        from jobs.artwork_workflow import get_artwork_workflow_payload

        self.assertEqual(get_artwork_workflow_payload(self.managed_job)["stage_owner"], "buyer")

        self._workflow(self.client_user, "claim")
        self.managed_job.refresh_from_db()
        self.assertEqual(get_artwork_workflow_payload(self.managed_job)["stage_owner"], "manager")

    # --- printer acknowledgement gates production (law 7.2) ---------------

    def test_manager_holds_production_requires_printer_acknowledgement(self):
        # The printer only sees assigned jobs, so the job goes out first.
        self._workflow(self.manager, "manager_holds")
        assignment = dispatch_job_to_shop(managed_job=self.managed_job, dispatched_by=self.manager)
        ManagedJob.objects.filter(pk=self.managed_job.pk).update(due_date=timezone.now() + timedelta(days=3))
        assignment = accept_assignment(assignment=JobAssignment.objects.get(pk=assignment.pk), actor=self.shop_owner)

        with self.assertRaisesMessage(
            ValueError,
            "The printer must acknowledge they hold the artwork before production can start.",
        ):
            mark_assignment_in_production(assignment=assignment, actor=self.shop_owner)

        ack = self._workflow(self.shop_owner, "printer_acknowledge")
        self.assertEqual(ack.status_code, 200)
        self.assertIsNotNone(ack.json()["artwork_workflow"]["printer_acknowledged_at"])

        assignment = JobAssignment.objects.get(pk=assignment.pk)
        mark_assignment_in_production(assignment=assignment, actor=self.shop_owner)
        self.managed_job.refresh_from_db()
        self.assertEqual(self.managed_job.status, ManagedJobStatus.IN_PRODUCTION)

    def test_printer_confirms_artwork_the_manager_holds_in_the_normal_steps(self):
        self._workflow(self.manager, "manager_holds")
        assignment = dispatch_job_to_shop(managed_job=self.managed_job, dispatched_by=self.manager)
        ManagedJob.objects.filter(pk=self.managed_job.pk).update(due_date=timezone.now() + timedelta(days=3))
        url = f"/api/job-assignments/{assignment.pk}/advance/"
        self.api_client.force_authenticate(self.shop_owner)
        labels = [self.api_client.post(url, {}, format="json").json()["printer_action"]["label"] for _ in range(2)]
        self.assertEqual(labels, ["I have the artwork", "Start printing"])
        self.managed_job.refresh_from_db()
        self.assertTrue(self.managed_job.workflow_metadata["artwork_workflow"]["printer_acknowledged_at"])
        self.assertEqual(self.api_client.post(url, {}, format="json").status_code, 200)

    def test_artwork_confirmed_on_the_request_is_carried_to_the_job(self):
        from jobs.artwork_workflow import seed_artwork_review_from_request
        from jobs.file_services import managed_job_artwork_state, sync_managed_job_artwork_requirement
        from quotes.artwork_review import mark_manager_holds

        self.assertTrue(managed_job_artwork_state(managed_job=self.managed_job)["artwork_missing"])
        mark_manager_holds(self.managed_job.source_quote_request, actor=self.manager, note="On a USB stick")
        job = seed_artwork_review_from_request(ManagedJob.objects.get(pk=self.managed_job.pk))
        sync_managed_job_artwork_requirement(managed_job=job)
        state = managed_job_artwork_state(managed_job=job)
        self.assertEqual(
            (state["artwork_missing"], state["artwork_required"], state["artwork_approved"], state["artwork_uploaded"]),
            (False, False, True, False),
        )
        self.assertEqual(state["artwork_status_label"], "Your manager has the artwork")
        self.assertTrue(artwork_satisfied(job))

    def test_uploaded_artwork_dispatch_needs_no_printer_acknowledgement(self):
        self._upload_artwork()
        manager_approve_artwork(managed_job=self.managed_job, actor=self.manager)
        assignment = dispatch_job_to_shop(managed_job=self.managed_job, dispatched_by=self.manager)
        self.assertEqual(assignment.managed_job_id, self.managed_job.id)

    # --- event log (law 6.3) -----------------------------------------------

    def test_workflow_actions_are_written_to_the_event_log(self):
        self._workflow(self.client_user, "claim")
        self._workflow(self.manager, "manager_accept")
        self._workflow(self.shop_owner, "printer_acknowledge")

        events = set(
            JobEvent.objects.filter(managed_job=self.managed_job).values_list("event", flat=True)
        )
        self.assertIn("artwork_claimed_with_manager", events)
        self.assertIn("artwork_manager_accepted", events)
        self.assertIn("artwork_printer_acknowledged", events)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PublicTrackJobLookupLaw77TestCase(TestCase):
    def setUp(self):
        self.api_client = APIClient()
        self.client_user = User.objects.create_user(
            email="law77-client@example.com",
            password="pass12345",
            role=User.Role.CLIENT,
        )
        self.manager = User.objects.create_user(
            email="law77-manager@example.com",
            password="pass12345",
            role=User.Role.PARTNER,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        self.shop_owner = User.objects.create_user(
            email="law77-shop@example.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Law 77 Shop",
            slug="law-77-shop",
            is_active=True,
        )
        quote_request = QuoteRequest.objects.create(
            created_by=self.client_user,
            assigned_manager=self.manager,
            customer_name="Law 77 Client",
            customer_email="buyer-contact@example.com",
            customer_phone="+254733444555",
            status=QuoteStatus.CLOSED,
        )
        self.managed_job = ManagedJob.objects.create(
            title="Law 77 job",
            source_quote_request=quote_request,
            client=self.client_user,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=self.client_user,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1500.00"),
        )

    def _track(self, token, **params):
        return self.api_client.get(f"/api/public/managed-jobs/track/{token}/", params)

    def test_token_lookup_needs_no_contact(self):
        response = self._track(self.managed_job.tracking_token)
        self.assertEqual(response.status_code, 200)

    def test_reference_lookup_requires_contact(self):
        response = self._track(self.managed_job.managed_reference)
        self.assertEqual(response.status_code, 400)

    def test_reference_lookup_with_matching_email_succeeds(self):
        response = self._track(self.managed_job.managed_reference, email="buyer-contact@example.com")
        self.assertEqual(response.status_code, 200)

    def test_reference_lookup_with_matching_phone_succeeds(self):
        response = self._track(self.managed_job.managed_reference, phone="0733444555")
        self.assertEqual(response.status_code, 200)

    def test_reference_lookup_with_wrong_contact_is_rejected(self):
        response = self._track(self.managed_job.managed_reference, email="stranger@example.com")
        self.assertEqual(response.status_code, 400)

    def test_public_payload_exposes_no_prices(self):
        response = self._track(self.managed_job.tracking_token)
        body = response.json()
        for forbidden in ("client_total", "printy_fee", "broker_payout", "payout_hold", "pricing"):
            self.assertNotIn(forbidden, body)
