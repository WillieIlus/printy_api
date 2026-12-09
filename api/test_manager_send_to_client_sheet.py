"""Manager "Send to your client" sheet: speed price + markup, fee, email, lists.

The client price starts from the speed card the manager picked (the same number
the calculator shows), the printer receives its speed-adjusted cost, and a
manager-added client carries no Printy fee (law 46, 49).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ClientInvite, User, UserProfile
from inventory.models import Machine, Paper
from pricing.models import PlatformFeePolicy, PrintingRate, ShopSpeedTierOptIn, SpeedTier
from quotes.models import EmailOutbox, ManagerCalculatorQuote
from shops.models import Shop

SPEC = {
    "product_type": "business_card",
    "quantity": 100,
    "finished_size": "90x55mm",
    "requested_paper_category": "gloss",
    "requested_gsm": 300,
    "print_sides": "SIMPLEX",
    "color_mode": "COLOR",
}
FORBIDDEN_KEYS = {
    "printer_price",
    "production_cost",
    "production_total",
    "markup",
    "markup_amount",
    "printy_fee",
    "breakdown",
    "cost_lines",
    "shop_name",
    "client_phone",
    "client_email",
    "manager_phone",
    "manager_email",
}


def _percent_of(amount: int, pct: str) -> int:
    return int((Decimal(amount) * Decimal(pct) / Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _walk_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _walk_keys(child)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ManagerSendToClientSheetTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="sheet-manager@example.test",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Sheet Manager",
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.buyer = User.objects.create_user(
            email="sheet-buyer@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Sheet Buyer",
        )
        self.shop = self._create_priced_shop()
        ShopSpeedTierOptIn.objects.create(
            shop=self.shop, tier=SpeedTier.objects.get(key="faster"), is_active=True
        )
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name="Sheet policy",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.10"),
            add_platform_fee_on_top=False,
        )

    def _create_priced_shop(self):
        owner = User.objects.create_user(
            email="sheet-shop-owner@example.test",
            password="pass12345",
            role=User.Role.PRODUCTION,
        )
        shop = Shop.objects.create(
            owner=owner,
            name="Sheet Secret Press",
            slug="sheet-secret-press",
            is_active=True,
            is_public=True,
            city="Nairobi",
            service_area="Westlands",
        )
        machine = Machine.objects.create(
            shop=shop,
            name="Sheet Press",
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
            selling_price=Decimal("274.29"),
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
        )
        return shop

    def _body(self, **overrides):
        body = {
            "calculator_inputs_snapshot": {**SPEC, "speed_tier": "faster"},
            "speed_tier": "faster",
            "markup_pct": "0",
            "client_name": "Zawadi Mwangi",
            "client_phone": "",
            "client_email": "zawadi@example.test",
            "note": "Matt finish please",
            "send_now": True,
        }
        body.update(overrides)
        return body

    def _speed_card(self, tier):
        preview = APIClient().post("/api/calculator/public-preview/", {**SPEC, "speed_tier": tier}, format="json")
        self.assertEqual(preview.status_code, 200, preview.content)
        option = next(row for row in preview.json()["speed_options"] if row["key"] == tier)
        return int(Decimal(option["total"]).quantize(Decimal("1")))

    def _speed_terms(self, tier="faster"):
        self.api.force_authenticate(user=self.manager)
        response = self.api.post(
            "/api/manager-quotes/speed-option/",
            {"calculator_inputs_snapshot": {**SPEC, "speed_tier": tier}, "speed_tier": tier},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _send(self, **overrides):
        self.api.force_authenticate(user=self.manager)
        with self.captureOnCommitCallbacks(execute=True):
            return self.api.post("/api/manager-quotes/", self._body(**overrides), format="json")

    def test_client_pays_the_speed_card_price_plus_markup(self):
        base = self._speed_card("faster")

        no_markup = self._send()
        self.assertEqual(no_markup.status_code, 201, no_markup.content)
        self.assertEqual(no_markup.json()["client_price"], f"{base:.2f}")

        percent = self._send(markup_pct="10")
        self.assertEqual(percent.status_code, 201, percent.content)
        self.assertEqual(percent.json()["client_price"], f"{base + _percent_of(base, '10'):.2f}")

        fixed = self._send(markup_pct=None, markup_amount="300")
        self.assertEqual(fixed.status_code, 201, fixed.content)
        self.assertEqual(fixed.json()["client_price"], f"{base + 300:.2f}")

    def test_printer_gets_the_speed_cost_and_a_manager_added_client_pays_no_printy_fee(self):
        terms = self._speed_terms("faster")
        base = self._speed_card("faster")

        response = self._send(markup_pct="10")
        self.assertEqual(response.status_code, 201, response.content)
        record = ManagerCalculatorQuote.objects.get(id=response.json()["id"])

        self.assertEqual(record.printer_price, Decimal(terms["production_total"]))
        self.assertEqual(record.client_price, Decimal(base + _percent_of(base, "10")))
        self.assertEqual(record.markup_amount, record.client_price - record.printer_price)
        self.assertTrue(record.fee_waived)
        self.assertEqual(record.printy_fee, Decimal("0.00"))
        self.assertEqual(record.quote.financial_split.printy_fee, Decimal("0.00"))
        self.assertEqual(record.quote.financial_split.client_total, record.client_price)
        self.assertEqual(record.quote_request.speed_tier, "faster")

    def test_ready_by_defaults_to_the_printer_ready_time_and_can_be_set(self):
        terms = self._speed_terms("faster")

        defaulted = self._send()
        self.assertEqual(defaulted.status_code, 201, defaulted.content)
        record = ManagerCalculatorQuote.objects.get(id=defaulted.json()["id"])
        self.assertIsNotNone(record.ready_by)
        self.assertLess(abs((record.ready_by - datetime.fromisoformat(terms["ready_by"])).total_seconds()), 5)

        chosen = timezone.now() + timedelta(days=5)
        edited = self._send(ready_by=chosen.isoformat())
        self.assertEqual(edited.status_code, 201, edited.content)
        self.assertEqual(
            ManagerCalculatorQuote.objects.get(id=edited.json()["id"]).ready_by.replace(microsecond=0),
            chosen.replace(microsecond=0),
        )

    def test_a_price_that_moved_since_the_sheet_opened_is_refused(self):
        base = self._speed_card("faster")

        stale = self._send(expected_price=str(base + 1))
        self.assertEqual(stale.status_code, 409, stale.content)

        current = self._send(expected_price=str(base))
        self.assertEqual(current.status_code, 201, current.content)

    def test_a_speed_the_printer_does_not_offer_is_refused(self):
        response = self._send(speed_tier="fastest", calculator_inputs_snapshot={**SPEC, "speed_tier": "fastest"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("does not offer", str(response.json()))

    def test_printy_emails_the_client_a_secure_link_that_expires_and_shows_no_printer_price(self):
        response = self._send(markup_pct="10")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        token = body["token"]

        outbox = EmailOutbox.objects.get(
            recipient_email="zawadi@example.test",
            context__kind="manager_calculator_quote",
        )
        self.assertEqual(outbox.status, EmailOutbox.Status.SENT)
        self.assertIn(f"/q/{token}", outbox.body)
        self.assertIn("expires on", outbox.body)
        self.assertIn(f"KES {Decimal(body['client_price']):,.0f}", outbox.body)
        record = ManagerCalculatorQuote.objects.get(id=body["id"])
        printer = f"{record.printer_price:,.0f}"
        self.assertNotIn(printer, outbox.body)
        self.assertNotIn("markup", outbox.body.lower())
        self.assertNotIn("printer", outbox.body.lower())
        self.assertTrue(any(f"/q/{token}" in message.body for message in mail.outbox))

    def test_an_email_only_client_is_linked_to_the_clients_list_and_quotes_list(self):
        response = self._send(client_name="Email Only Client", client_email="email-only@example.test")
        self.assertEqual(response.status_code, 201, response.content)
        record = ManagerCalculatorQuote.objects.get(id=response.json()["id"])
        self.assertTrue(record.fee_waived)

        self.api.force_authenticate(user=self.manager)
        clients = self.api.get("/api/dashboard/partner/clients/")
        self.assertEqual(clients.status_code, 200, clients.content)
        self.assertIn("Email Only Client", [row["name"] for row in clients.json()["results"]])

        quotes = self.api.get("/api/manager-quotes/")
        self.assertEqual(quotes.status_code, 200, quotes.content)
        self.assertIn(response.json()["id"], [row["id"] for row in quotes.json()["results"]])

    def test_a_phone_client_is_added_as_a_pending_invite_on_the_clients_list(self):
        response = self._send(
            client_name="Phone Client",
            client_phone="0712 999 888",
            client_email="",
        )
        self.assertEqual(response.status_code, 201, response.content)
        invite = ClientInvite.objects.get(phone_normalized="254712999888")
        self.assertEqual(invite.created_by_id, self.manager.id)
        record = ManagerCalculatorQuote.objects.get(id=response.json()["id"])
        self.assertTrue(record.fee_waived)

        self.api.force_authenticate(user=self.manager)
        clients = self.api.get("/api/dashboard/partner/clients/")
        rows = clients.json()["results"]
        self.assertTrue(any(row["name"] == "Phone Client" and row.get("status") == "invite_pending" for row in rows))

    def test_speed_terms_are_for_managers_only(self):
        self.api.force_authenticate(user=self.buyer)
        response = self.api.post(
            "/api/manager-quotes/speed-option/",
            {"calculator_inputs_snapshot": SPEC, "speed_tier": "faster"},
            format="json",
        )
        self.assertEqual(response.status_code, 403, response.content)

    def test_public_link_shows_only_the_final_price_and_the_manager(self):
        response = self._send(markup_pct="10")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        record = ManagerCalculatorQuote.objects.get(id=body["id"])

        self.api.force_authenticate(user=None)
        public = self.api.get(f"/api/q/{body['token']}/")
        self.assertEqual(public.status_code, 200, public.content)
        payload = public.json()
        self.assertEqual(payload["state"], "ok")
        self.assertEqual(payload["manager_name"], "Sheet Manager")
        self.assertIs(payload["manager_verified"], True)
        self.assertEqual(payload["price"]["amount"], body["client_price"])
        self.assertIsNotNone(payload["ready_at"])
        self.assertFalse(FORBIDDEN_KEYS & set(_walk_keys(payload)))
        blob = public.content.decode()
        self.assertNotIn(f"{record.printer_price:,.0f}", blob)
        self.assertNotIn(str(record.printer_price), blob)
        self.assertNotIn("zawadi@example.test", blob)
        self.assertNotIn("Secret", blob)

    def test_revising_a_speed_quote_keeps_the_speed_and_the_speed_card_basis(self):
        base = self._speed_card("faster")
        created = self._send().json()
        self.api.force_authenticate(user=self.manager)
        revised = self.api.post(
            f"/api/manager-quotes/{created['id']}/revise/",
            {"markup_pct": "5"},
            format="json",
        )
        self.assertEqual(revised.status_code, 201, revised.content)
        self.assertEqual(revised.json()["client_price"], f"{base + _percent_of(base, '5'):.2f}")
        self.assertEqual(revised.json()["version"], 2)
        new_record = ManagerCalculatorQuote.objects.get(id=revised.json()["id"])
        self.assertEqual(new_record.quote_request.speed_tier, "faster")
