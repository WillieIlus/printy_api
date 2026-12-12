"""P11 / C05: manager name consistency between buyer account and share link.

Covers:
- manager-created request (partner/calculator send-quote path) stores assigned_manager
- buyer account detail shows the same manager name
- share link shows the same manager name
- "Verified" badge is hidden until a manager is assigned
- unassigned (Printy-sourced, no manager yet) request shows the fallback (no manager)
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from quotes.models import Quote, QuoteItem, QuoteRequest, QuoteShareLink
from quotes.partner_services import create_partner_quote
from shops.models import Shop


TOKEN = "p11-share-token-1234567890"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ManagerNameConsistencyTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="p11-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Elon Mwangi",
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        profile.manager_verified = True
        profile.public_display_name = "Elon Mwangi"
        profile.phone = "+254700000111"
        profile.phone_normalized = "254700000111"
        profile.save(
            update_fields=[
                "manager_verified",
                "public_display_name",
                "phone",
                "phone_normalized",
                "updated_at",
            ]
        )

        self.buyer = User.objects.create_user(
            email="p11-buyer@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Buyer Person",
        )
        self.shop_owner = User.objects.create_user(
            email="p11-shop-owner@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
            name="Shop Owner",
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="P11 Print Shop",
            slug="p11-print-shop",
            is_active=True,
        )

    def _pricing_snapshot(self):
        return {
            "currency": "KES",
            "selected_shops": [
                {
                    "id": self.shop.id,
                    "slug": self.shop.slug,
                    "preview": {
                        "production_cost": "1000.00",
                        "totals": {
                            "shop_total": "1000.00",
                            "subtotal": "1000.00",
                            "production_cost": "1000.00",
                            "grand_total": "1000.00",
                        },
                    },
                }
            ],
        }

    def _create_manager_quote_request(self, *, save_as_draft=False):
        """Real manager-created (calculator / send quote) path."""
        payload = create_partner_quote(
            partner_user=self.manager,
            shop=self.shop,
            client_user=self.buyer,
            client_name="Buyer Person",
            client_email="p11-buyer@example.test",
            client_phone="",
            calculator_inputs_snapshot={
                "product_type": "business_card",
                "quantity": 250,
                "finished_size": "85x55mm",
            },
            pricing_snapshot=self._pricing_snapshot(),
            partner_markup=Decimal("500.00"),
            title="Business cards",
            note="Test quote",
            save_as_draft=save_as_draft,
        )
        return payload["quote_request"], payload["quote"]

    def _make_share_link(self, quote, token=TOKEN):
        return QuoteShareLink.objects.create(
            quote=quote,
            token=token,
            expires_at=timezone.now() + timedelta(days=30),
            created_by=self.manager,
        )

    def test_manager_created_request_persists_assigned_manager_on_creation(self):
        quote_request, _quote = self._create_manager_quote_request()
        quote_request.refresh_from_db()
        self.assertEqual(quote_request.assigned_manager_id, self.manager.id)
        self.assertEqual(quote_request.created_by_manager_id, self.manager.id)

    def test_buyer_account_and_share_link_show_same_manager_name_for_manager_created_request(self):
        quote_request, quote = self._create_manager_quote_request()
        # Share link (signed-out)
        self._make_share_link(quote, token="p11-same-name-token")

        # Buyer account detail
        self.api.force_authenticate(user=self.buyer)
        detail = self.api.get(f"/api/client/requests/{quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        buyer_manager = detail.json()["assigned_manager"]
        self.assertIsNotNone(buyer_manager)
        buyer_name = buyer_manager["display_name"]

        # Share link
        self.api.force_authenticate(user=None)
        share = self.api.get("/api/q/p11-same-name-token/")
        self.assertEqual(share.status_code, 200, share.content)
        share_body = share.json()
        share_name = share_body["manager_name"]

        self.assertEqual(buyer_name, "Elon Mwangi")
        self.assertEqual(share_name, "Elon Mwangi")
        self.assertEqual(buyer_name, share_name)
        # Manager is assigned and profile is verified => Verified shown.
        self.assertIs(share_body["manager_verified"], True)

    def test_buyer_account_falls_back_to_created_by_manager_for_legacy_manager_created_request(self):
        # Legacy broken record: created_by_manager set, assigned_manager null.
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.manager,
            assigned_manager=None,
            created_by_manager=self.manager,
            on_behalf_of=self.buyer,
            customer_name="Buyer Person",
            customer_email="p11-buyer@example.test",
            status="quoted",
        )
        self.api.force_authenticate(user=self.buyer)
        detail = self.api.get(f"/api/client/requests/{quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        manager = detail.json()["assigned_manager"]
        self.assertIsNotNone(manager)
        self.assertEqual(manager["display_name"], "Elon Mwangi")

    def test_unassigned_request_shows_fallback_in_buyer_account(self):
        # Printy-sourced / no manager yet: no assigned_manager, no created_by_manager.
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=None,
            created_by_manager=None,
            customer_name="Buyer Person",
            customer_email="p11-buyer@example.test",
            status="submitted",
        )
        self.api.force_authenticate(user=self.buyer)
        detail = self.api.get(f"/api/client/requests/{quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertIsNone(detail.json()["assigned_manager"])

    def test_share_link_hides_verified_until_manager_assigned(self):
        # Legacy broken manager-created request: manager name is knowable via
        # created_by_manager / quote.created_by, but assigned_manager is null.
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=None,
            created_by_manager=self.manager,
            customer_name="Buyer Person",
            customer_email="p11-buyer@example.test",
            status="submitted",
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=Quote.SENT,
            total=Decimal("1500.00"),
            expires_at=timezone.now() + timedelta(days=3),
        )
        QuoteItem.objects.create(
            quote_request=quote_request,
            quote=quote,
            title="Business cards",
            quantity=250,
        )
        self._make_share_link(quote, token="p11-unassigned-verified-token")

        self.api.force_authenticate(user=None)
        response = self.api.get("/api/q/p11-unassigned-verified-token/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        # Name is shown (same manager) but Verified is not shown until assigned.
        self.assertEqual(body["manager_name"], "Elon Mwangi")
        self.assertIs(body["manager_verified"], False)

    def test_share_link_shows_verified_when_manager_assigned(self):
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=self.manager,  # assigned
            created_by_manager=self.manager,
            customer_name="Buyer Person",
            customer_email="p11-buyer@example.test",
            status="submitted",
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=Quote.SENT,
            total=Decimal("1500.00"),
            expires_at=timezone.now() + timedelta(days=3),
        )
        QuoteItem.objects.create(
            quote_request=quote_request,
            quote=quote,
            title="Business cards",
            quantity=250,
        )
        self._make_share_link(quote, token="p11-assigned-verified-token")

        self.api.force_authenticate(user=None)
        body = self.api.get("/api/q/p11-assigned-verified-token/").json()
        self.assertEqual(body["manager_name"], "Elon Mwangi")
        self.assertIs(body["manager_verified"], True)

    def test_unassigned_share_link_has_no_manager_name(self):
        # No manager assigned and no manager creator link - Printy-sourced / unassigned.
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=None,
            created_by_manager=None,
            customer_name="Buyer Person",
            customer_email="p11-buyer@example.test",
            status="submitted",
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.shop_owner,  # not a broker manager
            status=Quote.SENT,
            total=Decimal("1500.00"),
            expires_at=timezone.now() + timedelta(days=3),
        )
        QuoteItem.objects.create(
            quote_request=quote_request,
            quote=quote,
            title="Business cards",
            quantity=250,
        )
        self._make_share_link(quote, token="p11-no-manager-token")

        self.api.force_authenticate(user=None)
        body = self.api.get("/api/q/p11-no-manager-token/").json()
        self.assertEqual(body["manager_name"], "")
        self.assertIs(body["manager_verified"], False)
