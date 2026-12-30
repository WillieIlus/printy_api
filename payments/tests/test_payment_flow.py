from payments.testing import DARAJA_TEST_PEER_IP, daraja_callback_path
from decimal import Decimal
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import JobAssignment, ManagedJob
from jobs.serializers import ManagedJobSerializer
from jobs.services.dispatch import dispatch_job_to_shop, ensure_job_assignment_for_paid_job
from notifications.models import Notification
from payments.admin import PaymentAdmin
import payments.admin as payments_admin
from accounts.models import UserProfile
from payments.models import MpesaSTKRequest, Payment, PaymentPhoneConsent
from payments.payment_actor_serializers import PaymentClientSerializer
from payments.services import (
    DARAJA_ACCOUNT_REFERENCE_MAX,
    create_payment_for_quote,
    handle_stk_callback,
    initiate_stk_push,
    mark_payment_paid,
    normalize_mpesa_phone,
)
from pricing.models import PlatformFeePolicy
from pricing.services.platform_fee_policy import create_quote_financial_split
from quotes.choices import QuoteOfferStatus
from quotes.models import ProductionOption, Quote, QuoteRequest, QuoteRequestAttachment
from quotes.artwork_review import approve_artwork, mark_pending
from quotes.acceptance import accept_quote_for_payment
from shops.models import Shop


User = get_user_model()


