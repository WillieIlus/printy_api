"""Guest quote persistence: intake dedupe by client session key.

The browser calculator keeps one stable session key for the quote being
configured (same tab, new tab, refreshed page). Submitting with that key
must be idempotent: a retry/refresh/double-submit returns the SAME quote
request instead of creating a duplicate, and a guest-saved draft is claimed
into the account that submits it.
"""

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User
from quotes.models import CalculatorDraft, QuoteRequest
from shops.models import Shop


class IntakeSessionKeyDedupeTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.buyer = User.objects.create_user(
            email="gq-buyer@test.com", password="pass12345", role=User.Role.CLIENT, name="GQ Buyer"
        )
        self.other_buyer = User.objects.create_user(
            email="gq-buyer2@test.com", password="pass12345", role=User.Role.CLIENT, name="GQ Buyer Two"
        )
        owner = User.objects.create_user(
            email="gq-owner@test.com", password="pass12345", role=User.Role.PRODUCTION, name="GQ Shop"
        )
        Shop.objects.create(owner=owner, name="GQ Print", slug="gq-print", is_active=True)
        self.client.force_authenticate(user=self.buyer)

    def _payload(self, session_key):
        return {
            "title": "Business Cards",
            "session_key": session_key,
            "calculator_inputs_snapshot": {
                "product_type": "business_card",
                "quantity": 250,
                "finished_size": "90x55mm",
                "print_sides": "DUPLEX",
                "color_mode": "COLOR",
            },
            "pricing_snapshot": {"product_name": "Business cards", "quantity": 250, "total": 5200},
            "manager_selection_mode": "printy_auto",
        }

    def _submit(self, session_key):
        return self.client.post(
            "/api/intake/submit/", self._payload(session_key), format="json", HTTP_X_PRINTY_ACTIVE_ROLE="client"
        )

    def test_same_session_key_submit_twice_returns_same_request(self):
        first = self._submit("gq-session-1")
        self.assertEqual(first.status_code, 201, first.content)
        second = self._submit("gq-session-1")
        self.assertEqual(second.status_code, 200, second.content)
        self.assertTrue(second.json()["already_submitted"])
        self.assertEqual(second.json()["intake_id"], first.json()["intake_id"])
        self.assertTrue(first.json()["ticket_reference"].startswith("JT-"))
        self.assertEqual(second.json()["ticket_reference"], first.json()["ticket_reference"])
        stored = QuoteRequest.objects.get(pk=first.json()["intake_id"])
        self.assertEqual(stored.request_reference, first.json()["ticket_reference"])
        self.assertEqual(QuoteRequest.objects.filter(created_by=self.buyer).count(), 1)

    def test_different_session_keys_create_separate_requests(self):
        first = self._submit("gq-session-a")
        second = self._submit("gq-session-b")
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(second.status_code, 201, second.content)
        self.assertNotEqual(first.json()["intake_id"], second.json()["intake_id"])
        self.assertEqual(QuoteRequest.objects.filter(created_by=self.buyer).count(), 2)

    def test_guest_draft_is_claimed_by_intake_submit(self):
        guest_draft = CalculatorDraft.objects.create(
            user=None,
            guest_session_key="gq-session-guest",
            title="Business Cards",
            calculator_inputs_snapshot={"product_type": "business_card", "quantity": 250},
            intent="save_draft",
        )
        response = self._submit("gq-session-guest")
        self.assertEqual(response.status_code, 201, response.content)
        guest_draft.refresh_from_db()
        self.assertEqual(guest_draft.user_id, self.buyer.id)
        self.assertEqual(guest_draft.guest_session_key, "gq-session-guest")  # kept for dedupe
        self.assertEqual(CalculatorDraft.objects.filter(guest_session_key="gq-session-guest").count(), 1)

    def test_other_users_draft_with_same_key_is_not_claimed(self):
        CalculatorDraft.objects.create(
            user=self.other_buyer,
            guest_session_key="gq-session-shared",
            calculator_inputs_snapshot={"product_type": "business_card", "quantity": 1},
            intent="save_draft",
        )
        response = self._submit("gq-session-shared")
        self.assertEqual(response.status_code, 201, response.content)
        mine = CalculatorDraft.objects.get(guest_session_key="gq-session-shared", user=self.buyer)
        self.assertEqual(mine.user_id, self.buyer.id)
        self.assertEqual(CalculatorDraft.objects.filter(guest_session_key="gq-session-shared").count(), 2)
