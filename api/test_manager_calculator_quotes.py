"""Manager calculator quotes (law 45-48): pricing privacy, markup maths,
send/accept lifecycle, versioning, idempotency, dedupe and limits.
"""
from __future__ import annotations

import hashlib
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ClientInvite, User, UserProfile
from accounts.services.phone import set_profile_phone
from clients.services.managed_clients import visible_client_user_ids
from jobs.models import ManagedJob
from payments.models import Payment
from pricing.models import PlatformFeePolicy
from quotes.models import EmailOutbox, ManagerCalculatorQuote
from shops.models import Shop

PRICING_SNAPSHOT = {
    "currency": "KES",
    "selected_shops": [
        {
            "id": "SHOP_ID",
            "slug": "calc-shop",
            "preview": {
                "production_cost": "1234.00",
                "totals": {
                    "shop_total": "1234.00",
                    "subtotal": "1234.00",
                    "production_cost": "1234.00",
                    "grand_total": "1234.00",
                },
            },
        }
    ],
}


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ManagerCalculatorQuoteTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="calc-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Mary Manager",
            capability_overrides={"can_source_jobs": True},
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        profile.manager_verified = True
        profile.phone = "+254700000777"
        profile.phone_normalized = "254700000777"
        profile.save(update_fields=["manager_verified", "phone", "phone_normalized", "updated_at"])
        self.other_manager = User.objects.create_user(
            email="calc-other@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Other Manager",
        )
        other_profile, _ = UserProfile.objects.get_or_create(user=self.other_manager)
        other_profile.manager_verified = True
        other_profile.broker_profile_active = True
        other_profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        self.shop_owner = User.objects.create_user(
            email="calc-shop@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner, name="Calc Secret Press", slug="calc-shop", is_active=True
        )
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name="Calc policy",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.10"),
            add_platform_fee_on_top=False,
        )
        self.future = timezone.now() + timedelta(days=2)

    def _pricing_snapshot(self):
        import copy

        snapshot = copy.deepcopy(PRICING_SNAPSHOT)
        snapshot["selected_shops"][0]["id"] = self.shop.id
        return snapshot

    def _create(self, *, user=None, **overrides):
        self.api.force_authenticate(user=user or self.manager)
        body = {
            "shop": self.shop.id,
            "pricing_snapshot": self._pricing_snapshot(),
            "calculator_inputs_snapshot": {
                "product_type": "business_card",
                "quantity": 250,
                "finished_size": "85x55mm",
            },
            "markup_pct": "50",
            "client_name": "Zawadi Mwangi",
            "client_phone": "+254 712 345 678",
            "ready_by": self.future.isoformat(),
        }
        body.update(overrides)
        return self.api.post("/api/manager-quotes/", body, format="json")

    def test_create_send_stores_money_separately_and_hashes_token(self):
        response = self._create()
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body["printer_price"], "1234.00")
        self.assertEqual(body["markup_amount"], "617.00")
        self.assertEqual(body["client_price"], "1851.00")
        self.assertIs(body["fee_waived"], True)
        self.assertEqual(body["status"], "sent")
        self.assertGreaterEqual(len(body["token"]), 32)
        self.assertIn("/q/", body["link"])
        self.assertIn("Mary Manager", body["share_message"])
        self.assertIn(body["link"], body["share_message"])

        record = ManagerCalculatorQuote.objects.get(id=body["id"])
        self.assertEqual(record.token_hash, hashlib.sha256(body["token"].encode()).hexdigest())
        self.assertNotEqual(record.token_hash, body["token"])
        self.assertEqual(record.client_phone_normalized, "254712345678")
        self.assertEqual(record.quote.financial_split.client_total, Decimal("1851.00"))
        self.assertTrue(
            ClientInvite.objects.filter(
                created_by=self.manager, phone_normalized="254712345678"
            ).exists()
        )
        events = list(record.audit_logs.values_list("event", flat=True))
        self.assertEqual(events, ["created", "sent"])

    def test_fixed_markup_and_marketplace_client_pays_fee(self):
        buyer = User.objects.create_user(
            email="market@example.test", password="pass", role=User.Role.CLIENT, name="Market Buyer"
        )
        set_profile_phone(buyer, "+254733111222")
        response = self._create(
            markup_pct=None,
            markup_amount="500.00",
            client_phone="+254733111222",
            client_name="Market Buyer",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body["printer_price"], "1234.00")
        self.assertEqual(body["markup_amount"], "500.00")
        self.assertEqual(body["client_price"], "1734.00")
        self.assertIs(body["fee_waived"], False)
        record = ManagerCalculatorQuote.objects.get(id=body["id"])
        self.assertEqual(record.client_user_id, buyer.id)
        # First touch wins: marketplace client keeps origin NULL (law 3/46).
        self.assertIsNone(UserProfile.objects.get(user=buyer).origin_manager)

    def test_origin_client_fee_waived(self):
        buyer = User.objects.create_user(
            email="origin@example.test", password="pass", role=User.Role.CLIENT, name="Origin Buyer"
        )
        set_profile_phone(buyer, "+254733111333")
        profile, _ = UserProfile.objects.get_or_create(user=buyer)
        profile.origin_manager = self.manager
        profile.save(update_fields=["origin_manager", "updated_at"])
        response = self._create(client_phone="+254733111333", client_name="Origin Buyer")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIs(response.json()["fee_waived"], True)

    def test_contact_and_ready_by_validation(self):
        self.assertEqual(self._create(client_phone="", client_email="").status_code, 400)
        self.assertEqual(self._create(client_phone="12345").status_code, 400)
        past = (timezone.now() - timedelta(hours=1)).isoformat()
        self.assertEqual(self._create(ready_by=past).status_code, 400)
        self.assertEqual(self._create(markup_pct="1").status_code, 400)

    def test_email_sent_via_outbox_with_link_and_no_printer_price(self):
        response = self._create(client_email="zawadi@example.test")
        self.assertEqual(response.status_code, 201, response.content)
        token = response.json()["token"]
        outbox = EmailOutbox.objects.get(recipient_email="zawadi@example.test")
        self.assertIn(f"/q/{token}", outbox.body)
        self.assertIn("1,851", outbox.body)
        self.assertNotIn("1,234", outbox.body)
        self.assertNotIn("617", outbox.body)

        self._create(client_phone="+254712999000", client_name="No Email")
        self.assertEqual(
            EmailOutbox.objects.filter(recipient_email__icontains="no-email").count(), 0
        )

    def test_public_view_never_leaks_printer_economics_or_contacts(self):
        created = self._create(client_email="zawadi@example.test").json()
        token = created["token"]
        self.api.force_authenticate(user=None)
        response = self.api.get(f"/api/q/{token}/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["state"], "ok")
        self.assertEqual(body["kind"], "calculator")
        self.assertEqual(body["manager_name"], "Mary Manager")
        self.assertIs(body["manager_verified"], True)
        self.assertEqual(body["price"]["amount"], "1851.00")

        def walk(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    yield key, child
                    yield from walk(child)
            elif isinstance(value, list):
                for item in value:
                    yield from walk(item)

        keys = {key for key, _ in walk(body)}
        for forbidden in (
            "printer_price",
            "production_cost",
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
        ):
            self.assertNotIn(forbidden, keys)
        blob = response.content.decode().lower()
        for secret in ("1,234", "254712345678", "254700000777", "calc secret press", "mwangi"):
            self.assertNotIn(secret, blob)

        record = ManagerCalculatorQuote.objects.get(id=created["id"])
        self.assertEqual(record.status, "viewed")
        self.assertIsNotNone(record.viewed_at)
        self.assertIn("viewed", list(record.audit_logs.values_list("event", flat=True)))

    def test_draft_is_private_until_sent(self):
        created = self._create(send_now=False).json()
        self.assertEqual(created["status"], "draft")
        self.assertNotIn("token", created)
        draft_record = ManagerCalculatorQuote.objects.get(id=created["id"])
        self.assertEqual(draft_record.token_hash, "")
        self.api.force_authenticate(user=None)
        self.assertEqual(self.api.get("/api/q/anything-at-all/").status_code, 404)

        self.api.force_authenticate(user=self.manager)
        sent = self.api.post(f"/api/manager-quotes/{created['id']}/send/", {}, format="json")
        self.assertEqual(sent.status_code, 200, sent.content)
        token = sent.json()["token"]
        self.api.force_authenticate(user=None)
        self.assertEqual(self.api.get(f"/api/q/{token}/").json()["state"], "ok")

    def test_expiry_after_seven_days_configurable(self):
        created = self._create().json()
        record = ManagerCalculatorQuote.objects.get(id=created["id"])
        record.expires_at = timezone.now() - timedelta(hours=1)
        record.save(update_fields=["expires_at", "updated_at"])
        self.api.force_authenticate(user=None)
        body = self.api.get(f"/api/q/{created['token']}/").json()
        self.assertEqual(body["state"], "expired")
        record.refresh_from_db()
        self.assertEqual(record.status, "expired")
        self.assertIn("expired", list(record.audit_logs.values_list("event", flat=True)))

    def test_revise_creates_new_version_and_old_link_updates(self):
        created = self._create().json()
        self.api.force_authenticate(user=self.manager)
        revised = self.api.post(
            f"/api/manager-quotes/{created['id']}/revise/",
            {"markup_amount": "700.00", "markup_pct": None},
            format="json",
        )
        self.assertEqual(revised.status_code, 201, revised.content)
        new_body = revised.json()
        self.assertEqual(new_body["version"], 2)
        self.assertEqual(new_body["client_price"], "1934.00")

        self.api.force_authenticate(user=None)
        old_public = self.api.get(f"/api/q/{created['token']}/").json()
        self.assertEqual(old_public["state"], "updated")
        self.assertTrue(old_public["new_token"])
        new_public = self.api.get(f"/api/q/{old_public['new_token']}/")
        self.assertEqual(new_public.status_code, 200, new_public.content)

        old = ManagerCalculatorQuote.objects.get(id=created["id"])
        self.assertEqual(old.status, "superseded")
        self.assertIsNotNone(old.superseded_at)

    def test_acceptance_idempotent_and_links_client(self):
        buyer = User.objects.create_user(
            email="accept-buyer@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Accept Buyer",
        )
        set_profile_phone(buyer, "+254712345678")
        created = self._create().json()
        token = created["token"]

        self.api.force_authenticate(user=buyer)
        first = self.api.post(f"/api/q/{token}/accept/", {}, format="json")
        self.assertEqual(first.status_code, 200, first.content)
        second = self.api.post(f"/api/q/{token}/accept/", {}, format="json")
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.json()["payment_id"], second.json()["payment_id"])
        self.assertEqual(
            Payment.objects.filter(quote_id=created["quote_id"]).count(), 1
        )

        record = ManagerCalculatorQuote.objects.get(id=created["id"])
        self.assertEqual(record.client_user_id, buyer.id)
        self.assertEqual(record.quote_request.on_behalf_of_id, buyer.id)
        self.assertIn(buyer.id, visible_client_user_ids(self.manager))
        self.assertEqual(record.status, "accepted")

    def test_acceptance_rejects_wrong_client(self):
        created = self._create().json()
        stranger = User.objects.create_user(
            email="stranger@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Stranger",
        )
        set_profile_phone(stranger, "+254799999999")
        self.api.force_authenticate(user=stranger)
        response = self.api.post(f"/api/q/{created['token']}/accept/", {}, format="json")
        self.assertEqual(response.status_code, 403, response.content)

    def test_paid_transition_tags_job_manager_sourced(self):
        buyer = User.objects.create_user(
            email="paid-buyer@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Paid Buyer",
        )
        set_profile_phone(buyer, "+254712345678")
        created = self._create().json()
        self.api.force_authenticate(user=buyer)
        accepted = self.api.post(f"/api/q/{created['token']}/accept/", {}, format="json")
        payment = Payment.objects.get(id=accepted.json()["payment_id"])
        payment.status = Payment.STATUS_PAID
        payment.confirmed_at = timezone.now()
        payment.save(update_fields=["status", "confirmed_at", "updated_at"])
        record = ManagerCalculatorQuote.objects.get(id=created["id"])
        job = ManagedJob.objects.create(
            managed_reference="MJ-CALC-PAID-1",
            source_quote_request=record.quote_request,
            client=buyer,
            broker=self.manager,
            title="Paid job",
            status="payment_confirmed",
            payment_status="confirmed",
        )
        payment.managed_job = job
        payment.save(update_fields=["managed_job", "updated_at"])

        self.api.force_authenticate(user=None)
        body = self.api.get(f"/api/q/{created['token']}/").json()
        self.assertEqual(body["state"], "paid")
        record.refresh_from_db()
        self.assertEqual(record.status, "paid")
        self.assertIsNotNone(record.paid_at)
        job.refresh_from_db()
        self.assertEqual(
            job.workflow_metadata["manager_sourced"]["quote_id"], record.id
        )
        self.assertIn("paid", list(record.audit_logs.values_list("event", flat=True)))

    def test_wrong_manager_gets_404_everywhere(self):
        created = self._create().json()
        self.api.force_authenticate(user=self.other_manager)
        self.assertEqual(self.api.get(f"/api/manager-quotes/{created['id']}/").status_code, 404)
        self.assertEqual(
            self.api.post(f"/api/manager-quotes/{created['id']}/send/", {}, format="json").status_code,
            404,
        )
        self.assertEqual(
            self.api.post(
                f"/api/manager-quotes/{created['id']}/revise/",
                {"markup_amount": "800.00"},
                format="json",
            ).status_code,
            404,
        )

    @override_settings(MANAGER_QUOTE_DAILY_SEND_LIMIT=1)
    def test_daily_send_limit_returns_429(self):
        self.assertEqual(self._create().status_code, 201)
        response = self._create(client_phone="+254712999111", client_name="Second")
        self.assertEqual(response.status_code, 429, response.content)

    def test_list_returns_only_own_quotes_for_quotes_tab(self):
        mine = self._create().json()
        self._create(user=self.other_manager, client_name="Theirs")
        self.api.force_authenticate(user=self.manager)
        listing = self.api.get("/api/manager-quotes/")
        self.assertEqual(listing.status_code, 200, listing.content)
        ids = [row["id"] for row in listing.json()["results"]]
        self.assertIn(mine["id"], ids)
        self.assertEqual(len(ids), 1)
        self.assertNotIn("token", listing.json()["results"][0])

    def test_token_privacy_unknown_and_draft_tokens_are_generic(self):
        self.api.force_authenticate(user=None)
        unknown = self.api.get("/api/q/no-such-token/")
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(unknown.json(), {"state": "invalid", "detail": "This link is not valid."})
