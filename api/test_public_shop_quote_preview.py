from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from inventory.models import Machine, Paper
from pricing.choices import ChargeUnit, FinishingBillingBasis, FinishingSideMode
from pricing.models import FinishingRate, PlatformFeePolicy, PrintingRate
from pricing.services.platform_fee_policy import calculate_financial_split
from quotes.choices import CalculatorDraftContext, CalculatorDraftIntent
from quotes.models import CalculatorDraft
from services.production_matching import price_single_shop_for_submission
from services.pricing.calculator_preview import build_public_calculator_preview
from shops.models import Shop


@override_settings(DIRECT_SHOP_STANDARD_MARKUP_RATE=Decimal("0.20"))
class PublicShopQuotePreviewTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.manager = User.objects.create_user(
            email="direct-preview-manager@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Preview Manager",
        )
        # Audit #3: the marketplace gate now requires a verified, active manager.
        from accounts.models import UserProfile

        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.shop = self._create_shop_with_pricing()
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name="Direct shop preview policy",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.10"),
            add_platform_fee_on_top=False,
        )

    def _create_shop_with_pricing(self):
        owner = User.objects.create_user(
            email="direct-shop-owner@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        shop = Shop.objects.create(
            owner=owner,
            name="Direct Preview Shop",
            slug="direct-preview-shop",
            is_active=True,
            is_public=True,
            city="Nairobi",
            service_area="Westlands",
        )
        machine = Machine.objects.create(
            shop=shop,
            name="Direct Preview Press",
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
            buying_price=Decimal("10.00"),
            selling_price=Decimal("20.00"),
            width_mm=320,
            height_mm=450,
            is_active=True,
        )
        PrintingRate.objects.create(
            machine=machine,
            sheet_size="SRA3",
            color_mode="COLOR",
            single_price=Decimal("35.00"),
            double_price=Decimal("70.00"),
            is_active=True,
        )
        FinishingRate.objects.create(
            shop=shop,
            name="Cutting",
            slug="cutting-direct-preview-shop",
            charge_unit=ChargeUnit.FLAT,
            billing_basis=FinishingBillingBasis.FLAT_PER_JOB,
            side_mode=FinishingSideMode.IGNORE_SIDES,
            price=Decimal("50.00"),
            is_active=True,
        )
        return shop

    def _payload(self):
        return {
            "session_key": "guest-direct-shop-session",
            "product_type": "business_card",
            "quantity": 100,
            "width_mm": 85,
            "height_mm": 55,
            "paper_gsm": 300,
            "paper_type": "gloss",
            "print_sides": "SIMPLEX",
            "colour_mode": "COLOR",
        }

    def _walk_keys(self, value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key
                yield from self._walk_keys(child)
        elif isinstance(value, list):
            for child in value:
                yield from self._walk_keys(child)

    def test_manager_gets_direct_shop_priced_preview_and_scoped_draft(self):
        self.client.force_authenticate(user=self.manager)
        response = self.client.post(
            "/api/public/shops/direct-preview-shop/quote-preview/",
            self._payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "priced")
        self.assertTrue(payload["can_price"])
        self.assertEqual(payload["shop"]["name"], "Direct Preview Shop")
        self.assertEqual(payload["shop"]["slug"], "direct-preview-shop")
        self.assertEqual(payload["price"]["currency"], "KES")
        self.assertIsNotNone(payload["price"]["total"])
        shop_row = price_single_shop_for_submission(shop=self.shop, payload=self._payload())
        production_cost = Decimal(str(shop_row["production_cost"]))
        expected_broker_client_price = (production_cost * Decimal("1.20")).quantize(Decimal("0.01"))
        expected_split = calculate_financial_split(
            production_cost=production_cost,
            broker_client_price=expected_broker_client_price,
        )
        self.assertEqual(Decimal(str(payload["price"]["total"])), expected_split["client_total"])
        self.assertEqual(payload["draft"]["calculator_context"], CalculatorDraftContext.PUBLIC_GUEST)
        self.assertEqual(payload["draft"]["intent"], CalculatorDraftIntent.PUBLIC_PREVIEW)
        self.assertEqual(payload["draft"]["shop_slug"], "direct-preview-shop")

        forbidden = {"production_cost", "estimated_production_cost", "estimated_shop_payout", "gross_margin", "shop_payout", "broker_payout", "printy_fee"}
        self.assertTrue(forbidden.isdisjoint(set(self._walk_keys(payload))))

        draft = CalculatorDraft.objects.get(pk=payload["draft"]["id"])
        self.assertEqual(draft.user_id, self.manager.id)
        self.assertEqual(draft.guest_session_key, "guest-direct-shop-session")
        self.assertEqual(draft.calculator_context, CalculatorDraftContext.PUBLIC_GUEST)
        self.assertEqual(draft.intent, CalculatorDraftIntent.PUBLIC_PREVIEW)
        self.assertEqual(draft.direct_intake_shop_id, self.shop.id)
        self.assertEqual(draft.intake_mode, CalculatorDraft.INTAKE_MODE_DIRECT_SHOP)
        self.assertEqual(draft.request_details_snapshot["direct_shop_intake"], True)
        self.assertEqual(draft.request_details_snapshot["shop_slug"], "direct-preview-shop")

    def test_anonymous_buyer_denied_direct_shop_preview_endpoints(self):
        response = self.client.post(
            "/api/public/shops/direct-preview-shop/quote-preview/",
            self._payload(),
            format="json",
        )
        self.assertIn(response.status_code, (401, 403))

        calculator_response = self.client.post(
            "/api/public/shops/direct-preview-shop/calculator-preview/",
            self._payload(),
            format="json",
        )
        self.assertIn(calculator_response.status_code, (401, 403))

        rate_card_response = self.client.get(
            "/api/shops/direct-preview-shop/rate-card/"
        )
        self.assertIn(rate_card_response.status_code, (401, 403))

    def test_non_direct_client_draft_has_no_direct_shop_scope(self):
        client_user = User.objects.create_user(
            email="ordinary-draft-client@test.com",
            password="pass12345",
            role=User.Role.CLIENT,
        )
        self.client.force_authenticate(user=client_user)

        response = self.client.post(
            "/api/calculator/drafts/",
            {
                "title": "Ordinary draft",
                "calculator_inputs_snapshot": {"quantity": 100, "custom_title": "Ordinary job"},
                "request_details_snapshot": {"customer_name": "Ordinary Client"},
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertIsNone(payload["direct_intake_shop_id"])
        self.assertEqual(payload["intake_mode"], "")

        draft = CalculatorDraft.objects.get(pk=payload["id"])
        self.assertIsNone(draft.direct_intake_shop_id)
        self.assertEqual(draft.intake_mode, "")

    def test_manager_anonymized_shop_preview_still_hides_shop_identity(self):
        self.client.force_authenticate(user=self.manager)
        response = self.client.post(
            "/api/public/shops/direct-preview-shop/calculator-preview/",
            self._payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        forbidden = {"shop_id", "shop_name", "shop_slug", "shop", "slug", "name"}
        for collection_name in ("matches", "shops", "selected_shops", "shop_matches"):
            for item in payload.get(collection_name) or []:
                self.assertTrue(forbidden.isdisjoint(item.keys()))
        fixed = payload.get("fixed_shop_preview")
        if isinstance(fixed, dict):
            self.assertTrue(forbidden.isdisjoint(fixed.keys()))


class PublicCalculatorMarketRangeTestCase(TestCase):
    def _walk_keys(self, value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key
                yield from self._walk_keys(child)
        elif isinstance(value, list):
            for child in value:
                yield from self._walk_keys(child)

    def _create_shop_with_sheet_total(self, index, per_sheet_total):
        owner = User.objects.create_user(
            email=f"market-range-owner-{index}@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        shop = Shop.objects.create(
            owner=owner,
            name=f"Market Range Shop {index}",
            slug=f"market-range-shop-{index}",
            is_active=True,
            is_public=True,
            city="Nairobi",
            service_area="Westlands",
        )
        machine = Machine.objects.create(
            shop=shop,
            name=f"Market Range Press {index}",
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
            selling_price=Decimal(per_sheet_total),
            width_mm=320,
            height_mm=450,
            is_active=True,
            is_default=True,
        )
        PrintingRate.objects.create(
            machine=machine,
            sheet_size="SRA3",
            color_mode="COLOR",
            single_price=Decimal("0.00"),
            double_price=Decimal("0.00"),
            is_active=True,
            is_default=True,
        )
        return shop

    def test_public_calculator_market_range_exposes_anonymized_min_max_and_median(self):
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name="Market range verification policy",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.15"),
            add_platform_fee_on_top=False,
        )
        shops = [
            self._create_shop_with_sheet_total(1, "274.29"),
            self._create_shop_with_sheet_total(2, "308.57"),
            self._create_shop_with_sheet_total(3, "365.71"),
        ]

        response = APIClient().post(
            "/api/calculator/public-preview/",
            {
                "product_type": "business_card",
                "quantity": 100,
                "finished_size": "90x55mm",
                "requested_paper_category": "gloss",
                "requested_gsm": 300,
                "print_sides": "SIMPLEX",
                "color_mode": "COLOR",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["matches_count"], 3)
        self.assertEqual(payload["display_mode"], "range_with_median")
        self.assertEqual(payload["market_range"]["display_mode"], "range_with_median")
        # 5 good sheets (100 @ 21-up) + 2 fixed + 1 variable (10%) = 8 billable
        # sheets per shop, marked up 1.75: 274.29→3840, 308.57→4320,
        # 365.71→5120. The market range is built from waste-inclusive prices,
        # rounded once to whole KES.
        self.assertEqual(payload["market_range"]["min"], "3840.00")
        self.assertEqual(payload["market_range"]["max"], "5120.00")
        self.assertEqual(payload["market_range"]["median"], "4320.00")
        self.assertEqual(payload["estimate_median"], "4320.00")
        self.assertNotEqual(payload["market_range"]["min"], payload["market_range"]["max"])

        payload_text = str(payload)
        for shop in shops:
            self.assertNotIn(shop.name, payload_text)
            self.assertNotIn(shop.slug, payload_text)
            self.assertNotIn(shop.owner.email, payload_text)
        forbidden_keys = {"shop_id", "shop_name", "shop_slug", "production_cost", "shop_payout", "printy_fee"}
        self.assertTrue(forbidden_keys.isdisjoint(set(self._walk_keys(payload))))

    def _set_up_market_range(self, prefix):
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name=f"Market range verification policy {prefix}",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.15"),
            add_platform_fee_on_top=False,
        )
        return [
            self._create_shop_with_sheet_total(f"{prefix}-{index}", per_sheet_total)
            for index, per_sheet_total in enumerate(["274.29", "308.57", "365.71"], start=1)
        ]

    def _market_range_payload(self):
        return {
            "product_type": "business_card",
            "quantity": 100,
            "finished_size": "90x55mm",
            "requested_paper_category": "gloss",
            "requested_gsm": 300,
            "print_sides": "SIMPLEX",
            "color_mode": "COLOR",
        }

    def test_public_calculator_prices_design_speed_tiers(self):
        self._set_up_market_range("design-speed")
        payload = self._market_range_payload()
        # Median shop client total is 4320.00. Design speed tiers reuse the
        # backend speed ramp: standard x1, faster x1.75, fastest x2.625.
        expected_medians = {
            "standard": "4320.00",
            "faster": "7560.00",
            "fastest": "11340.00",
        }

        for tier, expected_median in expected_medians.items():
            response = APIClient().post(
                "/api/calculator/public-preview/",
                {**payload, "speed_tier": tier},
                format="json",
            )
            self.assertEqual(response.status_code, 200)
            result = response.json()
            self.assertEqual(result["estimate_median"], expected_median, tier)
            self.assertEqual(result["market_range"]["median"], expected_median, tier)
            self.assertEqual(result["total"], expected_median, tier)

        faster = APIClient().post(
            "/api/calculator/public-preview/",
            {**payload, "speed_tier": "faster"},
            format="json",
        ).json()
        self.assertEqual(faster["market_range"]["min"], "6720.00")
        self.assertEqual(faster["market_range"]["max"], "8960.00")

        get_response = APIClient().get(
            "/api/calculator/public-preview/",
            {**payload, "speed_tier": "faster"},
        )
        self.assertEqual(get_response.status_code, 200)
        self.assertEqual(get_response.json()["estimate_median"], "7560.00")

    def test_public_calculator_urgency_ramp_survives_without_speed_tier_and_yields_to_it(self):
        self._set_up_market_range("design-speed-urgency")
        payload = self._market_range_payload()

        urgency = APIClient().post(
            "/api/calculator/public-preview/",
            {**payload, "urgency_type": "express"},
            format="json",
        )
        self.assertEqual(urgency.status_code, 200)
        # Existing buyer contract: express is x1.20 on the 4320.00 median.
        self.assertEqual(urgency.json()["estimate_median"], "5184.00")

        design_override = APIClient().post(
            "/api/calculator/public-preview/",
            {**payload, "speed_tier": "faster", "urgency_type": "express"},
            format="json",
        )
        self.assertEqual(design_override.status_code, 200)
        # A design speed tier is the buyer's chosen price ramp; it wins over the
        # urgency fallback instead of stacking on top of it.
        self.assertEqual(design_override.json()["estimate_median"], "7560.00")

        rejected = APIClient().post(
            "/api/calculator/public-preview/",
            {**payload, "speed_tier": "overnight"},
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("speed_tier", rejected.json()["field_errors"])

    def test_public_calculator_design_speed_tiers_carry_labels_and_derived_ready_hours(self):
        self._set_up_market_range("design-speed-hours")
        result = build_public_calculator_preview(
            {
                **self._market_range_payload(),
                "speed_tier": "faster",
                "turnaround_hours": 8,
            }
        )

        tiers = result["turnaround_tiers"]
        self.assertEqual(list(tiers), ["standard", "faster", "fastest"])
        self.assertEqual(tiers["standard"]["label"], "Standard")
        self.assertEqual(tiers["faster"]["label"], "Faster +75%")
        self.assertEqual(tiers["fastest"]["label"], "Fastest +162.5%")
        self.assertEqual(tiers["standard"]["total"], "4320.00")
        self.assertEqual(tiers["faster"]["total"], "7560.00")
        self.assertEqual(tiers["fastest"]["total"], "11340.00")
        self.assertEqual(tiers["standard"]["turnaround_hours"], 8)
        self.assertEqual(tiers["faster"]["turnaround_hours"], 4)
        self.assertEqual(tiers["fastest"]["turnaround_hours"], 2)
        self.assertEqual(result["public_pricing"]["selected_turnaround"], "faster")
        self.assertEqual(result["estimate_median"], "7560.00")

    def test_public_calculator_exposes_all_three_server_priced_speed_options(self):
        self._set_up_market_range("design-speed-options")
        payload = self._market_range_payload()

        # The buyer sees the three design speed choices priced even before they
        # pick one: the options are always built from the same standard total.
        response = APIClient().post("/api/calculator/public-preview/", payload, format="json")
        self.assertEqual(response.status_code, 200)
        options = response.json()["speed_options"]
        self.assertEqual([option["key"] for option in options], ["standard", "faster", "fastest"])
        self.assertEqual(
            [option["label"] for option in options],
            ["Standard", "Faster +75%", "Fastest +162.5%"],
        )
        self.assertEqual([option["total"] for option in options], ["4320.00", "7560.00", "11340.00"])
        self.assertEqual([option["multiplier"] for option in options], ["1.00", "1.75", "2.625"])
        self.assertEqual([option["turnaround_hours"] for option in options], [None, None, None])

        faster = APIClient().post(
            "/api/calculator/public-preview/",
            {**payload, "speed_tier": "faster", "turnaround_hours": 8},
            format="json",
        ).json()
        self.assertEqual(
            [option["total"] for option in faster["speed_options"]],
            ["4320.00", "7560.00", "11340.00"],
        )
        self.assertEqual([option["turnaround_hours"] for option in faster["speed_options"]], [8, 4, 2])

        # The marketing speed strip prices the calculator's default spec, which
        # requests no specific paper — shops use their default stock.
        default_spec = APIClient().post(
            "/api/calculator/public-preview/",
            {
                "product_type": "business_card",
                "quantity": 100,
                "finished_size": "90x55mm",
                "print_sides": "DUPLEX",
                "color_mode": "COLOR",
            },
            format="json",
        )
        self.assertEqual(default_spec.status_code, 200)
        self.assertEqual(len(default_spec.json()["speed_options"]), 3)
