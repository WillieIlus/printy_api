import json

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from shops.models import Shop


class Phase2CalculatorManagerSelectionAPITestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client_user = User.objects.create_user(
            email="phase2-client@test.com",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Phase 2 Client",
        )
        self.shop_owner_only = User.objects.create_user(
            email="phase2-shop-owner@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
            name="Shop Owner Only",
        )
        Shop.objects.create(
            owner=self.shop_owner_only,
            name="Private Production Shop",
            slug="private-production-shop",
            is_active=True,
        )
        self.manager = User.objects.create_user(
            email="phase2-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            name="Genuine Manager",
            partner_profile_enabled=True,
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.client.force_authenticate(user=self.client_user)

    def test_intake_submit_missing_source_returns_field_errors(self):
        response = self.client.post(
            "/api/intake/submit/",
            {"manager_selection_mode": "printy_auto"},
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )

        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertEqual(payload["code"], "VALIDATION_ERROR")
        self.assertIn("field_errors", payload)
        self.assertIn("non_field_errors", payload["field_errors"])
        self.assertIn("draft_id or calculator_inputs_snapshot is required", payload["field_errors"]["non_field_errors"][0])

    def test_recommended_managers_exclude_shop_owner_only_accounts_and_hide_shop_data(self):
        response = self.client.get(
            "/api/intake/recommended-managers/",
            {
                "product_type": "business_card",
                "quantity": 500,
                "paper_gsm": 300,
                "size": "90x55mm",
                "client_id": self.client_user.id,
            },
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        result_ids = [row["id"] for row in payload["results"]]
        self.assertIn(self.manager.id, result_ids)
        self.assertNotIn(self.shop_owner_only.id, result_ids)
        payload_text = json.dumps(payload)
        self.assertNotIn("Private Production Shop", payload_text)
        self.assertNotIn("private-production-shop", payload_text)
        self.assertNotIn("production_cost", payload_text)
        self.assertNotIn("platform_service_amount", payload_text)
        self.assertNotIn("broker_margin_amount", payload_text)
        self.assertNotIn("printy_fee", payload_text.lower())

    def test_public_recommended_managers_allow_anonymous_and_mask_names(self):
        anonymous = APIClient()
        response = anonymous.get(
            "/api/public/print-managers/recommended/",
            {"product_type": "business_card", "quantity": 500, "paper_gsm": 300, "size": "90x55mm"},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        result_ids = [row["id"] for row in payload["results"]]
        self.assertIn(self.manager.id, result_ids)
        names = [row["display_name"] for row in payload["results"]]
        self.assertIn("Genuine M.", names)
        self.assertNotIn("Genuine Manager", names)
        payload_text = json.dumps(payload)
        self.assertNotIn("Private Production Shop", payload_text)
        self.assertNotIn("private-production-shop", payload_text)

    def test_intake_recommended_managers_still_require_authentication(self):
        anonymous = APIClient()
        response = anonymous.get(
            "/api/intake/recommended-managers/",
            {"product_type": "business_card", "quantity": 500},
        )

        self.assertIn(response.status_code, (401, 403))

    def _create_intake_draft(self):
        response = self.client.post(
            "/api/calculator/drafts/",
            {
                "title": "Business cards · 250 pcs",
                "calculator_inputs_snapshot": {
                    "product_type": "business_card",
                    "quantity": 250,
                    "print_sides": "DUPLEX",
                    "color_mode": "COLOR",
                },
                "pricing_snapshot": {"product_name": "Business cards", "quantity": 250, "total": 5200},
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_intake_submit_accepts_the_public_manager_id_and_assigns_that_manager(self):
        from accounts.models import UserProfile

        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        draft = self._create_intake_draft()

        response = self.client.post(
            "/api/intake/submit/",
            {
                "draft_id": draft["id"],
                "selected_manager_public_id": str(profile.public_id),
                "manager_selection_mode": "client_selected",
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )

        self.assertEqual(response.status_code, 201, response.content)
        from quotes.models import QuoteRequest

        request = QuoteRequest.objects.get(pk=response.json()["intake_id"])
        self.assertEqual(request.assigned_manager_id, self.manager.id)
        self.assertEqual(request.manager_selection_mode, QuoteRequest.MANAGER_SELECTION_CLIENT_SELECTED)

    def test_intake_submit_is_idempotent_when_the_draft_was_already_sent(self):
        from accounts.models import UserProfile
        from quotes.models import QuoteRequest

        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        draft = self._create_intake_draft()
        payload = {
            "draft_id": draft["id"],
            "selected_manager_public_id": str(profile.public_id),
            "manager_selection_mode": "client_selected",
        }

        first = self.client.post(
            "/api/intake/submit/", payload, format="json", HTTP_X_PRINTY_ACTIVE_ROLE="client"
        )
        second = self.client.post(
            "/api/intake/submit/", payload, format="json", HTTP_X_PRINTY_ACTIVE_ROLE="client"
        )

        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.json()["intake_id"], first.json()["intake_id"])
        self.assertTrue(second.json()["already_submitted"])
        self.assertEqual(QuoteRequest.objects.count(), 1)

    def test_dashboard_draft_send_accepts_the_public_manager_id(self):
        """The signed-in dashboard picker only holds the public manager UUID."""
        from accounts.models import UserProfile
        from quotes.models import QuoteRequest

        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        draft = self._create_intake_draft()

        response = self.client.post(
            f"/api/calculator/drafts/{draft['id']}/send/",
            {
                "selected_manager_public_id": str(profile.public_id),
                "manager_selection_mode": "client_selected",
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )

        self.assertEqual(response.status_code, 201, response.content)
        request = QuoteRequest.objects.get(source_draft_id=draft["id"])
        self.assertEqual(request.assigned_manager_id, self.manager.id)
        self.assertEqual(request.manager_selection_mode, QuoteRequest.MANAGER_SELECTION_CLIENT_SELECTED)

    def test_dashboard_draft_send_rejects_a_manager_id_that_conflicts_with_the_public_id(self):
        from accounts.models import UserProfile
        from quotes.models import QuoteRequest

        other_manager = User.objects.create_user(
            email="phase2-other-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            name="Other Manager",
            partner_profile_enabled=True,
        )
        UserProfile.objects.update_or_create(
            user=other_manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        draft = self._create_intake_draft()

        response = self.client.post(
            f"/api/calculator/drafts/{draft['id']}/send/",
            {
                "selected_manager_id": other_manager.id,
                "selected_manager_public_id": str(profile.public_id),
                "manager_selection_mode": "client_selected",
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("does not match", json.dumps(response.json()))
        self.assertEqual(QuoteRequest.objects.count(), 0)