class CanonicalPaymentFlowTestCase(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser(email="admin@example.com", password="pass")
        self.client_user = User.objects.create_user(email="client@example.com", password="pass", role=User.Role.CLIENT)
        self.broker = User.objects.create_user(email="broker@example.com", password="pass", role=User.Role.PARTNER)
        self.shop_owner = User.objects.create_user(email="shop@example.com", password="pass", role=User.Role.PRODUCTION)
        self.shop = Shop.objects.create(name="Payment Flow Shop", owner=self.shop_owner, is_active=True)
        self.policy = PlatformFeePolicy.objects.create(
            name="Payment flow policy",
            is_active=True,
            printer_fee_rate=Decimal("0.10"),
            broker_margin_fee_rate=Decimal("0.50"),
            add_platform_fee_on_top=False,
        )
        self.quote_request = QuoteRequest.objects.create(
            created_by=self.client_user,
            customer_name="Client",
            customer_email="client@example.com",
            customer_phone="+254700000000",
        )
        self.production_option = ProductionOption.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            production_cost=Decimal("1000.00"),
            created_by=self.broker,
            status=ProductionOption.SELECTED,
        )
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            production_option=self.production_option,
            created_by=self.broker,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1750.00"),
            sent_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.split = create_quote_financial_split(
            quote=self.quote,
            production_cost=Decimal("1000.00"),
            broker_client_price=Decimal("1750.00"),
            production_option=self.production_option,
            policy=self.policy,
        )
        artwork = QuoteRequestAttachment.objects.create(
            quote_request=self.quote_request,
            file=SimpleUploadedFile("artwork.pdf", b"pdf", content_type="application/pdf"),
            name="artwork.pdf",
        )
        mark_pending(self.quote_request, artwork)
        approve_artwork(self.quote_request, actor=self.broker)

    def _success_callback(self, stk, amount="1750.00", receipt="QGH7XXX"):
        return {
            "Body": {
                "stkCallback": {
                    "CheckoutRequestID": stk.checkout_request_id,
                    "MerchantRequestID": stk.merchant_request_id,
                    "ResultCode": 0,
                    "ResultDesc": "Success",
                    "CallbackMetadata": {
                        "Item": [
                            {"Name": "Amount", "Value": amount},
                            {"Name": "MpesaReceiptNumber", "Value": receipt},
                        ]
                    },
                }
            }
        }

    def _run_payment_admin_action(self, payment):
        self.client.force_login(self.admin_user)
        return self.client.post(
            reverse("admin:payments_payment_changelist"),
            {
                "action": "simulate_sandbox_payment_confirmation",
                "_selected_action": [payment.id],
            },
            follow=True,
        )

    def _message_texts(self, response):
        return [str(message) for message in list(response.context["messages"])]

    def _admin_action_request(self):
        request = RequestFactory().post(reverse("admin:payments_payment_changelist"))
        request.user = self.admin_user
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_accepting_quote_creates_pending_payment_for_split_client_total(self):
        quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)

        self.assertEqual(quote.status, QuoteOfferStatus.ACCEPTED)
        self.assertEqual(payment.status, Payment.STATUS_PENDING)
        self.assertEqual(payment.amount, self.split.client_total)
        self.assertEqual(payment.expected_amount, self.split.client_total)
        self.assertEqual(payment.quote, quote)
        self.assertIsNone(payment.managed_job)

    def test_cents_priced_quote_charges_and_reconciles_whole_kes_end_to_end(self):
        """Displayed price == charged price == confirmed price, for a cents quote.

        The quote is priced at 2116.66 with 75% markup, so every amount in the
        chain is computed with cents. Before the fix the STK site truncated the
        charge and the callback guard then rejected its own charge.
        """
        from common.money import is_whole_kes

        option = ProductionOption.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            production_cost=Decimal("2116.66"),
            created_by=self.broker,
            status=ProductionOption.SELECTED,
        )
        cents_quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            production_option=option,
            created_by=self.broker,
            status=QuoteOfferStatus.SENT,
            # The persisted quote total is the authoritative client price and the
            # split is reconciled to it on acceptance, so it must carry the same
            # whole-KES value the split derives from the cent-level components.
            total=Decimal("3704.00"),
            sent_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )
        cents_split = create_quote_financial_split(
            quote=cents_quote,
            production_cost=Decimal("2116.66"),
            manager_markup=Decimal("2116.66") * Decimal("0.75"),
            production_option=option,
            policy=self.policy,
        )

        # (a) client_total and every split component is a whole KES integer.
        cents_split.refresh_from_db()
        money_fields = (
            "production_cost",
            "manager_markup",
            "production_fee_component",
            "markup_fee_component",
            "printy_fee",
            "shop_payout",
            "manager_payout",
            "broker_payout",
            "broker_client_price",
            "client_total",
        )
        for field in money_fields:
            value = getattr(cents_split, field)
            # The value is a whole shilling. (Its DecimalField is decimal_places=2,
            # so a DB round-trip renders it "2117.00" — numerically whole, which is
            # what the charge and the guard compare.)
            self.assertTrue(
                is_whole_kes(value), f"{field} not whole KES: {value!r}"
            )
        self.assertEqual(cents_split.client_total, Decimal("3704"))
        # (c) the components reconcile exactly.
        self.assertEqual(
            cents_split.shop_payout + cents_split.manager_payout + cents_split.printy_fee,
            cents_split.client_total,
        )

        _quote, payment = accept_quote_for_payment(quote=cents_quote, accepted_by=self.client_user)
        payment.refresh_from_db()

        # (b) the amount handed to Daraja is the exact integer client_total.
        self.assertEqual(payment.amount, cents_split.client_total)
        self.assertTrue(is_whole_kes(payment.amount))
        with patch("payments.services.MpesaDarajaClient") as client:
            client.return_value.initiate_stk_push.return_value = {
                "CheckoutRequestID": "ws_CO_CENTS",
                "MerchantRequestID": "mr_CENTS",
                "ResponseCode": "0",
                "ResponseDescription": "Success",
            }
            stk = initiate_stk_push(payment=payment, phone_number="+254700000000")
            charged = client.return_value.initiate_stk_push.call_args[1]["amount"]
        self.assertEqual(Decimal(charged), cents_split.client_total)
        self.assertEqual(int(charged), int(cents_split.client_total))

        # (d) the callback guard accepts what Daraja confirms.
        handle_stk_callback(
            callback_payload=self._success_callback(
                stk, amount=str(cents_split.client_total), receipt="QGCENTS1"
            )
        )
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertEqual(payment.received_amount, cents_split.client_total)
        self.assertIsNotNone(payment.managed_job)

    def test_accepting_quote_creates_split_from_selected_production_option(self):
        other_quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            production_option=self.production_option,
            created_by=self.broker,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1750.00"),
            sent_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )

        _quote, payment = accept_quote_for_payment(quote=other_quote, accepted_by=self.client_user)

        other_quote.refresh_from_db()
        self.assertEqual(other_quote.financial_split.production_cost, self.production_option.production_cost)
        self.assertEqual(payment.amount, other_quote.financial_split.client_total)

    def test_pending_payment_is_reused_and_paid_payment_blocks_duplicate(self):
        _quote, first = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        second = create_payment_for_quote(quote=self.quote, payer=self.client_user)
        self.assertEqual(first.id, second.id)

        first.status = Payment.STATUS_PAID
        first.save(update_fields=["status", "updated_at"])
        with self.assertRaises(ValidationError):
            create_payment_for_quote(quote=self.quote, payer=self.client_user)

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_successful_callback_creates_managed_job_once(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")

        first = handle_stk_callback(callback_payload=self._success_callback(stk))
        second = handle_stk_callback(callback_payload=self._success_callback(stk))

        self.assertEqual(first["status"], "success")
        self.assertEqual(second["status"], "success")
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertEqual(ManagedJob.objects.filter(source_quote=self.quote).count(), 1)
        managed_job = ManagedJob.objects.get(source_quote=self.quote)
        self.assertEqual(managed_job.client_total, self.split.client_total)
        self.assertEqual(managed_job.payment_status, ManagedJobPaymentStatus.CONFIRMED)
        self.assertEqual(managed_job.status, ManagedJobStatus.PAYMENT_CONFIRMED)
        self.assertEqual(
            managed_job.managed_reference,
            f"MJ-{self.quote_request.created_at:%Y%m%d}-{self.quote_request.id:04d}",
        )
        self.assertEqual(managed_job.assigned_shop, self.shop)
        self.assertEqual(managed_job.operational_snapshot["production_option_id"], self.production_option.id)
        self.assertEqual(managed_job.workflow_metadata["payment_id"], payment.id)
        payment.refresh_from_db()
        self.assertEqual(payment.managed_job, managed_job)

    def test_old_managed_job_reference_still_serializes_safely(self):
        legacy_job = ManagedJob.objects.create(
            managed_reference="MJ-10",
            source_quote_request=self.quote_request,
            source_quote=self.quote,
            client=self.client_user,
            broker=self.broker,
            assigned_shop=self.shop,
        )

        payload = ManagedJobSerializer(legacy_job).data

        self.assertEqual(payload["managed_reference"], "MJ-10")
        self.assertEqual(payload["job_reference"], "MJ-10")
        self.assertEqual(payload["quote_request_reference"], self.quote_request.ticket_reference)
        self.assertEqual(payload["quote_reference"], f"Q-{self.quote.id}")

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_mark_payment_paid_repairs_already_paid_payment_missing_managed_job(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        payment.status = Payment.STATUS_PAID
        payment.received_amount = payment.expected_amount
        payment.confirmed_at = timezone.now()
        payment.save(update_fields=["status", "received_amount", "confirmed_at", "updated_at"])

        mark_payment_paid(payment)

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertIsNotNone(payment.managed_job_id)
        self.assertEqual(ManagedJob.objects.filter(source_quote=self.quote).count(), 1)

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_mark_payment_paid_already_paid_with_managed_job_is_idempotent(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        payment.status = Payment.STATUS_PAID
        payment.received_amount = payment.expected_amount
        payment.confirmed_at = timezone.now()
        payment.save(update_fields=["status", "received_amount", "confirmed_at", "updated_at"])
        mark_payment_paid(payment)
        payment.refresh_from_db()
        managed_job_id = payment.managed_job_id

        mark_payment_paid(payment)

        payment.refresh_from_db()
        self.assertEqual(payment.managed_job_id, managed_job_id)
        self.assertEqual(ManagedJob.objects.filter(source_quote=self.quote).count(), 1)

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_ensure_job_assignment_for_paid_job_repairs_missing_assignment_once(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        mark_payment_paid(payment)
        managed_job = ManagedJob.objects.get(source_quote=self.quote)
        self.assertEqual(JobAssignment.objects.filter(managed_job=managed_job, reassigned_from__isnull=True).count(), 0)

        first = ensure_job_assignment_for_paid_job(managed_job=managed_job, dispatched_by=self.broker)
        second = ensure_job_assignment_for_paid_job(managed_job=managed_job, dispatched_by=self.broker)

        self.assertIsNotNone(first)
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.assigned_shop_id, self.shop.id)
        self.assertEqual(JobAssignment.objects.filter(managed_job=managed_job, reassigned_from__isnull=True).count(), 1)

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_failed_callback_does_not_create_managed_job(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")
        result = handle_stk_callback(
            callback_payload={
                "Body": {
                    "stkCallback": {
                        "CheckoutRequestID": stk.checkout_request_id,
                        "MerchantRequestID": stk.merchant_request_id,
                        "ResultCode": 1032,
                        "ResultDesc": "Request cancelled by user",
                    }
                }
            }
        )

        self.assertEqual(result["status"], "failed")
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CANCELLED)
        self.assertFalse(ManagedJob.objects.filter(source_quote=self.quote).exists())

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_sandbox_mpesa_env_initiates_test_stk_request(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)

        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")

        self.assertEqual(stk.status, "sent")
        self.assertEqual(stk.response_code, "0")
        self.assertTrue(stk.checkout_request_id.startswith("TEST-CR-"))
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PROCESSING)
        self.assertEqual(payment.checkout_request_id, stk.checkout_request_id)

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_stk_push_without_phone_save_consent_does_not_update_profile_phone(self):
        api_client = APIClient()
        api_client.force_authenticate(user=self.client_user)

        response = api_client.post(
            reverse("payment-stk-push"),
            {
                "quote_id": self.quote.id,
                "phone_number": "+254711111111",
                "save_phone_to_profile": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertFalse(UserProfile.objects.filter(user=self.client_user, phone="+254711111111").exists())
        self.assertFalse(PaymentPhoneConsent.objects.filter(user=self.client_user).exists())
        self.assertTrue(MpesaSTKRequest.objects.filter(phone_number="254711111111").exists())

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_stk_push_with_phone_save_consent_updates_profile_and_audits(self):
        api_client = APIClient()
        api_client.force_authenticate(user=self.client_user)

        response = api_client.post(
            reverse("payment-stk-push"),
            {
                "quote_id": self.quote.id,
                "phone_number": "+254722222222",
                "save_phone_to_profile": True,
            },
            format="json",
            HTTP_USER_AGENT="Printy test client",
        )

        self.assertEqual(response.status_code, 201)
        profile = UserProfile.objects.get(user=self.client_user)
        self.assertEqual(profile.phone, "254722222222")
        consent = PaymentPhoneConsent.objects.get(user=self.client_user)
        self.assertEqual(consent.phone_number, "254722222222")
        self.assertEqual(consent.source, PaymentPhoneConsent.SOURCE_QUOTE_PAYMENT)
        self.assertIn("faster checkout", consent.consent_text)
        self.assertEqual(consent.user_agent, "Printy test client")

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_payment_detail_serializes_terminal_state_and_guards_ownership(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")

        api_client = APIClient()
        api_client.force_authenticate(user=self.client_user)
        response = api_client.get(reverse("payment-detail", kwargs={"pk": payment.id}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["id"], payment.id)
        self.assertEqual(payload["status"], Payment.STATUS_PROCESSING)
        self.assertFalse(payload["is_paid"])
        self.assertFalse(payload["is_terminal"])
        self.assertEqual(payload["checkout_request_id"], stk.checkout_request_id)

        handle_stk_callback(callback_payload=self._success_callback(stk))
        response = api_client.get(reverse("payment-detail", kwargs={"pk": payment.id}))
        payload = response.json()
        self.assertEqual(payload["status"], Payment.STATUS_PAID)
        self.assertTrue(payload["is_paid"])
        self.assertTrue(payload["is_terminal"])
        self.assertEqual(payload["mpesa_receipt_number"], "QGH7XXX")

        stranger = User.objects.create_user(email="stranger@example.com", password="pass", role=User.Role.CLIENT)
        api_client.force_authenticate(user=stranger)
        response = api_client.get(reverse("payment-detail", kwargs={"pk": payment.id}))
        self.assertEqual(response.status_code, 403)

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_configured_card_callback_url_confirms_canonical_payment(self):
        """Regression for the callback-collision blocker.

        Production ``MPESA_CALLBACK_URL`` is ``/api/payments/mpesa/callback/``
        (this app's route), and the canonical quote STK push publishes that
        same URL. A live Daraja callback therefore lands here with a canonical
        ``MpesaSTKRequest`` checkout id that no ``MpesaPayment`` owns. The view
        must fall through to ``handle_stk_callback`` and confirm the canonical
        ``Payment`` + create the ManagedJob — otherwise quote payments hang in
        ``processing`` forever. Stub mode hides this by fabricating ids, so
        this test drives the real shared URL.
        """
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")
        self.assertFalse(payment.status == Payment.STATUS_PAID)

        response = self.client.post(
            daraja_callback_path("/api/payments/mpesa/callback/"),
            self._success_callback(stk),
            content_type="application/json",
            REMOTE_ADDR=DARAJA_TEST_PEER_IP,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ResultCode": 0, "ResultDesc": "Accepted"})
        payment.refresh_from_db()
        stk.refresh_from_db()
        self.assertEqual(stk.status, MpesaSTKRequest.STATUS_SUCCESS)
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertTrue(payment.mpesa_receipt_number)
        self.assertEqual(payment.mpesa_receipt_number, "QGH7XXX")
        self.assertTrue(ManagedJob.objects.filter(source_quote=self.quote).exists())

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_configured_callback_card_payment_still_confirmed_by_this_app(self):
        """The shared URL must keep handling its own MpesaPayment rows."""
        from mpesa_payments.models import MpesaPayment

        card_payment = MpesaPayment.objects.create(
            user=self.client_user,
            phone_number="254700000000",
            amount=Decimal("1750.00"),
            account_reference="JOB-1",
            description="Card path",
        )
        card_payment.mark_push_sent(
            merchant_request_id="CARD-MR-1",
            checkout_request_id="CARD-CR-1",
            customer_message="Success",
        )

        response = self.client.post(
            daraja_callback_path("/api/payments/mpesa/callback/"),
            self._success_callback(card_payment),
            content_type="application/json",
            REMOTE_ADDR=DARAJA_TEST_PEER_IP,
        )

        self.assertEqual(response.status_code, 200)
        card_payment.refresh_from_db()
        self.assertTrue(card_payment.is_paid)
        self.assertEqual(card_payment.mpesa_receipt_number, "QGH7XXX")

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_existing_stk_request_repairs_processing_payment_state(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stale_stk = MpesaSTKRequest.objects.create(
            payment=payment,
            phone_number="254700000000",
            amount=payment.amount,
            account_reference=payment.account_reference,
            checkout_request_id="TEST-EXISTING-CR",
            merchant_request_id="TEST-EXISTING-MR",
            status=MpesaSTKRequest.STATUS_SENT,
        )

        returned = initiate_stk_push(payment=payment, phone_number="+254700000000")

        self.assertEqual(returned.id, stale_stk.id)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PROCESSING)
        self.assertEqual(payment.checkout_request_id, stale_stk.checkout_request_id)
        self.assertEqual(payment.merchant_request_id, stale_stk.merchant_request_id)

    @override_settings(MPESA_ENVIRONMENT="sandbox")
    def test_payment_stk_push_provider_failure_returns_502_and_keeps_backend_rows(self):
        api_client = APIClient()
        api_client.force_authenticate(user=self.client_user)

        with patch("payments.services.MpesaDarajaClient") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value = mock_instance
            mock_instance.initiate_stk_push.side_effect = ValueError("Daraja unavailable")

            response = api_client.post(
                reverse("payment-stk-push"),
                {
                    "quote_id": self.quote.id,
                    "phone_number": "+254700000000",
                },
                format="json",
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "Daraja unavailable")
        payment = Payment.objects.get(quote=self.quote)
        self.assertEqual(payment.status, Payment.STATUS_PENDING)
        stk_request = MpesaSTKRequest.objects.get(payment=payment)
        self.assertEqual(stk_request.status, MpesaSTKRequest.STATUS_FAILED)
        self.assertEqual(stk_request.response_description, "Daraja unavailable")

    @override_settings(MPESA_ENVIRONMENT="sandbox")
    def test_initiate_stk_push_calls_daraja_client_in_sandbox_mode(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)

        with patch("payments.services.MpesaDarajaClient") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value = mock_instance
            mock_instance.initiate_stk_push.return_value = {
                "CheckoutRequestID": "ws_CO_REAL_456",
                "MerchantRequestID": "REAL-MR-456",
                "ResponseCode": "0",
                "ResponseDescription": "Success. Request accepted for processing",
                "CustomerMessage": "Success. Request accepted for processing",
            }

            stk_request = initiate_stk_push(payment=payment, phone_number="+254700000000")

        MockClient.assert_called_once_with()
        mock_instance.initiate_stk_push.assert_called_once_with(
            phone_number="254700000000",
            amount=1750,
            account_reference=payment.account_reference,
            # Read from settings rather than hardcoded: the description is an
            # operator-tunable string and Daraja caps it at 13 characters.
            transaction_desc=settings.MPESA_TRANSACTION_DESC_DEFAULT,
        )
        self.assertLessEqual(len(payment.account_reference), DARAJA_ACCOUNT_REFERENCE_MAX)
        self.assertEqual(stk_request.checkout_request_id, "ws_CO_REAL_456")
        self.assertEqual(stk_request.status, MpesaSTKRequest.STATUS_SENT)

    @override_settings(MPESA_ENVIRONMENT="sandbox")
    def test_initiate_stk_push_handles_daraja_failure(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        failed_requests = []
        original_save = MpesaSTKRequest.save

        def capture_failed_save(stk_request, *args, **kwargs):
            if stk_request.status == MpesaSTKRequest.STATUS_FAILED:
                failed_requests.append(stk_request)
            return original_save(stk_request, *args, **kwargs)

        with patch("payments.services.MpesaDarajaClient") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value = mock_instance
            mock_instance.initiate_stk_push.side_effect = ValueError("Invalid phone number")

            with patch.object(MpesaSTKRequest, "save", autospec=True, side_effect=capture_failed_save):
                with self.assertRaises(ValueError):
                    initiate_stk_push(payment=payment, phone_number="+254700000000")

        MockClient.assert_called_once_with()
        self.assertEqual(len(failed_requests), 1)
        self.assertEqual(failed_requests[0].status, MpesaSTKRequest.STATUS_FAILED)
        self.assertEqual(failed_requests[0].response_description, "Invalid phone number")
        persisted = MpesaSTKRequest.objects.get(payment=payment)
        self.assertEqual(persisted.status, MpesaSTKRequest.STATUS_FAILED)
        self.assertEqual(persisted.response_description, "Invalid phone number")
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PENDING)

    @override_settings(MPESA_ENVIRONMENT="test")
    def test_manager_dispatch_creates_assignment_and_client_cannot_dispatch(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")
        handle_stk_callback(callback_payload=self._success_callback(stk))
        managed_job = ManagedJob.objects.get(source_quote=self.quote)

        assignment = dispatch_job_to_shop(managed_job=managed_job, dispatched_by=self.broker)
        self.assertEqual(assignment.assigned_shop, self.shop)
        self.assertEqual(assignment.shop_payout, self.split.shop_payout)
        self.assertTrue(
            Notification.objects.filter(
                user=self.shop_owner,
                notification_type=Notification.JOB_STATUS_UPDATED,
                object_type="managed_job",
                object_id=managed_job.id,
                read_at__isnull=True,
            ).exists()
        )

        self.client.force_login(self.client_user)
        response = self.client.post(
            reverse("dashboard-partner-job-dispatch", kwargs={"pk": managed_job.id}),
            {},
            content_type="application/json",
        )
        self.assertIn(response.status_code, {401, 403})

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_simulates_sandbox_payment_confirmation(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")

        response = self._run_payment_admin_action(payment)

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        stk.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertEqual(stk.status, "success")
        self.assertIsNotNone(payment.confirmed_at)
        self.assertTrue(ManagedJob.objects.filter(source_quote=self.quote).exists())
        self.assertEqual(stk.raw_callback["SandboxSimulation"]["admin_user_id"], self.admin_user.id)

    @override_settings(MPESA_ENV="production", MPESA_ENVIRONMENT="production")
    def test_admin_action_refuses_in_production_mode(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        payment.status = Payment.STATUS_PROCESSING
        payment.checkout_request_id = "TEST-CR-PROD-GUARD"
        payment.merchant_request_id = "TEST-MR-PROD-GUARD"
        payment.save(update_fields=["status", "checkout_request_id", "merchant_request_id", "updated_at"])
        MpesaSTKRequest.objects.create(
            payment=payment,
            phone_number="254700000000",
            amount=payment.amount,
            account_reference=payment.account_reference,
            checkout_request_id=payment.checkout_request_id,
            merchant_request_id=payment.merchant_request_id,
            status=MpesaSTKRequest.STATUS_SENT,
        )

        response = self._run_payment_admin_action(payment)

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PROCESSING)
        self.assertFalse(ManagedJob.objects.filter(source_quote=self.quote).exists())

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_refuses_already_paid_payment(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        stk = initiate_stk_push(payment=payment, phone_number="+254700000000")
        handle_stk_callback(callback_payload=self._success_callback(stk))
        self.assertTrue(ManagedJob.objects.filter(source_quote=self.quote).exists())

        response = self._run_payment_admin_action(payment)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(ManagedJob.objects.filter(source_quote=self.quote).count(), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_repairs_already_paid_payment_missing_managed_job(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        payment.status = Payment.STATUS_PAID
        payment.received_amount = payment.expected_amount
        payment.confirmed_at = timezone.now()
        payment.save(update_fields=["status", "received_amount", "confirmed_at", "updated_at"])

        response = self._run_payment_admin_action(payment)

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.assertIsNotNone(payment.managed_job_id)
        self.assertEqual(ManagedJob.objects.filter(source_quote=self.quote).count(), 1)
        self.assertTrue(
            any("Repaired 1 already-paid payment(s) by creating missing ManagedJob" in text for text in self._message_texts(response))
        )

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_empty_queryset_shows_nothing_processed_message(self):
        request = self._admin_action_request()
        payment_admin = PaymentAdmin(Payment, AdminSite())

        payment_admin.simulate_sandbox_payment_confirmation(request, Payment.objects.none())

        message_texts = [str(message) for message in get_messages(request)]
        self.assertIn(
            "No payments were processed. Selection may be empty or all payments are already complete.",
            message_texts,
        )

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_handles_unexpected_exception_per_payment(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        initiate_stk_push(payment=payment, phone_number="+254700000000")

        with patch("payments.admin.handle_stk_callback", side_effect=RuntimeError("callback exploded")):
            response = self._run_payment_admin_action(payment)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ManagedJob.objects.filter(source_quote=self.quote).exists())
        self.assertTrue(
            any(f"Error processing payment {payment.id}: callback exploded" in text for text in self._message_texts(response))
        )

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_is_not_reachable_by_non_staff_users(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        initiate_stk_push(payment=payment, phone_number="+254700000000")

        self.client.force_login(self.client_user)
        response = self.client.post(
            reverse("admin:payments_payment_changelist"),
            {
                "action": "simulate_sandbox_payment_confirmation",
                "_selected_action": [payment.id],
            },
        )

        self.assertIn(response.status_code, {302, 403})
        payment.refresh_from_db()
        self.assertNotEqual(payment.status, Payment.STATUS_PAID)
        self.assertFalse(ManagedJob.objects.filter(source_quote=self.quote).exists())

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_reuses_real_callback_service_and_test_markers(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        initiate_stk_push(payment=payment, phone_number="+254700000000")

        real_callback = payments_admin.handle_stk_callback
        calls = []

        def spy(callback_payload):
            calls.append(callback_payload)
            return real_callback(callback_payload=callback_payload)

        with patch.object(payments_admin, "handle_stk_callback", side_effect=spy):
            response = self._run_payment_admin_action(payment)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)
        stk_callback = calls[0]["Body"]["stkCallback"]
        self.assertTrue(stk_callback["CheckoutRequestID"].startswith("TEST-"))
        self.assertEqual(stk_callback["ResultCode"], 0)
        self.assertTrue(stk_callback["ResultDesc"].startswith("Sandbox simulation by admin user"))
        self.assertEqual(calls[0]["SandboxSimulation"]["admin_user_id"], self.admin_user.id)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertIsNotNone(payment.confirmed_at)
        self.assertTrue(ManagedJob.objects.filter(source_quote=self.quote).exists())

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_admin_action_is_idempotent_across_repeated_runs(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        initiate_stk_push(payment=payment, phone_number="+254700000000")

        self._run_payment_admin_action(payment)
        self._run_payment_admin_action(payment)

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertEqual(ManagedJob.objects.filter(source_quote=self.quote).count(), 1)

    def test_payment_client_serializer_hides_split_fields(self):
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        payload = PaymentClientSerializer(payment).data
        forbidden = {"shop_payout", "broker_payout", "printy_fee", "production_cost", "raw_callback"}

        self.assertTrue(forbidden.isdisjoint(payload.keys()))
        # The stored split is a whole-KES integer; the API still renders money
        # at 2dp so the field keeps its currency shape.
        self.assertEqual(payload["amount"], f"{self.split.client_total:.2f}")

    def _paid_dispatched_managed_job(self):
        self.quote_request.assigned_manager = self.broker
        self.quote_request.save(update_fields=["assigned_manager", "updated_at"])
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        mark_payment_paid(payment)
        payment.refresh_from_db()
        managed_job = payment.managed_job
        assignment = ensure_job_assignment_for_paid_job(managed_job=managed_job, dispatched_by=self.broker)
        managed_job.refresh_from_db()
        return managed_job, assignment

    def test_manager_settlement_shows_expected_manager_payout_only(self):
        managed_job, _assignment = self._paid_dispatched_managed_job()
        api_client = APIClient()
        api_client.force_authenticate(self.broker)

        response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["expected_manager_payout"], f"{self.split.broker_payout:.2f}")
        self.assertEqual(payload["payout_status"], "pending_completion")
        self.assertFalse(payload["disbursed"])
        self.assertFalse(payload["payout_disbursed"])
        self.assertIn("not yet disbursed", payload["message"].lower())
        self.assertNotIn("released", payload["message"].lower())
        self.assertNotIn("shop_payout", payload)
        self.assertNotIn("expected_production_payout", payload)
        self.assertEqual(payload["printy_fee"], f"{self.split.printy_fee:.2f}")
        self.assertNotIn("production_cost", payload)

    def test_shop_settlement_shows_expected_production_payout_only(self):
        managed_job, assignment = self._paid_dispatched_managed_job()
        api_client = APIClient()
        api_client.force_authenticate(self.shop_owner)

        response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["expected_production_payout"], str(assignment.shop_payout))
        self.assertEqual(payload["payout_status"], "pending_completion")
        self.assertFalse(payload["disbursed"])
        self.assertFalse(payload["payout_disbursed"])
        self.assertIn("not yet disbursed", payload["message"].lower())
        self.assertNotIn("released", payload["message"].lower())
        self.assertNotIn("broker_payout", payload)
        self.assertNotIn("expected_manager_payout", payload)
        self.assertNotIn("client_total", payload)
        self.assertNotIn("printy_fee", payload)

    def test_client_settlement_hides_internal_payout_economics(self):
        managed_job, _assignment = self._paid_dispatched_managed_job()
        api_client = APIClient()
        api_client.force_authenticate(self.client_user)

        response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "not_available")
        forbidden = {
            "broker_payout",
            "shop_payout",
            "expected_manager_payout",
            "expected_production_payout",
            "production_cost",
            "printy_fee",
            "client_total",
        }
        self.assertTrue(forbidden.isdisjoint(payload.keys()))

    def test_wrong_roles_cannot_access_settlement(self):
        managed_job, _assignment = self._paid_dispatched_managed_job()
        other_manager = User.objects.create_user(email="other-manager@example.com", password="pass", role=User.Role.PARTNER)
        other_shop_owner = User.objects.create_user(email="other-shop@example.com", password="pass", role=User.Role.PRODUCTION)
        Shop.objects.create(name="Other Shop", owner=other_shop_owner, is_active=True)
        api_client = APIClient()

        api_client.force_authenticate(other_manager)
        manager_response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))
        self.assertEqual(manager_response.status_code, 403)

        api_client.force_authenticate(other_shop_owner)
        shop_response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))
        self.assertEqual(shop_response.status_code, 403)

    def test_unpaid_settlement_is_not_payable_or_paid(self):
        self.quote_request.assigned_manager = self.broker
        self.quote_request.save(update_fields=["assigned_manager", "updated_at"])
        _quote, payment = accept_quote_for_payment(quote=self.quote, accepted_by=self.client_user)
        managed_job = ManagedJob.objects.create(
            title="Accepted unpaid managed job",
            source_quote_request=self.quote_request,
            source_quote=self.quote,
            client=self.client_user,
            broker=self.broker,
            assigned_shop=self.shop,
            created_by=self.client_user,
            status=ManagedJobStatus.AWAITING_PAYMENT,
            payment_status=ManagedJobPaymentStatus.PENDING,
            client_total=self.split.client_total,
        )
        payment.managed_job = managed_job
        payment.save(update_fields=["managed_job", "updated_at"])
        api_client = APIClient()
        api_client.force_authenticate(self.broker)

        response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["payout_status"], "pending_payment")
        self.assertFalse(payload["disbursed"])
        self.assertNotEqual(payload["payout_status"], "paid")

    def test_released_payment_status_does_not_claim_disbursement_without_payout_record(self):
        managed_job, _assignment = self._paid_dispatched_managed_job()
        managed_job.payment_status = ManagedJobPaymentStatus.RELEASED
        managed_job.save(update_fields=["payment_status", "updated_at"])
        api_client = APIClient()
        api_client.force_authenticate(self.broker)

        response = api_client.get(reverse("managed-job-settlement", kwargs={"pk": managed_job.id}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["payout_status"], "manual_payout_pending")
        self.assertEqual(payload["payout_status_label"], "Manual payout pending")
        self.assertFalse(payload["disbursed"])
        self.assertFalse(payload["payout_disbursed"])
        self.assertNotEqual(payload["payout_status"], "paid")

    def test_payment_routes_do_not_import_deleted_payment_apps(self):
        import api.payment_views as payment_views

        self.assertFalse(hasattr(payment_views, "BillingPaymentTransaction"))


    def test_normalize_mpesa_phone_accepts_common_kenyan_formats(self):
        self.assertEqual(normalize_mpesa_phone("+254 700 000 000"), "254700000000")
        self.assertEqual(normalize_mpesa_phone("0700 000 000"), "254700000000")
        self.assertEqual(normalize_mpesa_phone("700000000"), "254700000000")
        self.assertEqual(normalize_mpesa_phone("0111-222-333"), "254111222333")

    def test_normalize_mpesa_phone_rejects_invalid_numbers(self):
        with self.assertRaises(ValidationError):
            normalize_mpesa_phone("12345")
        with self.assertRaises(ValidationError):
            normalize_mpesa_phone("+255700000000")

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_stk_push_rejects_invalid_phone_without_creating_payment(self):
        api_client = APIClient()
        api_client.force_authenticate(user=self.client_user)

        response = api_client.post(
            reverse("payment-stk-push"),
            {
                "quote_id": self.quote.id,
                "phone_number": "12345",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("valid Kenyan M-Pesa phone number", response.json()["detail"])
        self.assertFalse(Payment.objects.filter(quote=self.quote).exists())

    @override_settings(MPESA_ENV="sandbox", MPESA_ENVIRONMENT="test")
    def test_stk_push_normalizes_local_phone_before_persisting(self):
        api_client = APIClient()
        api_client.force_authenticate(user=self.client_user)

        response = api_client.post(
            reverse("payment-stk-push"),
            {
                "quote_id": self.quote.id,
                "phone_number": "0700 000 000",
                "save_phone_to_profile": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        payment = Payment.objects.get(quote=self.quote)
        stk_request = MpesaSTKRequest.objects.get(payment=payment)
        self.assertEqual(payment.payer_phone, "254700000000")
        self.assertEqual(stk_request.phone_number, "254700000000")
        self.assertEqual(PaymentPhoneConsent.objects.get(user=self.client_user).phone_number, "254700000000")

