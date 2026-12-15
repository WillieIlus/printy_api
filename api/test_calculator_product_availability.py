"""Calculator config mutes products no active printer can price.

The calculator config still describes every product (historical quotes and
jobs keep their labels), but each product now carries ``available`` / ``muted``
so buyers and managers never get a dead product chip that no printer can price.
"""

from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User
from inventory.models import Machine, Paper
from pricing.choices import ChargeUnit, FinishingBillingBasis, FinishingSideMode
from pricing.models import FinishingRate, PrintingRate
from shops.models import Shop


class CalculatorProductAvailabilityTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def _create_shop(self, *, name="Availability Press", slug="availability-press"):
        owner = User.objects.create_user(
            email=f"{slug}-owner@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        shop = Shop.objects.create(
            owner=owner,
            name=name,
            slug=slug,
            is_active=True,
            is_public=True,
            city="Nairobi",
            service_area="Westlands",
        )
        machine = Machine.objects.create(
            shop=shop,
            name=f"{name} Press",
            max_width_mm=320,
            max_height_mm=450,
            is_active=True,
        )
        Paper.objects.create(
            shop=shop,
            name="300gsm Gloss",
            sheet_size="SRA3",
            gsm=300,
            paper_type="GLOSS",
            category="gloss",
            buying_price=Decimal("1.00"),
            selling_price=Decimal("20.00"),
            width_mm=320,
            height_mm=450,
            is_active=True,
            is_default=True,
        )
        PrintingRate.objects.create(
            machine=machine,
            sheet_size="SRA3",
            color_mode="COLOR",
            single_price=Decimal("35.00"),
            double_price=Decimal("70.00"),
            is_active=True,
            is_default=True,
        )
        FinishingRate.objects.create(
            shop=shop,
            name="Cutting",
            slug=f"cutting-{slug}",
            charge_unit=ChargeUnit.FLAT,
            billing_basis=FinishingBillingBasis.FLAT_PER_JOB,
            side_mode=FinishingSideMode.IGNORE_SIDES,
            price=Decimal("50.00"),
            is_active=True,
        )
        return shop

    def _products(self):
        response = self.client.get("/api/calculator/config/")
        self.assertEqual(response.status_code, 200, response.content)
        return {row["key"]: row for row in response.json()["products"]}

    def test_products_are_muted_when_no_printer_can_price_them(self):
        products = self._products()
        self.assertEqual(
            set(products),
            {"business_card", "flyer", "label_sticker", "letterhead", "booklet", "large_format"},
        )
        for key, product in products.items():
            self.assertFalse(product["available"], key)
            self.assertTrue(product["muted"], key)
            self.assertTrue(product["unavailable_reason"], key)

    def test_a_priced_shop_unlocks_the_flat_products(self):
        self._create_shop()
        products = self._products()
        for key in ("business_card", "flyer", "label_sticker", "letterhead"):
            self.assertTrue(products[key]["available"], key)
            self.assertFalse(products[key]["muted"], key)
            self.assertEqual(products[key]["unavailable_reason"], "", key)

    def test_muting_follows_the_live_shop_state(self):
        shop = self._create_shop()
        self.assertTrue(self._products()["business_card"]["available"])
        shop.is_active = False
        shop.save(update_fields=["is_active", "updated_at"])
        products = self._products()
        self.assertFalse(products["business_card"]["available"])
        self.assertTrue(products["business_card"]["muted"])

    def test_large_format_is_muted_when_it_has_no_selectable_material(self):
        self._create_shop()
        large = self._products()["large_format"]
        self.assertFalse(large["available"])
        self.assertTrue(large["muted"])
        self.assertEqual(large["unavailable_reason"], "No printer on Printy can price this product yet.")
