"""Completed job -> money reaches manager/printer, earner-visibly.

Covers the gaps the payout engine tests (jobs/test_auto_payouts.py) do not:
- the Africa's Talking provider selection and its local console fallback,
- earner-facing ``next_action`` text derived from stored payout state,
- ``GET /api/payouts/mine/`` totals + account notice for both roles,
- the local phone-verification loop through the console fake provider.

No payout date is ever asserted: none of these texts may promise one.
"""

from __future__ import annotations

import re
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from accounts.services.phone import set_profile_phone
from clients.models import MessageDelivery
from clients.services import messaging
from clients.services.messaging import AfricaTalkingMessagingProvider, ConsoleMessagingProvider
from config.test_settings import TEST_B2C_SETTINGS
from jobs import auto_payouts
from jobs.choices import JobAssignmentStatus, ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import JobAssignment, ManagedJob, ManagedJobPayout
from payments.models import Payment
from pricing.models import PlatformFeePolicy
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteFinancialSplit, QuoteRequest
from shops.models import Shop

P = ManagedJobPayout
ON = override_settings(**TEST_B2C_SETTINGS)


class FakeB2C:
    def __init__(self):
        self.calls = []

    def send(self, *, msisdn, amount, originator_conversation_id, remarks, occasion=""):
        self.calls.append({"msisdn": msisdn, "amount": amount, "key": originator_conversation_id})
        return {
            "ConversationID": f"AG_CONV_{originator_conversation_id}",
            "OriginatorConversationID": originator_conversation_id,
            "ResponseCode": "0",
        }


class EarnerVisibilityBase(TestCase):
    def setUp(self):
        PlatformFeePolicy.objects.update(is_active=False)
        self.policy = PlatformFeePolicy.objects.create(name="Earner visibility policy", is_active=True)
        self.client_user = User.objects.create_user(email="ev-client@example.com", password="x", role=User.Role.CLIENT)
        self.manager = User.objects.create_user(
            email="ev-manager@example.com", password="x", role=User.Role.PARTNER, partner_profile_enabled=True
        )
        self.printer = User.objects.create_user(email="ev-printer@example.com", password="x", role=User.Role.PRODUCTION)
        self.shop = Shop.objects.create(owner=self.printer, name="EV Press", slug="ev-press", is_active=True)
        self.job = self.make_job()

    @staticmethod
    def verify_phone(user, number):
        UserProfile.objects.update_or_create(
            user=user, defaults={"phone_normalized": number, "phone_verified_at": timezone.now()}
        )

    def make_job(self, *, status=ManagedJobStatus.COMPLETED, tag="1"):
        request = QuoteRequest.objects.create(
            shop=self.shop, created_by=self.client_user, customer_name="EV", status=QuoteStatus.CLOSED,
            request_snapshot={},
        )
        quote = Quote.objects.create(
            quote_request=request, shop=self.shop, created_by=self.manager, status=QuoteOfferStatus.ACCEPTED,
            total=Decimal("1200.00"),
        )
        QuoteFinancialSplit.objects.create(
            quote=quote, policy_used=self.policy, production_cost=Decimal("800.00"),
            broker_client_price=Decimal("1200.00"), gross_margin=Decimal("400.00"),
            printer_side_fee=Decimal("0.00"), broker_margin_fee=Decimal("160.00"),
            printy_fee=Decimal("160.00"), shop_payout=Decimal("800.00"),
            manager_payout=Decimal("240.00"), broker_payout=Decimal("240.00"),
            client_total=Decimal("1200.00"), max_allowed_client_price=Decimal("2400.00"),
            applied_markup_multiple=Decimal("1.5000"),
        )
        job = ManagedJob.objects.create(
            managed_reference=f"MJ-EV-{tag}", title="Earner visibility job",
            source_quote_request=request, source_quote=quote, client=self.client_user,
            broker=self.manager, assigned_shop=self.shop, created_by=self.manager,
            status=status, payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1200.00"), printy_fee=Decimal("160.00"),
            broker_payout=Decimal("240.00"), delivered_at=timezone.now(),
            completed_at=timezone.now() if status == ManagedJobStatus.COMPLETED else None,
            completion_method=ManagedJob.COMPLETION_BUYER_HANDOVER if status == ManagedJobStatus.COMPLETED else "",
        )
        JobAssignment.objects.create(
            managed_job=job, assigned_shop=self.shop, source_quote=quote,
            shop_payout=Decimal("800.00"), status=JobAssignmentStatus.COMPLETED,
        )
        Payment.objects.create(
            quote=quote, managed_job=job, payer=self.client_user, amount=Decimal("1200.00"),
            status=Payment.STATUS_PAID, mpesa_receipt_number=f"PAID{tag}",
        )
        return job

    def make_payout(self, *, recipient, role, amount, status=P.STATUS_PENDING, waiting_reason="", **kw):
        return P.objects.create(
            managed_job=self.job, recipient=recipient, recipient_role=role,
            amount=Decimal(amount), status=status, waiting_reason=waiting_reason, **kw,
        )


