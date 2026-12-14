"""Manager speed options must carry the client price needed to prepare/send.

The manager quote-prep screen reads printer timelines from
/api/pricing/speed-options/ and shows the printer's cost plus the client price
for each speed. Before this contract the manager role only received the raw
production payload, so every option showed ``—`` for the client price and the
quote form stayed stuck on "Calculate the price first."
"""

from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from pricing.models import SpeedTier
from pricing.services.platform_fee_policy import calculate_financial_split, create_quote_financial_split
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ManagerSpeedOptionsTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="speed-option-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Speed Option Manager",
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.shop_owner = User.objects.create_user(
            email="speed-option-shop@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        self.buyer = User.objects.create_user(
            email="speed-option-buyer@test.com",
            password="pass12345",
            role=User.Role.CLIENT,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="All Things Printy Test",
            slug="all-things-printy-test",
            is_active=True,
            standard_turnaround_hours=4,
        )
        SpeedTier.objects.get_or_create(
            key="standard",
            defaults={
                "label": "Standard",
                "multiplier": Decimal("1.000"),
                "target_turnaround_hours": {"default": 48, "business_card": 48},
                "sort_order": 10,
            },
        )

    def _speed_url(self, *, base="410.00", markup="75.29", quote_request=None):
        query = {
            "shop": self.shop.id,
            "base_production_cost": base,
            "markup_pct": markup,
            "product_category": "business_card",
        }
        if quote_request is not None:
            query["quote_request"] = quote_request.id
        return "/api/pricing/speed-options/", query

    def _client_request(self):
        return QuoteRequest.objects.create(
            shop=None,
            created_by=self.buyer,
            assigned_manager=self.manager,
            on_behalf_of=None,
            customer_name="",
            customer_email="",
            customer_phone="",
            status=QuoteStatus.SUBMITTED,
            request_snapshot={"source": "buyer_calculator"},
        )

    def test_manager_speed_options_include_client_price_and_ready_time(self):
        url, query = self._speed_url()
        self.api.force_authenticate(user=self.manager)
        response = self.api.get(url, query)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["role"], "manager")
        option = response.data["options"][0]
        expected_markup = (Decimal("410.00") * Decimal("75.29") / Decimal("100")).quantize(Decimal("0.01"))
        expected_split = calculate_financial_split(
            production_cost=Decimal("410.00"),
            broker_client_price=Decimal("410.00") + expected_markup,
        )
        self.assertEqual(option["key"], "standard")
        self.assertEqual(Decimal(option["price"]), Decimal("410.00"))
        self.assertEqual(Decimal(option["client_price"]), expected_split.client_total)
        self.assertTrue(option["ready_by"])
        self.assertTrue(option["ready_label"])
        self.assertEqual(Decimal(response.data["base_client_price"]), expected_split.client_total)

    def test_buyer_payload_stays_free_of_manager_client_price(self):
        url, query = self._speed_url()
        response = self.api.get(url, query)
        self.assertEqual(response.status_code, 200, response.data)
        option = response.data["options"][0]
        self.assertNotIn("client_price", option)
        self.assertNotEqual(response.data.get("role"), "manager")

    def test_manager_preview_client_price_matches_the_sent_quote(self):
        quote_request = self._client_request()
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("718.00"),
            response_snapshot={"source": "partner_quote_prepared"},
        )
        create_quote_financial_split(
            quote=quote,
            production_cost=Decimal("410.00"),
            broker_client_price=Decimal("717.50"),
            fee_waived=False,
        )
        self.api.force_authenticate(user=self.manager)
        url, query = self._speed_url(base="410.00", markup="75.00", quote_request=quote_request)
        preview = self.api.get(url, query)
        self.assertEqual(preview.status_code, 200, preview.data)
        preview_option = preview.data["options"][0]

        with self.captureOnCommitCallbacks(execute=True):
            sent = self.api.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {"broker_margin_value": "75.00", "speed_tier": "standard", "product_category": "business_card"},
                format="json",
            )
        self.assertEqual(sent.status_code, 200, sent.data)
        quote.refresh_from_db()
        preview_client_price = Decimal(preview_option["client_price"])
        sent_client_price = Decimal(str(sent.data["pricing"]["final_client_price"]))
        stored_option = quote.response_snapshot["customer_pricing"]["speed_options"][0]
        self.assertEqual(sent_client_price, Decimal(str(stored_option["price"])))
        self.assertEqual(preview_client_price, sent_client_price)

    def test_client_created_request_sends_without_offline_contact_fields(self):
        quote_request = self._client_request()
        Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("717.50"),
            response_snapshot={"source": "partner_quote_prepared"},
        )
        self.api.force_authenticate(user=self.manager)
        detail = self.api.get(f"/api/dashboard/partner/quotes/{quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        payload = detail.data["quote"]
        self.assertTrue(payload["client_has_account"])
        self.assertEqual(payload["client_email"], "")
        self.assertEqual(payload["client_phone"], "")

        with self.captureOnCommitCallbacks(execute=True):
            sent = self.api.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {},
                format="json",
            )
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertFalse(sent.data["offline_client"])
        quote_request.refresh_from_db()
        self.assertEqual(quote_request.status, QuoteStatus.QUOTED)
