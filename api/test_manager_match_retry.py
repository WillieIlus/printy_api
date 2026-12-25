"""Retry queue for buyer requests held by the Printy fallback manager."""

from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts.models import User, UserProfile
from accounts.services.system_accounts import ensure_printy_manager_user
from notifications.models import Notification
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest
from shops.models import Shop


class MatchWaitingQuoteRequestsTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(
            email="waiting-buyer@test.com",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Waiting Buyer",
        )
        self.printy, _profile, _created = ensure_printy_manager_user(
            email="ops-waiting@test.com"
        )
        self.manager = User.objects.create_user(
            email="waiting-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Waiting Manager",
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={
                "manager_verified": True,
                "broker_profile_active": True,
                "accepts_new_jobs": True,
                "max_concurrent_jobs": 3,
            },
        )
        self.shop_owner = User.objects.create_user(
            email="waiting-shop@test.com",
            password="pass12345",
            role=User.Role.SHOP_OWNER,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Waiting Shop",
            slug="waiting-shop",
            is_active=True,
        )

    def _waiting_request(self, *, status=QuoteStatus.SUBMITTED, with_quote=False):
        request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.buyer,
            assigned_manager=self.printy,
            customer_name="Waiting Buyer",
            customer_email=self.buyer.email,
            status=status,
            request_snapshot={
                "source": "manager_led_intake",
                "calculator_inputs": {"product_type": "business_card"},
                "request_details": {"product_type": "business_card"},
                "assignment": {
                    "selected_manager_id": self.printy.id,
                    "manager_selection_mode": "printy_auto",
                    "needs_manager_match": True,
                    "match_status": "waiting_for_manager",
                    "manager_match_attempts": 0,
                    "manager_match_due_at": (
                        timezone.now() - timedelta(minutes=1)
                    ).isoformat(),
                },
            },
        )
        QuoteRequest.objects.filter(pk=request.pk).update(
            created_at=timezone.now() - timedelta(minutes=40)
        )
        request.refresh_from_db()
        if with_quote:
            Quote.objects.create(
                quote_request=request,
                shop=self.shop,
                created_by=self.printy,
                status=QuoteOfferStatus.PENDING,
                total=None,
                response_snapshot={},
            )
        return request

    def test_reassigns_to_a_real_manager_when_one_is_available(self):
        request = self._waiting_request()

        call_command("match_waiting_quote_requests", grace_minutes=30, limit=10)

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.manager.id)
        # Matching starts the enforced response window for the buyer.
        self.assertIsNotNone(request.expected_manager_response_by)
        self.assertGreater(request.expected_manager_response_by, timezone.now())
        assignment = request.request_snapshot["assignment"]
        self.assertFalse(assignment["needs_manager_match"])
        self.assertEqual(assignment["match_status"], "matched")
        self.assertEqual(assignment["selected_manager_id"], self.manager.id)
        self.assertTrue(
            Notification.objects.filter(
                user=self.manager,
                object_type="quote_request",
                object_id=request.id,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                user=self.buyer,
                object_type="quote_request",
                object_id=request.id,
            ).exists()
        )

    def test_keeps_waiting_and_schedules_the_next_retry_when_no_manager_is_free(self):
        self.manager.profile.accepts_new_jobs = False
        self.manager.profile.save(update_fields=["accepts_new_jobs", "updated_at"])
        request = self._waiting_request()

        call_command("match_waiting_quote_requests", grace_minutes=30, limit=10)

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.printy.id)
        assignment = request.request_snapshot["assignment"]
        self.assertTrue(assignment["needs_manager_match"])
        self.assertEqual(assignment["match_status"], "waiting_for_manager")
        self.assertEqual(assignment["manager_match_attempts"], 1)
        self.assertTrue(assignment["manager_match_due_at"])

    def test_unassigned_request_is_matched_when_a_manager_is_available(self):
        request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.buyer,
            assigned_manager=None,
            customer_name="Waiting Buyer",
            customer_email=self.buyer.email,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={
                "source": "manager_led_intake",
                "calculator_inputs": {"product_type": "business_card"},
                "request_details": {"product_type": "business_card"},
            },
        )
        QuoteRequest.objects.filter(pk=request.pk).update(
            created_at=timezone.now() - timedelta(minutes=40)
        )

        call_command(
            "match_waiting_quote_requests",
            grace_minutes=30,
            limit=10,
            include_unassigned=True,
        )

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.manager.id)
        self.assertEqual(request.request_snapshot["assignment"]["match_status"], "matched")

    def test_unassigned_request_with_no_manager_goes_to_the_printy_queue(self):
        self.manager.profile.accepts_new_jobs = False
        self.manager.profile.save(update_fields=["accepts_new_jobs", "updated_at"])
        request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.buyer,
            assigned_manager=None,
            customer_name="Waiting Buyer",
            customer_email=self.buyer.email,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={"source": "manager_led_intake"},
        )
        QuoteRequest.objects.filter(pk=request.pk).update(
            created_at=timezone.now() - timedelta(minutes=40)
        )

        call_command(
            "match_waiting_quote_requests",
            grace_minutes=30,
            limit=10,
            include_unassigned=True,
        )

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.printy.id)
        self.assertTrue(request.request_snapshot["assignment"]["needs_manager_match"])
        self.assertTrue(
            Notification.objects.filter(
                user=self.buyer,
                object_type="quote_request",
                object_id=request.id,
            ).exists()
        )

    def test_does_not_reassign_after_printy_has_prepared_a_quote(self):
        request = self._waiting_request(with_quote=True)

        call_command("match_waiting_quote_requests", grace_minutes=30, limit=10)

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.printy.id)

    def test_skips_a_request_whose_retry_window_has_not_arrived(self):
        request = self._waiting_request()
        snapshot = dict(request.request_snapshot)
        assignment = dict(snapshot.get("assignment") or {})
        assignment["manager_match_due_at"] = (
            timezone.now() + timedelta(minutes=15)
        ).isoformat()
        snapshot["assignment"] = assignment
        request.request_snapshot = snapshot
        request.save(update_fields=["request_snapshot", "updated_at"])

        call_command("match_waiting_quote_requests", grace_minutes=30, limit=10)

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.printy.id)

    def test_request_id_can_target_a_row_outside_the_first_page(self):
        self._waiting_request()
        target = self._waiting_request()

        call_command(
            "match_waiting_quote_requests",
            grace_minutes=30,
            limit=1,
            request_id=target.id,
        )

        target.refresh_from_db()
        self.assertEqual(target.assigned_manager_id, self.manager.id)

    def test_legacy_system_request_without_the_queue_flag_is_not_touched(self):
        request = self._waiting_request()
        snapshot = dict(request.request_snapshot)
        assignment = dict(snapshot.get("assignment") or {})
        assignment["needs_manager_match"] = False
        assignment["match_status"] = "printy_handled"
        snapshot["assignment"] = assignment
        request.request_snapshot = snapshot
        request.save(update_fields=["request_snapshot", "updated_at"])

        call_command("match_waiting_quote_requests", grace_minutes=30, limit=10)

        request.refresh_from_db()
        self.assertEqual(request.assigned_manager_id, self.printy.id)