@override_settings(MESSAGE_PROVIDER="africastalking", AFRICAS_TALKING_USERNAME="", AFRICAS_TALKING_API_KEY="", AFRICAS_TALKING_SENDER_ID="")
class ProviderSelectionTests(TestCase):
    def test_missing_credentials_fall_back_to_console_fake_locally(self):
        with mock.patch.object(messaging.logger, "warning") as warn:
            provider = messaging.get_provider()
        self.assertIsInstance(provider, ConsoleMessagingProvider)
        self.assertTrue(any("console SMS fake" in str(c) for c in warn.call_args_list))
        with mock.patch.object(messaging.logger, "warning") as warn_send:
            result = provider.send(
                recipient="254712345678",
                body="Your Printy verification code is 123456.",
                channel=MessageDelivery.Channel.SMS,
            )
        self.assertTrue(result.ok)
        self.assertTrue(any("123456" in str(c) for c in warn_send.call_args_list))

    def test_missing_credentials_fail_loudly_outside_dev(self):
        with mock.patch.object(messaging, "stub_messaging_allowed", return_value=False):
            provider = messaging.get_provider()
        self.assertIsInstance(provider, AfricaTalkingMessagingProvider)
        result = provider.send(recipient="254712345678", body="hi", channel=MessageDelivery.Channel.SMS)
        self.assertFalse(result.ok)
        self.assertIn("not configured", result.error)

    @override_settings(AFRICAS_TALKING_USERNAME="sandbox", AFRICAS_TALKING_API_KEY="key", AFRICAS_TALKING_SENDER_ID="PRINTY")
    def test_configured_africastalking_is_selected(self):
        self.assertIsInstance(messaging.get_provider(), AfricaTalkingMessagingProvider)


class NextActionTests(EarnerVisibilityBase):
    def row(self, **kw):
        # One payout row per (job, role) is the double-pay guard; reset it
        # between cases instead of stacking rows.
        P.objects.filter(managed_job=self.job, recipient_role=P.RECIPIENT_ROLE_MANAGER).delete()
        payout = self.make_payout(recipient=self.manager, role=P.RECIPIENT_ROLE_MANAGER, amount="240.00", **kw)
        return auto_payouts.payout_row(payout, admin=False)

    def test_earner_next_actions_are_truthful_and_dateless(self):
        cases = [
            (dict(status=P.STATUS_RELEASED), "Paid to your M-Pesa number."),
            (dict(status=P.STATUS_PROCESSING), "Sending to M-Pesa now"),
            (dict(status=P.STATUS_FAILED), "did not go through"),
            (dict(status=P.STATUS_NEEDS_REVIEW), "Printy is checking this payout"),
            (dict(waiting_reason=auto_payouts.WAIT_PHONE_MISSING), "Add and confirm your M-Pesa phone number"),
            (dict(waiting_reason=auto_payouts.WAIT_PHONE_INVALID), "Update your M-Pesa phone number"),
            (dict(waiting_reason=auto_payouts.WAIT_PHONE_UNVERIFIED), "Confirm your phone number with the SMS code"),
            (dict(waiting_reason=auto_payouts.WAIT_DISPUTE_OPEN), "On hold while the dispute is open"),
            (dict(waiting_reason=auto_payouts.WAIT_PAYMENT_NOT_VERIFIED), "Waiting for the client's payment"),
            (dict(waiting_reason=auto_payouts.WAIT_JOB_NOT_COMPLETED), "Waiting for the job to be completed"),
        ]
        for kw, fragment in cases:
            row = self.row(**kw)
            self.assertIn(fragment, row["next_action"], kw)
            # No payout date may ever be promised by these texts.
            self.assertNotRegex(row["next_action"].lower(), r"tomorrow|within \d|by (mon|tue|wed|thu|fri|sat|sun)|\d{4}-\d{2}-\d{2}")

    def test_released_row_keeps_amount_and_reference(self):
        row = self.row(status=P.STATUS_RELEASED, transfer_reference="UBX999")
        self.assertEqual(row["amount"], "240.00")
        self.assertEqual(row["transfer_reference"], "UBX999")


