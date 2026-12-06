"""Speed selection for a brokered quote request (manager flow).

The buyer request is assigned to a Print Manager before any production shop is
chosen, so ``QuoteRequest.shop`` is still NULL while the prepared ``Quote``
already carries the manager's chosen shop. Selecting a speed must read the
prepared quote, not only the request, or the manager sees
"This request has no production shop yet."
"""

from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest
from shops.models import Shop


class BrokeredQuoteSpeedSelectionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.manager = User.objects.create_user(
            email="brokered-speed-manager@test.com",
            password="pass12345",
            role="broker",
            partner_profile_enabled=True,
            name="Brokered Speed Manager",
        )
        self.shop_owner = User.objects.create_user(
            email="brokered-speed-shop@test.com",
            password="pass12345",
            role="shop_owner",
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Brokered Speed Shop",
            slug="brokered-speed-shop",
            is_active=True,
        )

    def _request_with_prepared_quote(self) -> QuoteRequest:
        quote_request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.manager,
            assigned_manager=self.manager,
            created_by_manager=self.manager,
            customer_name="Brokered Speed Client",
            status=QuoteStatus.DRAFT,
            request_snapshot={
                "source": "partner_quote_builder",
                "selected_shop_ids": [self.shop.id],
                "selected_shop_preview": {"id": self.shop.id, "name": self.shop.name},
            },
        )
        Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={},
        )
        return quote_request

    def test_speed_selection_uses_the_prepared_quote_shop(self):
        quote_request = self._request_with_prepared_quote()
        self.client.force_authenticate(user=self.manager)

        response = self.client.post(
            "/api/pricing/quote-speed/",
            {
                "quote_request": quote_request.id,
                "speed_tier": "standard",
                "base_production_cost": "1000.00",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        quote_request.refresh_from_db()
        self.assertEqual(quote_request.speed_tier, "standard")
        self.assertEqual(quote_request.speed_snapshot["tier"]["key"], "standard")

    def test_speed_selection_falls_back_to_the_request_snapshot(self):
        quote_request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.manager,
            assigned_manager=self.manager,
            created_by_manager=self.manager,
            customer_name="Snapshot Client",
            status=QuoteStatus.DRAFT,
            request_snapshot={
                "selected_shop_ids": [self.shop.id],
                "selected_shop_preview": {"id": self.shop.id, "name": self.shop.name},
            },
        )
        self.client.force_authenticate(user=self.manager)

        response = self.client.post(
            "/api/pricing/quote-speed/",
            {
                "quote_request": quote_request.id,
                "speed_tier": "standard",
                "base_production_cost": "1000.00",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        quote_request.refresh_from_db()
        self.assertEqual(quote_request.speed_tier, "standard")
