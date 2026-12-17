"""Legacy manager-created quote requests (assigned_manager NULL) stay usable.

Partner-built requests created before the assignment backfill have
``created_by``/``created_by_manager`` set to the manager but
``assigned_manager`` unset. The manager can list and open them, so the prep
endpoints (prefill, shop options, pricing preview, prepare) must use the same
ownership rule instead of rejecting them as unassigned.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import UserProfile
from quotes.choices import QuoteStatus
from quotes.models import QuoteRequest

User = get_user_model()


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LegacyManagerCreatedQuoteAccessTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="legacy-owner@example.test",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Legacy Owner Manager",
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.other_manager = User.objects.create_user(
            email="legacy-other@example.test",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Other Manager",
        )
        UserProfile.objects.update_or_create(
            user=self.other_manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.client_user = User.objects.create_user(
            email="legacy-client@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Legacy Client",
        )
        snapshot = {
            "source": "partner_quote_builder",
            "calculator_inputs": {
                "product_type": "business_card",
                "quantity": 500,
                "requested_gsm": 350,
                "requested_paper_category": "matt",
                "print_sides": "DUPLEX",
                "color_mode": "COLOR",
                "finished_size": "90x55mm",
            },
            "request_details": {
                "product_type": "business_card",
                "quantity": 500,
                "requested_gsm": 350,
                "requested_paper_category": "matt",
                "print_sides": "DUPLEX",
                "color_mode": "COLOR",
                "finished_size": "90x55mm",
            },
            "pending_client": {
                "client_user_id": self.client_user.id,
                "name": "Legacy Client",
                "email": self.client_user.email,
                "phone": "",
            },
        }
        self.quote_request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.manager,
            assigned_manager=None,
            created_by_manager=self.manager,
            on_behalf_of=self.client_user,
            customer_name="Legacy Client",
            customer_email=self.client_user.email,
            status=QuoteStatus.QUOTED,
            request_snapshot=snapshot,
        )

    def _urls(self, quote_request=None):
        quote_request = quote_request or self.quote_request
        return {
            "detail": f"/api/dashboard/partner/quotes/{quote_request.id}/",
            "prefill": f"/api/dashboard/manager/quote-requests/{quote_request.id}/prefill/",
            "shop_options": f"/api/dashboard/partner/quotes/{quote_request.id}/shop-options/",
            "preview": f"/api/dashboard/manager/quote-requests/{quote_request.id}/preview-pricing/",
            "prepare": f"/api/dashboard/partner/quotes/{quote_request.id}/prepare/",
        }

    def test_creator_manager_can_open_prefill_price_and_prepare(self):
        urls = self._urls()
        self.api.force_authenticate(user=self.manager)

        detail = self.api.get(urls["detail"])
        self.assertEqual(detail.status_code, 200, detail.content)

        prefill = self.api.get(urls["prefill"])
        self.assertEqual(prefill.status_code, 200, prefill.content)
        self.assertEqual(prefill.json()["product_type"], "business_card")
        self.assertEqual(prefill.json()["quantity"], 500)

        options = self.api.post(urls["shop_options"], {}, format="json")
        self.assertEqual(options.status_code, 200, options.content)
        self.assertIn("results", options.json())

        preview = self.api.post(
            urls["preview"],
            {
                "specs": {
                    "quantity": 500,
                    "requested_gsm": 350,
                    "requested_paper_category": "matt",
                    "print_sides": "DUPLEX",
                    "color_mode": "COLOR",
                    "finished_size": "90x55mm",
                },
                "markup_pct": "75",
            },
            format="json",
        )
        self.assertEqual(preview.status_code, 200, preview.content)

        # Empty body must now reach validation (400), not the old 403 gate.
        prepare = self.api.post(urls["prepare"], {}, format="json")
        self.assertEqual(prepare.status_code, 400, prepare.content)
        self.assertNotIn("cannot respond", str(prepare.content).lower())

    def test_created_by_manager_field_alone_also_grants_prep_access(self):
        request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.client_user,
            assigned_manager=None,
            created_by_manager=self.manager,
            on_behalf_of=self.client_user,
            customer_name="Legacy Client",
            customer_email=self.client_user.email,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={"source": "partner_quote_builder"},
        )
        urls = self._urls(request)
        self.api.force_authenticate(user=self.manager)
        self.assertEqual(self.api.get(urls["detail"]).status_code, 200)
        self.assertEqual(self.api.get(urls["prefill"]).status_code, 200)
        self.assertEqual(self.api.post(urls["shop_options"], {}, format="json").status_code, 200)
        self.assertEqual(self.api.post(urls["preview"], {"specs": {}, "markup_pct": "75"}, format="json").status_code, 200)

    def test_other_manager_cannot_access_legacy_request(self):
        urls = self._urls()
        self.api.force_authenticate(user=self.other_manager)
        self.assertEqual(self.api.get(urls["detail"]).status_code, 404)
        self.assertEqual(self.api.get(urls["prefill"]).status_code, 404)
        self.assertEqual(self.api.post(urls["shop_options"], {}, format="json").status_code, 404)
        self.assertEqual(self.api.post(urls["preview"], {"specs": {}, "markup_pct": "75"}, format="json").status_code, 404)
        self.assertEqual(self.api.post(urls["prepare"], {}, format="json").status_code, 404)