class MyPayoutsViewTests(EarnerVisibilityBase):
    def setUp(self):
        super().setUp()
        self.api = APIClient()

    def _get(self, user):
        self.api.force_authenticate(user)
        return self.api.get("/api/payouts/mine/")

    def test_missing_phone_notice_and_zero_totals_before_any_payout(self):
        resp = self._get(self.manager)
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertIn("Add your M-Pesa phone number", body["account_notice"])
        self.assertEqual(body["summary"]["released_total"], "0.00")
        self.assertEqual(body["summary"]["awaiting_total"], "0.00")
        self.assertEqual(body["summary"]["payout_count"], 0)

    def test_totals_match_stored_rows_for_manager_and_printer(self):
        self.verify_phone(self.manager, "254711000001")
        self.verify_phone(self.printer, "254711000002")
        self.make_payout(recipient=self.manager, role=P.RECIPIENT_ROLE_MANAGER, amount="240.00", status=P.STATUS_RELEASED)
        other_job = self.make_job(tag="2")
        P.objects.create(
            managed_job=other_job, recipient=self.manager, recipient_role=P.RECIPIENT_ROLE_MANAGER,
            amount=Decimal("240.00"), status=P.STATUS_PENDING,
            waiting_reason=auto_payouts.WAIT_JOB_NOT_COMPLETED,
        )
        self.make_payout(recipient=self.printer, role=P.RECIPIENT_ROLE_SHOP, amount="800.00", status=P.STATUS_PROCESSING)

        manager_body = self._get(self.manager).json()
        self.assertEqual(manager_body["summary"]["released_total"], "240.00")
        self.assertEqual(manager_body["summary"]["awaiting_total"], "240.00")
        self.assertEqual(manager_body["account_notice"], "")
        queued = [r for r in manager_body["results"] if r["status"] == P.STATUS_PENDING][0]
        self.assertIn("Waiting for the job", queued["next_action"])

        printer_body = self._get(self.printer).json()
        self.assertEqual(printer_body["summary"]["awaiting_total"], "800.00")
        self.assertIn("Sending to M-Pesa now", printer_body["results"][0]["next_action"])

    def test_unverified_but_payable_number_gets_soft_confirm_notice(self):
        set_profile_phone(self.manager, "0711000001")  # stored, not verified, valid MSISDN
        body = self._get(self.manager).json()
        self.assertIn("Confirm your M-Pesa phone number", body["account_notice"])


@override_settings(MESSAGE_PROVIDER="console", PHONE_OTP_ENABLED=True, OTP_RESEND_COOLDOWN_SECONDS=0)
class ConsoleOtpLoopTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email="otp-loop@example.com", password="pass12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_code_printed_by_console_fake_verifies_the_profile_phone(self):
        with self.assertLogs("clients.services.messaging", level="INFO") as logs:
            sent = self.api.post("/api/profiles/me/phone/", {"phone": "0712345678"}, format="json")
        self.assertEqual(sent.status_code, 200, sent.content)
        joined = "\n".join(logs.output)
        match = re.search(r"verification code is (\d{6})", joined)
        self.assertIsNotNone(match, joined)
        code = match.group(1)
        # The delivered-message record never stores the plaintext code.
        self.assertNotIn(code, MessageDelivery.objects.latest("id").body)

        done = self.api.post(
            "/api/profiles/me/phone/verify/", {"phone": "0712345678", "code": code}, format="json"
        )
        self.assertEqual(done.status_code, 200, done.content)
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.phone_normalized, "254712345678")
        self.assertIsNotNone(profile.phone_verified_at)


@ON
class DisputedJobEarnerTests(EarnerVisibilityBase):
    def test_disputed_job_waits_with_hold_text_and_double_run_sends_nothing(self):
        self.verify_phone(self.manager, "254711000001")
        self.verify_phone(self.printer, "254711000002")
        ManagedJob.objects.filter(pk=self.job.pk).update(dispute_open=True)

        fake = FakeB2C()
        auto_payouts.run_auto_payouts(client=fake)
        auto_payouts.run_auto_payouts(client=fake)  # double run: still nothing sent

        self.assertEqual(fake.calls, [])
        rows = {p.recipient_role: p for p in P.objects.filter(managed_job=self.job)}
        for payout in rows.values():
            self.assertEqual(payout.waiting_reason, auto_payouts.WAIT_DISPUTE_OPEN)
            self.assertIn("dispute", auto_payouts.payout_next_action(payout).lower())
