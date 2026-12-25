"""Buyer-visible payment outcomes (payments.outcomes).

Every payment attempt must end in ONE explicit outcome a buyer screen can
render: what happened, whether money moved as far as the server knows, and
the next step. Invariants pinned here:

* ``money_moved`` is True only for a provider-confirmed ``paid``.
* ``money_moved`` is False only when a Daraja failure/cancel proves no debit,
  or no prompt was ever sent.
* ``can_retry`` is False while paid, awaiting confirmation, or under review
  (the same states the server-side STK initiate guard blocks).
* needs_review never reports "awaiting" — money may have moved, so the
  server says it does not know.
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from payments.models import MpesaSTKRequest, Payment
from payments.outcomes import payment_outcome
from payments.serializers import PaymentSerializer
from quotes.choices import QuoteOfferStatus
from quotes.models import Quote, QuoteRequest, QuoteShareLink

User = get_user_model()


def _payment(status, **kwargs):
    defaults = {
        "amount": Decimal("1330.00"),
        "expected_amount": Decimal("1330.00"),
        "status": status,
    }
    defaults.update(kwargs)
    return Payment.objects.create(**defaults)


def _stk(payment, status, response_code="", response_description=""):
    return MpesaSTKRequest.objects.create(
        payment=payment,
        phone_number="254722000111",
        amount=Decimal("1330.00"),
        status=status,
        response_code=response_code,
        response_description=response_description,
        checkout_request_id=f"CR-{payment.id}-{status}",
        merchant_request_id=f"MR-{payment.id}-{status}",
    )


class PaymentOutcomeDerivationTests(TestCase):
    def test_paid_is_the_only_state_that_reports_money_moved(self):
        outcome = payment_outcome(_payment(Payment.STATUS_PAID))
        self.assertEqual(outcome["outcome"], "paid")
        self.assertIs(outcome["money_moved"], True)
        self.assertFalse(outcome["can_retry"])

    def test_processing_awaits_and_blocks_retry(self):
        payment = _payment(Payment.STATUS_PROCESSING)
        _stk(payment, MpesaSTKRequest.STATUS_SENT)
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "awaiting_confirmation")
        self.assertIsNone(outcome["money_moved"])
        self.assertFalse(outcome["can_retry"])

    def test_pending_without_prompt_has_not_started(self):
        outcome = payment_outcome(_payment(Payment.STATUS_PENDING))
        self.assertEqual(outcome["outcome"], "not_started")
        self.assertIs(outcome["money_moved"], False)
        self.assertTrue(outcome["can_retry"])

    def test_cancelled_prompts_reports_no_money_moved_and_retry(self):
        payment = _payment(Payment.STATUS_CANCELLED)
        _stk(payment, MpesaSTKRequest.STATUS_CANCELLED, response_code="1032")
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "cancelled")
        self.assertIs(outcome["money_moved"], False)
        self.assertTrue(outcome["can_retry"])
        self.assertIn("no money moved", outcome["message"])

    def test_failed_2001_is_insufficient_funds(self):
        payment = _payment(Payment.STATUS_FAILED)
        _stk(payment, MpesaSTKRequest.STATUS_FAILED, response_code="2001", response_description="Insufficient funds")
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "insufficient_funds")
        self.assertIs(outcome["money_moved"], False)
        self.assertTrue(outcome["can_retry"])
        self.assertIn("insufficient funds", outcome["title"].lower())

    def test_failed_other_code_is_generic_failure(self):
        payment = _payment(Payment.STATUS_FAILED)
        _stk(payment, MpesaSTKRequest.STATUS_FAILED, response_code="1037", response_description="DS timeout")
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "failed")
        self.assertIs(outcome["money_moved"], False)
        self.assertTrue(outcome["can_retry"])

    def test_expired_is_timed_out_money_unknown_retry_allowed(self):
        payment = _payment(Payment.STATUS_EXPIRED)
        _stk(payment, MpesaSTKRequest.STATUS_EXPIRED)
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "timed_out")
        self.assertIsNone(outcome["money_moved"])
        self.assertTrue(outcome["can_retry"])

    def test_needs_review_blocks_retry_and_never_claims_money_state(self):
        payment = _payment(
            Payment.STATUS_NEEDS_REVIEW,
            received_amount=Decimal("700.00"),
            mpesa_receipt_number="QKTEST99999",
        )
        _stk(payment, MpesaSTKRequest.STATUS_NEEDS_REVIEW, response_code="0")
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "needs_review")
        self.assertIsNone(outcome["money_moved"])
        self.assertFalse(outcome["can_retry"])
        self.assertEqual(outcome["money_detail"], "KES 700")
        self.assertIn("don't pay again", outcome["next_step"])

    def test_needs_review_without_received_amount_still_blocks(self):
        payment = _payment(Payment.STATUS_NEEDS_REVIEW)
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "needs_review")
        self.assertEqual(outcome["money_detail"], "")
        self.assertFalse(outcome["can_retry"])

    def test_latest_stk_request_wins_for_failure_reason(self):
        payment = _payment(Payment.STATUS_FAILED)
        _stk(payment, MpesaSTKRequest.STATUS_CANCELLED, response_code="1032")
        fresh = _stk(
            payment, MpesaSTKRequest.STATUS_FAILED, response_code="2001", response_description="Insufficient funds"
        )
        MpesaSTKRequest.objects.filter(pk=fresh.pk).update(
            requested_at=timezone.now() + timedelta(minutes=1)
        )
        outcome = payment_outcome(payment)
        self.assertEqual(outcome["outcome"], "insufficient_funds")

    def test_every_outcome_has_title_message_and_next_step(self):
        payments = [
            _payment(Payment.STATUS_PAID),
            _payment(Payment.STATUS_PROCESSING),
            _payment(Payment.STATUS_PENDING),
            _payment(Payment.STATUS_CANCELLED),
            _payment(Payment.STATUS_FAILED),
            _payment(Payment.STATUS_EXPIRED),
            _payment(Payment.STATUS_NEEDS_REVIEW),
        ]
        for payment in payments:
            outcome = payment_outcome(payment)
            self.assertTrue(outcome["title"], payment.status)
            self.assertTrue(outcome["message"], payment.status)
            self.assertTrue(outcome["next_step"], payment.status)


class PaymentOutcomeApiTests(TestCase):
    def setUp(self):
        self.payer = User.objects.create_user(
            email="outcome-payer@example.test", password="pass", role=User.Role.CLIENT
        )
        self.api = APIClient()
        self.api.force_authenticate(self.payer)

    def test_payment_detail_poll_carries_outcome(self):
        payment = _payment(Payment.STATUS_NEEDS_REVIEW, payer=self.payer, received_amount=Decimal("700.00"))
        response = self.api.get(f"/api/payments/{payment.id}/")
        self.assertEqual(response.status_code, 200)
        outcome = response.data["outcome"]
        self.assertEqual(outcome["outcome"], "needs_review")
        self.assertIsNone(outcome["money_moved"])
        self.assertFalse(outcome["can_retry"])

    def test_client_serializer_carries_outcome(self):
        payment = _payment(Payment.STATUS_CANCELLED, payer=self.payer)
        data = PaymentSerializer(payment, context={"request": None}).data
        self.assertEqual(data["outcome"]["outcome"], "cancelled")
        self.assertTrue(data["outcome"]["can_retry"])


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PublicQuoteTokenOutcomeTests(TestCase):
    """The /q/<token>/ page carries the same outcome, owner-gated like payment_id."""

    TOKEN = "q-outcome-token-1234567890"

    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="q-outcome-buyer@example.test", password="pass", role=User.Role.CLIENT
        )
        self.quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            customer_name="Buyer",
            customer_email="q-outcome-buyer@example.test",
            customer_phone="+254722999888",
            status="submitted",
        )
        shop_owner = User.objects.create_user(
            email="q-outcome-shop@example.test", password="pass", role=User.Role.PRODUCTION
        )
        from shops.models import Shop

        shop = Shop.objects.create(owner=shop_owner, name="Outcome Press", slug="outcome-press", is_active=True)
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=shop,
            created_by=self.buyer,
            status=QuoteOfferStatus.ACCEPTED,
            total=Decimal("798.00"),
            expires_at=timezone.now() + timedelta(days=3),
        )
        self.payment = _payment(
            Payment.STATUS_NEEDS_REVIEW,
            quote=self.quote,
            payer=self.buyer,
            amount=Decimal("798.00"),
            expected_amount=Decimal("798.00"),
            received_amount=Decimal("700.00"),
        )
        self.link = QuoteShareLink.objects.create(quote=self.quote, token=self.TOKEN)

    def test_owner_sees_needs_review_outcome_and_blocked_retry(self):
        self.api.force_authenticate(self.buyer)
        response = self.api.get(f"/api/q/{self.TOKEN}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["payment_status"], "needs_review")
        outcome = response.data["payment_outcome"]
        self.assertEqual(outcome["outcome"], "needs_review")
        self.assertFalse(outcome["can_retry"])
        self.assertEqual(outcome["money_detail"], "KES 700")

    def test_anonymous_viewer_gets_no_payment_outcome(self):
        response = self.api.get(f"/api/q/{self.TOKEN}/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["payment_id"])
        self.assertIsNone(response.data["payment_outcome"])
