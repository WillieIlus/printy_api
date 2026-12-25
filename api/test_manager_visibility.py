"""Buyer always knows who has their request and what happens next.

* a real assigned manager gets an enforced response deadline
  (``expected_manager_response_by``) shown to the buyer;
* with no manager available the request sits in the Printy matching queue
  and the buyer is told so — no fabricated deadline, no fake "your manager";
* a manager who declines is shown as declined, with their reason;
* a silent manager past the deadline flips the buyer state to overdue and
  alerts admins exactly once;
* the trial-metrics endpoint records first-response time, acceptance and
  unmatched volumes per manager.
"""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from notifications.models import Notification
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.manager_response import flag_overdue_quote_requests
from quotes.models import Quote, QuoteRequest
from shops.models import Shop


@override_settings(MANAGER_RESPONSE_WINDOW_MINUTES=60)
class ManagerVisibilityTestCase(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="mv-buyer@test.com", password="pass12345", role=User.Role.CLIENT, name="MV Buyer"
        )
        self.manager = User.objects.create_user(
            email="mv-manager@test.com", password="pass12345", role=User.Role.BROKER, name="Mary Manager"
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={
                "manager_verified": True,
                "broker_profile_active": True,
                "accepts_new_jobs": True,
                "public_display_name": "Mary Manager",
            },
        )
        self.owner = User.objects.create_user(
            email="mv-owner@test.com", password="pass12345", role=User.Role.PRODUCTION, name="MV Shop"
        )
        self.shop = Shop.objects.create(owner=self.owner, name="MV Print", slug="mv-print", is_active=True)
        self.admin = User.objects.create_superuser(email="mv-admin@test.com", password="pass12345")

    def _intake(self, session_key="mv-1", *, as_user=None):
        self.api.force_authenticate(user=as_user or self.buyer)
        return self.api.post(
            "/api/intake/submit/",
            {
                "title": "Business Cards",
                "session_key": session_key,
                "calculator_inputs_snapshot": {
                    "product_type": "business_card",
                    "quantity": 250,
                    "finished_size": "90x55mm",
                    "print_sides": "DUPLEX",
                    "color_mode": "COLOR",
                },
                "manager_selection_mode": "printy_auto",
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )

    def _buyer_quote(self, quote_request_id):
        self.api.force_authenticate(user=self.buyer)
        response = self.api.get(f"/api/dashboard/client/quotes/{quote_request_id}/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["quote"]

    # --- deadlines ------------------------------------------------------------

    def test_assigned_manager_gets_enforced_deadline_shown_to_buyer(self):
        before = timezone.now()
        response = self._intake()
        self.assertEqual(response.status_code, 201, response.content)
        quote_request = QuoteRequest.objects.get(pk=response.json()["intake_id"])
        self.assertEqual(quote_request.assigned_manager_id, self.manager.id)
        expected = quote_request.expected_manager_response_by
        self.assertIsNotNone(expected)
        self.assertGreaterEqual(expected, before + timedelta(minutes=59))
        self.assertLessEqual(expected, timezone.now() + timedelta(minutes=61))
        self.assertEqual(response.json()["expected_response_by"], expected.isoformat())

        quote = self._buyer_quote(quote_request.id)
        self.assertEqual(quote["assigned_manager"]["display_name"], "Mary Manager")
        self.assertEqual(quote["expected_manager_response_by"], expected.isoformat())
        self.assertFalse(quote["manager_response_overdue"])
        self.assertFalse(quote["awaiting_manager_match"])
        self.assertFalse(quote["manager_declined"])

    def test_no_manager_available_says_so_without_a_deadline(self):
        profile = UserProfile.objects.get(user=self.manager)
        profile.accepts_new_jobs = False
        profile.save(update_fields=["accepts_new_jobs"])
        response = self._intake("mv-none")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIsNone(response.json()["expected_response_by"])
        quote_request = QuoteRequest.objects.get(pk=response.json()["intake_id"])
        self.assertIsNone(quote_request.expected_manager_response_by)

        quote = self._buyer_quote(quote_request.id)
        self.assertTrue(quote["awaiting_manager_match"])
        self.assertIsNone(quote["expected_manager_response_by"])
        self.assertFalse(quote["manager_response_overdue"])

    # --- decline --------------------------------------------------------------

    def test_declined_request_isshown_as_declined_with_reason(self):
        response = self._intake("mv-decline")
        quote_request = QuoteRequest.objects.get(pk=response.json()["intake_id"])
        quote_request.status = QuoteStatus.REJECTED
        quote_request.request_snapshot = {
            **(quote_request.request_snapshot or {}),
            "manager_declined": {"reason": "Fully booked", "declined_at": timezone.now().isoformat()},
        }
        quote_request.save(update_fields=["status", "request_snapshot", "updated_at"])

        quote = self._buyer_quote(quote_request.id)
        self.assertTrue(quote["manager_declined"])
        self.assertFalse(quote["awaiting_manager_match"])
        self.assertEqual(quote["decline_reason"], "Fully booked")

    # --- silence past the deadline ---------------------------------------------

    def test_silent_manager_past_deadline_is_overdue_and_alerts_admin_once(self):
        response = self._intake("mv-silent")
        quote_request = QuoteRequest.objects.get(pk=response.json()["intake_id"])
        quote_request.expected_manager_response_by = timezone.now() - timedelta(minutes=5)
        quote_request.save(update_fields=["expected_manager_response_by", "updated_at"])

        quote = self._buyer_quote(quote_request.id)
        self.assertTrue(quote["manager_response_overdue"])

        self.assertEqual(flag_overdue_quote_requests(), 1)
        self.assertEqual(flag_overdue_quote_requests(), 0)  # idempotent
        alerts = Notification.objects.filter(user=self.admin, template_key="admin_quote_request_overdue")
        self.assertEqual(alerts.count(), 1)
        self.assertEqual(alerts.first().notification_type, Notification.QUOTE_REQUEST_OVERDUE)

        # Once the manager responds, the overdue state clears.
        Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1000.00"),
            sent_at=timezone.now(),
        )
        quote = self._buyer_quote(quote_request.id)
        self.assertFalse(quote["manager_response_overdue"])

    # --- trial metrics -----------------------------------------------------------

    def test_manager_trial_metrics(self):
        now = timezone.now()

        def make_request(key, *, minutes_ago=600):
            resp = self._intake(key)
            self.assertEqual(resp.status_code, 201, resp.content)
            qr = QuoteRequest.objects.get(pk=resp.json()["intake_id"])
            # Backdate creation so first-response maths is deterministic.
            QuoteRequest.objects.filter(pk=qr.pk).update(created_at=now - timedelta(minutes=minutes_ago))
            qr.refresh_from_db()
            return qr

        responded = make_request("mv-m-responded")
        Quote.objects.create(
            quote_request=responded,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1000.00"),
            sent_at=responded.created_at + timedelta(hours=2),
        )
        declined = make_request("mv-m-declined")
        declined.status = QuoteStatus.REJECTED
        declined.request_snapshot = {
            **(declined.request_snapshot or {}),
            "manager_declined": {"reason": "No capacity", "declined_at": now.isoformat()},
        }
        declined.save(update_fields=["status", "request_snapshot", "updated_at"])
        overdue = make_request("mv-m-overdue")
        overdue.expected_manager_response_by = now - timedelta(minutes=1)
        overdue.save(update_fields=["expected_manager_response_by", "updated_at"])

        self.api.force_authenticate(user=self.admin)
        response = self.api.get("/api/admin/manager-trial-metrics/")
        self.assertEqual(response.status_code, 200, response.content)
        row = next(r for r in response.json()["managers"] if r["manager_id"] == self.manager.id)
        self.assertEqual(row["assigned_requests"], 3)
        self.assertEqual(row["responded_requests"], 1)
        self.assertEqual(row["declined_requests"], 1)
        self.assertEqual(row["overdue_unanswered"], 1)
        self.assertEqual(row["acceptance_rate"], 0.5)
        self.assertEqual(row["median_first_response_seconds"], 7200)
        self.assertEqual(response.json()["totals"]["overdue_open"], 1)
        self.assertEqual(response.json()["response_window_minutes"], 60)

    def test_trial_metrics_are_admin_only(self):
        self.api.force_authenticate(user=self.buyer)
        response = self.api.get("/api/admin/manager-trial-metrics/")
        self.assertEqual(response.status_code, 403)
