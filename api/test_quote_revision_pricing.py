"""Re-pricing a quote: the price prepared is the price sent, and the order follows its quantity."""

from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from pricing.models import SpeedTier
from quotes.choices import QuoteStatus
from quotes.models import QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class QuoteRevisionPricingTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(
            email="revise-manager@example.com", password="pass", role=User.Role.PARTNER, name="Amina Manager"
        )
        UserProfile.objects.update_or_create(
            user=self.manager, defaults={"manager_verified": True, "broker_profile_active": True}
        )
        self.buyer = User.objects.create_user(
            email="revise-client@example.com", password="pass", role=User.Role.CLIENT, name="Wanjiku Buyer"
        )
        owner = User.objects.create_user(email="revise-shop@example.com", password="pass", role=User.Role.PRODUCTION)
        self.shop = Shop.objects.create(owner=owner, name="Mwangaza Press", slug="revise-press", is_active=True)
        for key, multiplier, order in (("standard", "1.000", 10), ("faster", "1.750", 20)):
            SpeedTier.objects.update_or_create(
                key=key,
                defaults={
                    "label": key.title(),
                    "multiplier": Decimal(multiplier),
                    "target_turnaround_hours": {"default": 48 if key == "standard" else 24},
                    "sort_order": order,
                },
            )
        self.request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            status=QuoteStatus.SUBMITTED,
            customer_name="Wanjiku Buyer",
            request_snapshot={"calculator_inputs": {"product_type": "business_card", "quantity": 700}},
        )
        self.item = self.request.items.create(item_type="CUSTOM", title="Business Cards", quantity=700)

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        client.defaults["HTTP_HOST"] = "localhost"
        return client

    def allow_faster(self):
        response = self.api(self.shop.owner).post(
            "/api/pricing/shop-speed-settings/",
            {"shop": self.shop.id, "tiers": [{"key": "faster", "enabled": True, "hours": 24}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def prepare(self, production, quantity=None, priced_quantity=None):
        body = {
            "shop": self.shop.id,
            "pricing_snapshot": {
                "currency": "KES",
                "selected_shops": [
                    {
                        "id": self.shop.id,
                        "slug": self.shop.slug,
                        "preview": {"quantity": priced_quantity or quantity or 700, "totals": {"subtotal": production, "grand_total": production}},
                    }
                ],
            },
            "markup_pct": "25",
        }
        if quantity:
            body["quantity"] = quantity
        return self.api(self.manager).post(f"/api/dashboard/partner/quotes/{self.request.id}/prepare/", body, format="json")

    def send(self, **body):
        response = self.api(self.manager).post(
            f"/api/dashboard/partner/quotes/{self.request.id}/send-to-client/", body, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.request.refresh_from_db()
        return Decimal(response.data["pricing"]["final_client_price"])

    def test_a_new_price_after_a_faster_quote_is_sent_as_prepared(self):
        self.allow_faster()
        prepared = Decimal(self.prepare("4000.00").data["manager_total_to_client"])
        self.assertGreater(self.send(speed_tier="faster"), prepared)
        self.assertEqual(self.request.speed_tier, "faster")
        again = Decimal(self.prepare("4000.00").data["manager_total_to_client"])
        self.assertEqual(again, prepared)
        self.assertEqual(self.send(), prepared)
        self.assertEqual(self.request.speed_tier, "standard")
        self.assertEqual(self.request.speed_multiplier, Decimal("1.00"))

    def test_sending_the_same_faster_quote_twice_does_not_stack_the_uplift(self):
        self.allow_faster()
        self.prepare("4000.00")
        first = self.send(speed_tier="faster")
        self.assertEqual(self.send(speed_tier="faster"), first)

    def test_new_quantity_changes_the_order_only_when_the_price_is_sent(self):
        self.prepare("4000.00")
        self.send()
        old_quote = self.request.quotes.get(client_quote_status="sent")
        response = self.prepare("4500.00", quantity=800)
        self.assertEqual(response.status_code, 201, response.data)
        self.item.refresh_from_db()
        self.request.refresh_from_db()
        self.assertEqual((self.item.quantity, self.request.request_snapshot["calculator_inputs"]["quantity"]), (700, 700))
        self.send()
        self.item.refresh_from_db()
        self.assertEqual((self.item.quantity, self.request.request_snapshot["calculator_inputs"]["quantity"]), (800, 800))
        accept = self.api(self.buyer).post(f"/api/client/responses/{old_quote.id}/accept/")
        self.assertEqual(accept.status_code, 400)
        row = self.api(self.manager).get(f"/api/dashboard/partner/quotes/{self.request.id}/").data["quote"]
        self.assertEqual(row["client_request"]["quantity"], 800)

    def test_a_refused_send_leaves_the_order_and_the_old_offer_alone(self):
        self.prepare("4000.00")
        self.send()
        old_quote = self.request.quotes.get(client_quote_status="sent")
        self.prepare("4500.00", quantity=800)
        refused = self.api(self.manager).post(
            f"/api/dashboard/partner/quotes/{self.request.id}/send-to-client/", {"speed_tier": "faster"}, format="json"
        )
        self.assertEqual(refused.status_code, 400)  # this shop does not offer "faster"
        self.item.refresh_from_db()
        self.request.refresh_from_db()
        old_quote.refresh_from_db()
        self.assertEqual((self.item.quantity, self.request.request_snapshot["calculator_inputs"]["quantity"]), (700, 700))
        self.assertEqual(old_quote.client_quote_status, "sent")

    def test_the_client_is_told_the_old_and_new_price_when_the_quantity_changes(self):
        self.prepare("4000.00")
        old = self.send()
        self.prepare("4500.00", quantity=800)
        new = self.send()
        self.assertTrue(self.request.price_updated)
        self.assertEqual((self.request.price_updated_old_total, self.request.price_updated_new_total), (old, new))
        # Accepting needs the client's confirmation of the change, and says so.
        url = f"/api/client/responses/{self.request.quotes.get(client_quote_status='sent').id}"
        refused = self.api(self.buyer).post(f"{url}/accept/")
        self.assertEqual((refused.status_code, refused.data["code"]), (400, "change_not_acknowledged"))
        self.assertEqual(self.api(self.buyer).post(f"{url}/acknowledge/").status_code, 200)
        self.assertEqual(self.api(self.buyer).post(f"{url}/accept/").status_code, 200)

    def test_quantity_must_be_the_one_that_was_priced(self):
        response = self.prepare("4000.00", quantity=800, priced_quantity=700)
        self.assertEqual(response.status_code, 400)

    def test_several_items_cannot_share_one_new_quantity(self):
        self.request.items.create(item_type="CUSTOM", title="Flyers", quantity=100)
        self.assertEqual(self.prepare("4000.00", quantity=800).status_code, 400)
