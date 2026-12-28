"""Row 9: three-stage printer onboarding and computed onboarding_readiness.

The readiness block is derived from live rows on every call:
  score, current_stage, stages[3], can_submit_for_review,
  missing_items[{code,label,field,owner:"printer",stage,route,hint}],
  review_status/review_status_label, review_eta{hours,label,note}.

The go-live endpoint enforces the same checklist as can_submit_for_review.
"""

from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from inventory.models import Machine, Paper
from pricing.choices import ColorMode
from pricing.models import PrintingRate, ShopRateCardSetup
from setup.services import (
    ONBOARDING_STAGES,
    onboarding_readiness_for_shop,
)
from shops.models import Shop


SHOP_DETAIL_KEYS = ["shop_name", "whatsapp_number", "location_area", "standard_turnaround_hours"]


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OnboardingReadinessTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.owner = User.objects.create_user(
            email="onboard-printer@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
            name="Onboard Printer",
        )

    def _shop(self, *, details=True, paper=True, rate=True, turnaround=True, confirm=False):
        shop = Shop.objects.create(
            owner=self.owner,
            name="Readiness Press" if details else "",
            slug="readiness-press",
            is_active=True,
            is_public=True,
            phone_number="+254700111222" if details else "",
            public_whatsapp_number="+254700111222" if details else "",
            service_area="Westlands" if details else "",
            city="Nairobi" if details else "",
            standard_turnaround_hours=48 if turnaround else None,
        )
        machine = Machine.objects.filter(shop=shop).first() or Machine.objects.create(
            shop=shop, name="Press 1", max_width_mm=320, max_height_mm=450, is_active=True
        )
        if paper:
            Paper.objects.create(
                shop=shop,
                name="300gsm Art Card",
                sheet_size="SRA3",
                gsm=300,
                paper_type="GLOSS",
                buying_price=Decimal("10.00"),
                selling_price=Decimal("20.00"),
                width_mm=320,
                height_mm=450,
                is_active=True,
            )
        if rate:
            PrintingRate.objects.create(
                machine=machine,
                sheet_size="SRA3",
                color_mode=ColorMode.COLOR,
                single_price=Decimal("35.00"),
                double_price=Decimal("70.00"),
                is_active=True,
            )
        if confirm:
            ShopRateCardSetup.objects.create(shop=shop, is_confirmed=True, completed=True)
        return shop

    def _paper_payload(self, **detail_overrides):
        shop_details = {
            "shop_name": "Readiness Press",
            "whatsapp_number": "+254700111222",
            "location_area": "Westlands",
            "standard_turnaround_hours": 48,
        }
        shop_details.update(detail_overrides)
        return {
            "paper_rows": [
                {
                    "key": "300gsm_matte_art_card",
                    "paper_base_price": "35.00",
                    "single_print_base": "15.00",
                    "double_print_base": "30.00",
                    "heavy_paper_surcharge": "10.00",
                    "active": True,
                }
            ],
            "finishing_rows": [],
            "shop_details": {k: v for k, v in shop_details.items() if v not in ("", None)},
        }

    # --- pure readiness computation --------------------------------------
    def test_empty_shop_reports_three_stages_and_structured_missing_items(self):
        shop = self._shop(details=False, paper=False, rate=False, turnaround=False)
        # The auto-created default machine is active, so only the machine item is done.
        readiness = onboarding_readiness_for_shop(shop)

        self.assertEqual([stage["label"] for stage in readiness["stages"]], ["Shop details", "Prices & speeds", "Review & go live"])
        self.assertEqual([stage["key"] for stage in readiness["stages"]], [s["key"] for s in ONBOARDING_STAGES])
        self.assertFalse(readiness["can_submit_for_review"])
        self.assertEqual(readiness["current_stage"], "shop_details")
        self.assertEqual(readiness["review_status"], "draft")
        self.assertEqual(readiness["review_eta"]["hours"], 24)
        self.assertTrue(readiness["review_eta"]["label"])
        self.assertTrue(readiness["review_eta"]["note"])

        codes = [item["code"] for item in readiness["missing_items"]]
        self.assertEqual(
            codes,
            ["shop_name", "whatsapp_number", "location_area", "paper", "printing_rate", "standard_turnaround"],
        )
        for item in readiness["missing_items"]:
            self.assertEqual(item["owner"], "printer")
            self.assertTrue(item["label"])
            self.assertTrue(item["field"])
            self.assertTrue(item["route"].startswith("/printer/shop#"))
            self.assertTrue(item["hint"])
            self.assertIn(item["stage"], {"shop_details", "pricing_speed"})
        self.assertEqual(readiness["score"], 10)  # machine only

    def test_shop_details_done_moves_to_prices_and_speeds(self):
        shop = self._shop(details=True, paper=False, rate=False, turnaround=False)
        readiness = onboarding_readiness_for_shop(shop)
        self.assertEqual(readiness["current_stage"], "pricing_speed")
        self.assertEqual(readiness["score"], 40)  # 3 shop-detail items + machine
        shop_stage = readiness["stages"][0]
        self.assertTrue(shop_stage["done"])
        self.assertEqual(shop_stage["missing_count"], 0)
        self.assertNotIn("whatsapp_number", [i["code"] for i in readiness["missing_items"]])

    def test_ready_shop_can_submit_but_is_not_live_until_confirmed(self):
        shop = self._shop(details=True, paper=True, rate=True, turnaround=True)
        readiness = onboarding_readiness_for_shop(shop)
        self.assertEqual(readiness["score"], 80)
        self.assertTrue(readiness["can_submit_for_review"])
        self.assertEqual(readiness["review_status"], "ready_to_submit")
        self.assertEqual(readiness["current_stage"], "review_go_live")
        self.assertEqual(readiness["missing_items"], [])
        self.assertEqual([s["done"] for s in readiness["stages"]], [True, True, False])

    def test_confirmed_shop_is_live_with_full_score(self):
        shop = self._shop(confirm=True)
        readiness = onboarding_readiness_for_shop(shop)
        self.assertEqual(readiness["score"], 100)
        self.assertFalse(readiness["can_submit_for_review"])
        self.assertEqual(readiness["review_status"], "live")
        self.assertEqual(readiness["current_stage"], "live")
        self.assertEqual(readiness["missing_items"], [])
        self.assertEqual([s["done"] for s in readiness["stages"]], [True, True, True])

    def test_confirmed_shop_that_lost_its_paper_is_flagged_not_ready(self):
        shop = self._shop(confirm=True)
        Paper.objects.filter(shop=shop).update(is_active=False)
        readiness = onboarding_readiness_for_shop(shop)
        self.assertEqual(readiness["review_status"], "live_needs_attention")
        self.assertEqual([i["code"] for i in readiness["missing_items"]], ["paper"])
        self.assertFalse(readiness["can_submit_for_review"])
        self.assertEqual(readiness["score"], 85)  # 100 minus the 15-point paper item
        self.assertEqual(readiness["current_stage"], "pricing_speed")

    def test_no_shop_readiness_is_all_missing(self):
        readiness = onboarding_readiness_for_shop(None)
        self.assertEqual(readiness["score"], 0)
        self.assertFalse(readiness["can_submit_for_review"])
        self.assertEqual(len(readiness["missing_items"]), 7)
        self.assertEqual(readiness["current_stage"], "shop_details")

    # --- API exposure + gate --------------------------------------------
    def test_rate_card_setup_patch_and_get_carry_onboarding_readiness(self):
        self.api.force_authenticate(self.owner)
        created = self.api.post(
            "/api/shops/",
            {"name": "Readiness Press", "city": "Nairobi", "service_area": "Westlands", "phone_number": "+254700111222"},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.content)
        self.assertIn("onboarding_readiness", created.json())

        saved = self.api.patch("/api/shops/rate-card/setup/", self._paper_payload(), format="json")
        self.assertEqual(saved.status_code, 200, saved.content)
        body = saved.json()
        self.assertEqual(body["onboarding_readiness"]["review_status"], "ready_to_submit")
        self.assertTrue(body["onboarding_readiness"]["can_submit_for_review"])
        self.assertEqual(body["onboarding_readiness"]["score"], 80)

        reloaded = self.api.get("/api/shops/rate-card/setup/")
        self.assertEqual(reloaded.status_code, 200, reloaded.content)
        self.assertEqual(reloaded.json()["onboarding_readiness"]["score"], 80)

        listing = self.api.get("/api/shops/")
        self.assertEqual(listing.status_code, 200, listing.content)
        rows = listing.json()["results"] if isinstance(listing.json(), dict) else listing.json()
        shop_row = next(row for row in rows if row["slug"] == "readiness-press")
        self.assertEqual(shop_row["onboarding_readiness"]["score"], 80)
        self.assertTrue(shop_row["onboarding_readiness"]["can_submit_for_review"])

        status = self.api.get("/api/setup-status/")
        self.assertEqual(status.status_code, 200, status.content)
        self.assertEqual(status.json()["onboarding_readiness"]["score"], 80)
        self.assertTrue(status.json()["onboarding_readiness"]["review_eta"]["hours"])

    def test_go_live_blocks_until_shop_details_exist(self):
        self.api.force_authenticate(self.owner)
        shop = self._shop(details=False, paper=True, rate=True, turnaround=True)
        Shop.objects.filter(pk=shop.pk).update(public_whatsapp_number="", phone_number="", service_area="", city="")
        shop.refresh_from_db()

        blocked = self.api.post("/api/shops/rate-card/onboarding-complete/", {}, format="json")
        self.assertEqual(blocked.status_code, 400, blocked.content)
        payload = blocked.json()
        self.assertEqual(payload["code"], "rate_card_not_usable")
        self.assertIn("whatsapp_number", [s["code"] for s in payload["missing_steps"]])
        self.assertIn("location_area", [s["code"] for s in payload["missing_steps"]])
        self.assertIn("WhatsApp", payload["detail"])
        self.assertFalse(ShopRateCardSetup.objects.filter(shop=shop, is_confirmed=True).exists())

    def test_go_live_publishes_and_reports_live_readiness(self):
        self.api.force_authenticate(self.owner)
        created = self.api.post(
            "/api/shops/",
            {"name": "Readiness Press", "city": "Nairobi", "service_area": "Westlands", "phone_number": "+254700111222"},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(
            self.api.patch("/api/shops/rate-card/setup/", self._paper_payload(), format="json").status_code, 200
        )
        response = self.api.post("/api/shops/rate-card/onboarding-complete/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["completed"])
        self.assertEqual(body["onboarding_readiness"]["score"], 100)
        self.assertEqual(body["onboarding_readiness"]["review_status"], "live")
        self.assertFalse(body["onboarding_readiness"]["can_submit_for_review"])
        self.assertEqual(body["onboarding_readiness"]["missing_items"], [])
        self.assertEqual(body["onboarding_readiness"]["review_eta"]["hours"], 24)
