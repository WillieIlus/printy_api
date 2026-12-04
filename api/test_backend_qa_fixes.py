from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from accounts.services.client_invites import claim_client_invite, create_client_invite
from jobs.models import ManagedJob
from payments.models import Payment
from pricing.models import PlatformFeePolicy
from pricing.services.platform_fee_policy import create_quote_financial_split
from quotes.artwork_review import mark_pending
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import ProductionOption, Quote, QuoteRequest, QuoteRequestAttachment
from shops.models import Shop


class PartnerClientPrivacyTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="privacy-manager@test.com", password="pass", role=User.Role.PARTNER
        )
        self.client_user = User.objects.create_user(
            email="private-client@test.com",
            password="pass",
            role=User.Role.CLIENT,
            phone="+254 722 000 111",
            phone_verified=True,
        )
        self.api.force_authenticate(self.manager)

    def test_lookup_is_identical_for_existing_and_unknown_phones(self):
        existing = self.api.get(
            "/api/dashboard/partner/clients/lookup/",
            {"phone": "+254 722 000 111"},
        )
        unknown = self.api.get(
            "/api/dashboard/partner/clients/lookup/",
            {"phone": "+254 733 999 888"},
        )
        self.assertEqual(existing.status_code, 200, existing.content)
        self.assertEqual(unknown.status_code, 200, unknown.content)
        self.assertEqual(existing.json()["status"], "new_client")
        self.assertEqual(unknown.json()["status"], "new_client")
        self.assertEqual(existing.json()["phone"], "254722000111")
        self.assertEqual(unknown.json()["phone"], "254733999888")
        self.assertFalse(existing.json()["is_client"])
        self.assertFalse(unknown.json()["is_client"])
        self.assertNotIn("email", existing.json())
        self.assertNotIn("name", existing.json())
        self.assertNotIn("client_id", existing.json())
        # The unknown number must not disclose that the existing one exists.
        self.assertEqual(
            {k: v for k, v in existing.json().items() if k != "phone"},
            {k: v for k, v in unknown.json().items() if k != "phone"},
        )


class PartnerQuoteResponseFlagTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="response-flag-manager@test.com", password="pass", role=User.Role.PARTNER
        )
        self.buyer = User.objects.create_user(
            email="response-flag-buyer@test.com", password="pass", role=User.Role.CLIENT
        )
        self.request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Response Flag Buyer",
            status=QuoteStatus.SUBMITTED,
        )
        self.api.force_authenticate(self.manager)

    def test_submitted_request_has_no_response_and_is_not_labelled_sent(self):
        response = self.api.get(f"/api/dashboard/partner/quotes/{self.request.id}/")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["quote"]
        self.assertFalse(payload["has_response"])
        self.assertIsNone(payload["quote_sent_at"])
        self.assertNotEqual(payload["status"], "sent")
        self.assertEqual(payload["status"], "pending")


class LargeFormatNoPriceTests(TestCase):
    def test_missing_large_format_material_never_renders_zero_price(self):
        response = APIClient().post(
            "/api/calculator/public-preview/",
            {
                "product_type": "large_format",
                "quantity": 1,
                "finished_size": "banner_850x2000",
                "product_subtype": "banner",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertIsNone(payload["total"])
        self.assertEqual(payload["display_price_text"], "No price available")
        self.assertEqual(payload["market_range"]["label"], "No price available")
        self.assertNotIn("0.00", payload["market_range"]["label"])


class DeliveryAddressTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(
            email="delivery-manager@test.com",
            password="pass",
            role=User.Role.PARTNER,
            capability_overrides={"can_source_jobs": True},
        )
        self.buyer = User.objects.create_user(
            email="delivery-buyer@test.com", password="pass", role=User.Role.CLIENT
        )
        self.printer = User.objects.create_user(
            email="delivery-printer@test.com", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.printer, name="Delivery Press", slug="delivery-press", is_active=True
        )
        self.request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Delivery Buyer",
            customer_email=self.buyer.email,
            status=QuoteStatus.QUOTED,
            delivery_address="12 QA Street, Westlands, Nairobi",
            delivery_preference="delivery",
        )
        self.option = ProductionOption.objects.create(
            quote_request=self.request,
            shop=self.shop,
            production_cost=Decimal("1000.00"),
            created_by=self.manager,
            status=ProductionOption.SELECTED,
        )
        self.quote = Quote.objects.create(
            quote_request=self.request,
            shop=self.shop,
            production_option=self.option,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1750.00"),
            sent_at=timezone.now(),
        )
        create_quote_financial_split(
            quote=self.quote,
            production_cost=Decimal("1000.00"),
            broker_client_price=Decimal("1750.00"),
            production_option=self.option,
        )

    def test_delivery_address_is_copied_to_the_paid_job(self):
        from jobs.services.managed_job_creation import create_managed_job_from_payment

        payment = Payment.objects.create(
            quote=self.quote,
            payer=self.buyer,
            amount=Decimal("1750.00"),
            expected_amount=Decimal("1750.00"),
            currency="KES",
            status=Payment.STATUS_PAID,
            confirmed_at=timezone.now(),
        )
        job = create_managed_job_from_payment(payment=payment)
        self.assertEqual(job.delivery_address, "12 QA Street, Westlands, Nairobi")


class DuplicateEmailInviteTests(TestCase):
    def test_claiming_an_invite_never_duplicates_an_existing_email(self):
        manager = User.objects.create_user(
            email="invite-manager@test.com", password="pass", role=User.Role.PARTNER
        )
        User.objects.create_user(
            email="already-used@test.com", password="pass", role=User.Role.CLIENT
        )
        invite, linked = create_client_invite(
            created_by=manager,
            name="Phone First Client",
            phone="+254 733 444 555",
            email="already-used@test.com",
        )
        self.assertIsNone(linked)
        self.assertIsNotNone(invite)
        _invite, user = claim_client_invite(
            token=invite.token,
            password="Pass12345",
            name="Phone First Client",
        )
        self.assertIsNone(user.email)
        self.assertEqual(User.objects.filter(email__iexact="already-used@test.com").count(), 1)
