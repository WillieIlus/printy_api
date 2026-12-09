"""End-to-end proof: a manager prices a job, marks it up, sends it to their
own client, Printy emails the link, the client views it without an account,
accepts, and pays through the existing escrow (M-Pesa stub) flow.

This walks the six required points in order:

1. Manager prices a job (printer price + spec are manager-only).
2. Manager adds a markup; client price = printer price + markup.
3. Manager sends to a named client with a phone/email and a ready-by time.
4. Printy sends the email; the response carries the WhatsApp message and link
   used by the "Open WhatsApp" and "Copy link" buttons.
5. The client opens the link anonymously, sees only the safe projection, then
   accepts and pays through the existing escrow flow.
6. The client never sees the printer price, markup, breakdown or any contact.
"""
from __future__ import annotations

import copy
from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from accounts.services.phone import set_profile_phone
from payments.models import Payment
from pricing.models import PlatformFeePolicy
from quotes.models import EmailOutbox, ManagerCalculatorQuote
from shops.models import Shop

PRICING_SNAPSHOT = {
    "currency": "KES",
    "selected_shops": [
        {
            "id": "SHOP_ID",
            "slug": "e2e-calc-shop",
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

FORBIDDEN_PUBLIC_KEYS = {
    "printer_price",
    "production_cost",
    "markup",
    "markup_amount",
    "markup_value",
    "markup_kind",
    "printy_fee",
    "breakdown",
    "cost_lines",
    "shop_name",
    "client_phone",
    "client_email",
    "manager_phone",
    "manager_email",
}


def _walk_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _walk_keys(child)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    MPESA_ENVIRONMENT="test",
    MPESA_FORCE_STUB=True,
    MPESA_CALLBACK_SECRET="",
    MPESA_CALLBACK_SECRET_REQUIRED=False,
)
class ManagerQuoteFlowEndToEndTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="e2e-manager@example.test",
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

        self.client_user = User.objects.create_user(
            email="e2e-client@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Zawadi Mwangi",
        )
        set_profile_phone(self.client_user, "+254712345678")

        self.shop_owner = User.objects.create_user(
            email="e2e-shop@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="E2E Secret Press",
            slug="e2e-calc-shop",
            is_active=True,
        )
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name="E2E policy",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.10"),
            add_platform_fee_on_top=False,
        )
        self.ready_by = timezone.now() + timedelta(days=2)

    def _pricing_snapshot(self):
        snapshot = copy.deepcopy(PRICING_SNAPSHOT)
        snapshot["selected_shops"][0]["id"] = self.shop.id
        return snapshot

    def _send_quote(self):
        self.api.force_authenticate(user=self.manager)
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
            "client_email": "e2e-client@example.test",
            "ready_by": self.ready_by.isoformat(),
            "send_now": True,
        }
        # The email send is deferred to on_commit; run it inside this block so
        # the test proves the real delivery path, not just an outbox row.
        with self.captureOnCommitCallbacks(execute=True):
            return self.api.post("/api/manager-quotes/", body, format="json")

    def test_points_1_to_6_manager_quote_reaches_client_and_paid_escrow(self):
        # ---- Point 1 + 2: price the job and add a 50% markup -------------
        created = self._send_quote()
        self.assertEqual(created.status_code, 201, created.content)
        record_payload = created.json()
        self.assertEqual(record_payload["printer_price"], "1234.00")
        self.assertEqual(record_payload["markup_amount"], "617.00")
        self.assertEqual(record_payload["client_price"], "1851.00")
        self.assertEqual(record_payload["status"], "sent")
        record = ManagerCalculatorQuote.objects.get(id=record_payload["id"])
        self.assertEqual(record.quote.financial_split.production_cost, Decimal("1234.00"))
        self.assertEqual(record.quote.financial_split.client_total, Decimal("1851.00"))

        # ---- Point 3: the client details and ready-by are stored --------
        self.assertEqual(record.client_name, "Zawadi Mwangi")
        self.assertEqual(record.client_phone_normalized, "254712345678")
        self.assertEqual(record.client_email, "e2e-client@example.test")
        self.assertIsNotNone(record.ready_by)

        # ---- Point 4a: Printy actually emails the client ----------------
        outbox = EmailOutbox.objects.get(
            recipient_email="e2e-client@example.test",
            context__kind="manager_calculator_quote",
        )
        self.assertEqual(outbox.status, EmailOutbox.Status.SENT)
        emailed = next(
            message
            for message in mail.outbox
            if record_payload["token"] in message.body
        )
        self.assertIn("e2e-client@example.test", emailed.to)
        self.assertIn(record_payload["token"], outbox.body)
        self.assertIn("1,851", outbox.body)
        self.assertNotIn("1,234", outbox.body)
        self.assertNotIn("617", outbox.body)
        self.assertIn(record_payload["token"], emailed.body)

        # ---- Point 4b: WhatsApp + Copy link share payload ---------------
        self.assertTrue(record_payload["link"].startswith("https://"))
        self.assertIn("/q/", record_payload["link"])
        self.assertIn(record_payload["link"], record_payload["share_message"])
        self.assertIn("Mary Manager", record_payload["share_message"])
        self.assertNotIn("1,234", record_payload["share_message"])
        self.assertNotIn("254700000777", record_payload["share_message"])

        # ---- Point 5: anonymous view of the public link ----------------
        token = record_payload["token"]
        self.api.force_authenticate(user=None)
        public = self.api.get(f"/api/q/{token}/")
        self.assertEqual(public.status_code, 200, public.content)
        body = public.json()
        self.assertEqual(body["state"], "ok")
        self.assertEqual(body["kind"], "calculator")
        self.assertEqual(body["manager_name"], "Mary Manager")
        self.assertIs(body["manager_verified"], True)
        self.assertEqual(body["price"]["amount"], "1851.00")
        self.assertIsNotNone(body["ready_at"])
        self.assertTrue(body["items"])
        self.assertEqual(body["items"][0]["quantity"], 250)

        # ---- Point 6: nothing private in the public projection ---------
        self.assertFalse(FORBIDDEN_PUBLIC_KEYS & set(_walk_keys(body)))
        blob = public.content.decode().lower()
        for secret in ("1,234", "617.00", "e2e secret press", "254700000777", "e2e-client@example.test"):
            self.assertNotIn(secret, blob)

        # ---- Point 5b: the matching client accepts ---------------------
        self.api.force_authenticate(user=self.client_user)
        accepted = self.api.post(f"/api/q/{token}/accept/", {}, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.content)
        accepted_body = accepted.json()
        payment_id = accepted_body["payment_id"]
        self.assertEqual(accepted_body["state"], "accepted")
        self.assertEqual(accepted_body["client_price"], "1851.00")

        # Signed in, the same link returns the open payment so the client can
        # pay (the anonymous view never carries it).
        refreshed = self.api.get(f"/api/q/{token}/").json()
        self.assertEqual(refreshed["state"], "accepted")
        self.assertEqual(refreshed["payment_id"], payment_id)
        self.assertEqual(refreshed["payment_status"], Payment.STATUS_PENDING)

        # The manager confirms they already hold the artwork, as the existing
        # escrow flow requires before money can move (manager quote page).
        self.api.force_authenticate(user=self.manager)
        holds = self.api.post(
            f"/api/quote-requests/{record.quote_request_id}/artwork/",
            {"action": "manager_holds", "note": "Artwork received directly."},
            format="json",
        )
        self.assertEqual(holds.status_code, 200, holds.content)

        # ---- Point 5c: pay through the existing M-Pesa escrow flow -----
        stk = self.api.post(
            "/api/payments/stk-push/",
            {"payment_id": payment_id, "phone_number": "0712345678"},
            format="json",
        )
        self.assertEqual(stk.status_code, 201, stk.content)
        payment = Payment.objects.get(id=payment_id)
        self.assertIn(
            payment.status,
            {Payment.STATUS_PENDING, Payment.STATUS_PROCESSING},
        )
        stk_request = payment.mpesa_stk_requests.order_by("-id").first()
        self.assertIsNotNone(stk_request)

        callback = self.api.post(
            "/api/payments/mpesa-callback/",
            {
                "Body": {
                    "stkCallback": {
                        "CheckoutRequestID": stk_request.checkout_request_id,
                        "MerchantRequestID": stk_request.merchant_request_id,
                        "ResultCode": 0,
                        "ResultDesc": "Success",
                        "CallbackMetadata": {
                            "Item": [
                                {"Name": "Amount", "Value": "1851.00"},
                                {"Name": "MpesaReceiptNumber", "Value": "E2ERCPT1"},
                            ]
                        },
                    }
                }
            },
            format="json",
        )
        self.assertEqual(callback.status_code, 200, callback.content)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)

        # ---- Final: the client's link now says paid, still no leaks -----
        self.api.force_authenticate(user=self.client_user)
        paid = self.api.get(f"/api/q/{token}/")
        self.assertEqual(paid.status_code, 200, paid.content)
        paid_body = paid.json()
        self.assertEqual(paid_body["state"], "paid")
        self.assertFalse(FORBIDDEN_PUBLIC_KEYS & set(_walk_keys(paid_body)))
        paid_blob = paid.content.decode().lower()
        for secret in ("1,234", "617.00", "e2e secret press", "254700000777", "e2e-client@example.test"):
            self.assertNotIn(secret, paid_blob)

        record.refresh_from_db()
        self.assertEqual(record.status, ManagerCalculatorQuote.Status.PAID)
        self.assertIsNotNone(record.paid_at)
