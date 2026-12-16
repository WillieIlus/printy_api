from decimal import Decimal
from types import SimpleNamespace

from unittest import skipUnless
from unittest.mock import patch
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from pricing.models import QuantityPricingTier, ShopSpeedTierOptIn, SpeedTier
from quotes.choices import QuoteOfferStatus, QuoteStatus
from payments.models import Payment
from quotes.artwork_review import mark_manager_holds
from quotes.models import EmailOutbox, Quote, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PartnerQuoteSendToClientTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.partner = User.objects.create_user(
            email="send-quote-partner@test.com",
            password="pass12345",
            role="broker",
            partner_profile_enabled=True,
            name="Send Quote Partner",
        )
        UserProfile.objects.update_or_create(
            user=self.partner,
            defaults={"manager_verified": True, "broker_profile_active": True},
        )
        self.end_client = User.objects.create_user(
            email="send-quote-client@test.com",
            password="pass12345",
            role="client",
            name="Send Quote Client",
        )
        self.shop_owner = User.objects.create_user(
            email="send-quote-shop@test.com",
            password="pass12345",
            role="shop_owner",
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Send Quote Shop",
            slug="send-quote-shop",
            is_active=True,
        )
        QuantityPricingTier.objects.create(
            name="Default test tier",
            min_sheets=1,
            max_sheets=None,
            multiplier=Decimal("1.50"),
            minimum_order_floor=Decimal("700.00"),
        )

    def _production_cost_inputs(self):
        return {
            "quantity": 100,
            "yield_per_sheet": 10,
            "paper_cost_per_sheet": "10.00",
            "click_charge_per_sheet": "5.00",
            "finishing_cost": "0.00",
        }

    def test_send_to_client_supports_canonical_quantity_pricing(self):
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.partner,
            on_behalf_of=self.end_client,
            customer_name="Send Quote Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.DRAFT,
            request_snapshot={"source": "partner_quote_builder"},
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        self.client.force_authenticate(user=self.partner)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        quote.refresh_from_db()
        self.assertEqual(quote.status, QuoteOfferStatus.SENT)
        self.assertEqual(quote.client_quote_status, "sent")
        self.assertEqual(quote.response_snapshot["customer_pricing"]["gross_margin_type"], "quantity_tier")
        self.assertEqual(quote.response_snapshot["quantity_pricing_snapshot"]["final_client_price"], "700.00")
        self.assertEqual(str(quote.total), "700.00")
        self.assertEqual(str(quote.financial_split.client_total), "700.00")
        outbox = EmailOutbox.objects.get(message__quote=quote)
        self.assertEqual(outbox.status, EmailOutbox.Status.SENT)
        self.assertEqual(outbox.attempts_count, 1)
        self.assertIsNotNone(outbox.sent_at)
        self.assertEqual(outbox.recipient_email, self.end_client.email)
        self.assertEqual(outbox.quote, quote)
        self.assertIn("quote", outbox.subject.lower())


    def test_send_with_speed_works_before_the_request_has_a_shop(self):
        # A brokered request is assigned to a manager before production is
        # picked. The shop lives on the prepared Quote, not on QuoteRequest.shop.
        quote_request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.partner,
            assigned_manager=self.partner,
            on_behalf_of=self.end_client,
            customer_name="No Shop Yet",
            customer_email=self.end_client.email,
            status=QuoteStatus.DRAFT,
            request_snapshot={"source": "partner_quote_builder"},
        )
        Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        self.client.force_authenticate(user=self.partner)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {"broker_margin_value": "75", "speed_tier": "standard"},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("no production shop", str(response.data).lower())

    @skipUnless(connection.vendor == "postgresql", "FOR UPDATE on outer joins is PostgreSQL-specific")
    def test_send_locks_only_the_request_row_not_the_nullable_relations(self):
        quote_request = QuoteRequest.objects.create(
            shop=None,
            created_by=self.partner,
            assigned_manager=self.partner,
            on_behalf_of=None,
            customer_name="Nullable Join Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={"source": "manager_led_intake"},
        )
        Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={},
        )
        self.client.force_authenticate(user=self.partner)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {},
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.data)

    def test_send_before_preparing_returns_a_clear_error(self):
        quote_request = QuoteRequest.objects.create(
            created_by=self.partner,
            assigned_manager=self.partner,
            on_behalf_of=self.end_client,
            customer_name="Unprepared Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={"source": "manager_led_intake"},
        )
        self.client.force_authenticate(user=self.partner)

        response = self.client.post(
            f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["code"], "QUOTE_NOT_PREPARED")
        self.assertIn("Prepare and price the quote", response.data["detail"])

    def test_buyer_can_choose_any_speed_offered_on_the_sent_quote(self):
        for key in ("faster", "fastest"):
            ShopSpeedTierOptIn.objects.create(
                shop=self.shop,
                tier=SpeedTier.objects.get(key=key),
                is_active=True,
            )
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.partner,
            on_behalf_of=self.end_client,
            customer_name="Send Quote Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.DRAFT,
            request_snapshot={"source": "partner_quote_builder"},
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={},
        )
        self.client.force_authenticate(user=self.partner)
        with self.captureOnCommitCallbacks(execute=True):
            sent = self.client.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {"broker_margin_value": "75", "speed_tier": "standard"},
                format="json",
            )
        self.assertEqual(sent.status_code, 200, sent.data)
        quote.refresh_from_db()
        options = {
            row["key"]: row
            for row in quote.response_snapshot["customer_pricing"]["speed_options"]
        }
        self.assertEqual(list(options), ["standard", "faster", "fastest"])
        self.assertEqual(options["standard"]["price"], "1750")
        self.assertEqual(options["faster"]["price"], "3063")
        self.assertEqual(options["fastest"]["price"], "4594")

        self.client.force_authenticate(user=self.end_client)
        detail = self.client.get(f"/api/client/requests/{quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(
            [row["key"] for row in detail.data["latest_response"]["speed_options"]],
            ["standard", "faster", "fastest"],
        )
        self.assertEqual(detail.data["latest_response"]["speed"]["key"], "standard")

        selected = self.client.post(
            f"/api/client/responses/{quote.id}/speed/",
            {"speed_tier": "fastest"},
            format="json",
        )
        self.assertEqual(selected.status_code, 200, selected.data)
        quote.refresh_from_db()
        quote_request.refresh_from_db()
        self.assertEqual(str(quote.total), "4594.00")
        self.assertEqual(str(quote.financial_split.production_cost), "2625.00")
        self.assertEqual(str(quote.financial_split.client_total), "4594.00")
        self.assertEqual(quote.response_snapshot["speed"]["tier"]["key"], "fastest")
        self.assertEqual(quote_request.speed_tier, "fastest")
        self.assertEqual(quote_request.speed_multiplier, Decimal("2.625"))
        self.assertEqual(selected.data["speed"]["key"], "fastest")
        self.assertEqual(selected.data["price"], "4594")

    @patch("api.dashboard_views.initiate_stk_push")
    def test_offline_send_to_client_normalizes_mpesa_phone_before_payment_and_stk(self, mock_initiate_stk_push):
        mock_initiate_stk_push.return_value = SimpleNamespace(id=321, status="pending")
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.partner,
            on_behalf_of=None,
            customer_name="Offline Client",
            customer_phone="0700 000 000",
            status=QuoteStatus.DRAFT,
            request_snapshot={
                "source": "partner_quote_builder",
                "pending_client": {"name": "Offline Client", "phone": "0700 000 000"},
            },
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        mark_manager_holds(quote_request, actor=self.partner, note="Walk-in artwork held by the shop.")
        self.client.force_authenticate(user=self.partner)

        response = self.client.post(
            f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
            {"phone_number": "0700 000 000"},
format="json",
        )

        self.assertEqual(response.status_code, 200)
        payment = Payment.objects.get(quote=quote)
        self.assertEqual(payment.payer_phone, "254700000000")
        mock_initiate_stk_push.assert_called_once_with(payment=payment, phone_number="254700000000")
        self.assertEqual(response.data["payment"]["payer_phone"], "254700000000")

    def test_resend_of_non_pending_quote_keeps_total_and_split_in_lockstep(self):
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.partner,
            on_behalf_of=self.end_client,
            customer_name="Send Quote Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.QUOTED,
            request_snapshot={"source": "partner_quote_builder"},
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1000.00"),
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        from pricing.services.platform_fee_policy import (
            create_quote_financial_split,
            get_active_platform_fee_policy,
        )

        create_quote_financial_split(
            quote=quote,
            production_cost=Decimal("500.00"),
            broker_client_price=Decimal("1000.00"),
            policy=get_active_platform_fee_policy(),
        )
        self.client.force_authenticate(user=self.partner)

        response = self.client.post(
            f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        quote.refresh_from_db()
        self.assertEqual(quote.status, QuoteOfferStatus.SENT)
        # Regression: the resend path used to refresh only the split, leaving
        # quote.total at the base estimate, so the two disagreed and a later
        # acceptance charge could pick either value.
        self.assertEqual(quote.total, quote.financial_split.client_total)
        self.assertEqual(str(quote.total), "700.00")

    def test_new_revision_supersedes_previous_offer_and_stale_offer_cannot_be_accepted(self):
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.partner,
            on_behalf_of=self.end_client,
            customer_name="Send Quote Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.QUOTED,
            request_snapshot={"source": "partner_quote_builder"},
        )
        old = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.SENT,
            client_quote_status="sent",
            total=Decimal("1000.00"),
            sent_at=timezone.now(),
            sent_to_client_at=timezone.now(),
            revision_number=1,
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        revision = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1200.00"),
            revision_number=2,
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        self.client.force_authenticate(user=self.partner)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/",
                {},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        old.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(old.status, QuoteOfferStatus.REVISED)
        self.assertEqual(old.client_quote_status, "superseded")
        self.assertEqual(revision.status, QuoteOfferStatus.SENT)
        self.assertEqual(revision.client_quote_status, "sent")

        # The buyer only sees the current revision, and the stale price cannot be
        # accepted even by a direct call.
        self.client.force_authenticate(user=self.end_client)
        listed = self.client.get("/api/client/responses/")
        self.assertEqual(listed.status_code, 200)
        ids = [row["id"] for row in listed.data]
        self.assertIn(revision.id, ids)
        self.assertNotIn(old.id, ids)
        stale_accept = self.client.post(f"/api/client/responses/{old.id}/accept/", {}, format="json")
        self.assertEqual(stale_accept.status_code, 400)

    def test_duplicate_send_to_client_is_idempotent_and_sends_exactly_once(self):
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.partner,
            on_behalf_of=self.end_client,
            customer_name="Send Quote Client",
            customer_email=self.end_client.email,
            status=QuoteStatus.DRAFT,
            request_snapshot={"source": "partner_quote_builder"},
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.partner,
            status=QuoteOfferStatus.PENDING,
            total=Decimal("1000.00"),
            response_snapshot={"production_cost_inputs": self._production_cost_inputs()},
        )
        self.client.force_authenticate(user=self.partner)
        url = f"/api/dashboard/partner/quotes/{quote_request.id}/send-to-client/"

        with self.captureOnCommitCallbacks(execute=True):
            first = self.client.post(url, {}, format="json")
        self.assertEqual(first.status_code, 200)
        self.assertIsNone(first.data.get("already_sent"))
        quote.refresh_from_db()
        self.assertEqual(quote.status, QuoteOfferStatus.SENT)
        self.assertEqual(quote.client_quote_status, "sent")
        self.assertIsNotNone(quote.sent_to_client_at)
        self.assertEqual(EmailOutbox.objects.filter(message__quote=quote).count(), 1)
        sent_to_client_at_after_first = quote.sent_to_client_at
        outbox_id_after_first = EmailOutbox.objects.get(message__quote=quote).id

        with self.captureOnCommitCallbacks(execute=True):
            duplicate = self.client.post(url, {}, format="json")
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.data["already_sent"])

        quote.refresh_from_db()
        self.assertEqual(quote.sent_to_client_at, sent_to_client_at_after_first)
        self.assertEqual(EmailOutbox.objects.filter(message__quote=quote).count(), 1)
        outbox = EmailOutbox.objects.get(message__quote=quote)
        self.assertEqual(outbox.id, outbox_id_after_first)
        self.assertEqual(outbox.attempts_count, 1)
        self.assertEqual(outbox.status, EmailOutbox.Status.SENT)
        self.assertEqual(outbox.last_error, "")
