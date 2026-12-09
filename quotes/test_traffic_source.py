"""Traffic source on QuoteRequest: utm trio + first-visit referrer.

Captured at creation (payload fields > query params > Referer header for the
referrer), fill-blank only afterwards, shown in Django admin with filters,
and counted per source (quote requests + paid jobs) on the admin stats page.
No other model carries these fields.
"""
from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import User
from clients.services.managed_clients import create_request_for_client
from inventory.models import Machine, Paper
from jobs.choices import ManagedJobPaymentStatus
from jobs.models import ManagedJob
from pricing.choices import ChargeUnit, FinishingBillingBasis, FinishingSideMode
from pricing.models import FinishingRate, PlatformFeePolicy, PrintingRate
from quotes.builder_service import send_quote_request_item_to_shop
from quotes.choices import CalculatorDraftContext, CalculatorDraftIntent, CalculatorDraftStatus, QuoteStatus
from quotes.direct_shop_submission import submit_direct_shop_draft
from quotes.models import CalculatorDraft, QuoteItem, QuoteRequest
from quotes.services_workflow import send_calculator_draft_to_shops
from quotes.traffic_source import (
    apply_traffic_source,
    normalize_traffic_source,
    traffic_source_from_payload,
    traffic_source_from_request,
    traffic_source_stats,
)
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TrafficSourceHelperTests(TestCase):
    def test_normalize_strips_truncates_and_uses_referrer_alias(self):
        cleaned = normalize_traffic_source(
            {
                "utm_source": "  google  ",
                "utm_medium": "cpc",
                "utm_campaign": "x" * 300,
                "referrer": "https://example.com/landing",
            }
        )
        self.assertEqual(cleaned["utm_source"], "google")
        self.assertEqual(cleaned["utm_medium"], "cpc")
        self.assertEqual(len(cleaned["utm_campaign"]), 120)
        self.assertEqual(cleaned["first_visit_referrer"], "https://example.com/landing")

    def test_from_payload_checks_nested_snapshot_dicts(self):
        payload = {
            "request_details_snapshot": {
                "utm_source": "instagram",
                "traffic_source": {"utm_medium": "social"},
            }
        }
        # Top-level nested keys are checked first; traffic_source inside
        # request_details_snapshot is not a top-level candidate, so only the
        # direct request_details_snapshot values land.
        cleaned = traffic_source_from_payload(payload)
        self.assertEqual(cleaned["utm_source"], "instagram")

        nested = traffic_source_from_payload(
            {"traffic_source": {"utm_campaign": "launch", "utm_source": "tiktok"}}
        )
        self.assertEqual(nested["utm_campaign"], "launch")
        self.assertEqual(nested["utm_source"], "tiktok")

    def test_from_request_body_then_query_then_referer_header(self):
        factory = APIRequestFactory()
        request = factory.post(
            "/api/quote-requests/?utm_medium=cpc&utm_campaign=spring",
            {"utm_source": "google"},
            HTTP_REFERER="https://www.google.com/search?q=cards",
        )
        request.user = User(email="x@example.test")
        cleaned = traffic_source_from_request(request)
        self.assertEqual(cleaned["utm_source"], "google")
        self.assertEqual(cleaned["utm_medium"], "cpc")
        self.assertEqual(cleaned["utm_campaign"], "spring")
        self.assertEqual(
            cleaned["first_visit_referrer"], "https://www.google.com/search?q=cards"
        )

    def test_apply_is_fill_blank_only(self):
        quote_request = QuoteRequest(customer_name="T", utm_source="google")
        changed = apply_traffic_source(
            quote_request,
            {"utm_source": "bing", "utm_medium": "cpc"},
        )
        self.assertEqual(changed, ["utm_medium"])
        self.assertEqual(quote_request.utm_source, "google")
        self.assertEqual(quote_request.utm_medium, "cpc")

    def test_no_other_model_gained_traffic_fields(self):
        for field in ("utm_source", "utm_medium", "utm_campaign", "first_visit_referrer"):
            QuoteRequest._meta.get_field(field)  # present on QuoteRequest
            with self.assertRaises(FieldDoesNotExist):
                CalculatorDraft._meta.get_field(field)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TrafficSourceCaptureTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.client_user = User.objects.create_user(
            email="traffic-client@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Traffic Client",
        )
        self.manager = User.objects.create_user(
            email="traffic-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Traffic Manager",
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        self.shop_owner = User.objects.create_user(
            email="traffic-shop@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Traffic Shop",
            slug="traffic-shop",
            is_active=True,
            is_public=True,
        )

    def test_customer_create_captures_body_query_and_referer(self):
        self.api.force_authenticate(user=self.client_user)
        response = self.api.post(
            f"/api/quote-requests/?utm_medium=cpc",
            {
                "shop": self.shop.id,
                "customer_name": "Traffic Client",
                "customer_email": "traffic-client@example.test",
                "customer_phone": "+254700000001",
                "utm_source": "google",
                "utm_campaign": "spring-cards",
            },
            format="json",
            HTTP_REFERER="https://www.google.com/",
        )
        self.assertEqual(response.status_code, 201, response.content)
        quote_request = QuoteRequest.objects.get(created_by=self.client_user)
        self.assertEqual(quote_request.utm_source, "google")
        self.assertEqual(quote_request.utm_medium, "cpc")
        self.assertEqual(quote_request.utm_campaign, "spring-cards")
        self.assertEqual(quote_request.first_visit_referrer, "https://www.google.com/")

    def test_draft_send_captures_from_payload_and_explicit_traffic_source(self):
        draft = CalculatorDraft.objects.create(
            user=self.client_user,
            title="Traffic draft",
            status=CalculatorDraftStatus.DRAFT,
            calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
            intent=CalculatorDraftIntent.CLIENT_QUOTE_REQUEST,
            calculator_inputs_snapshot={"product_type": "flyer", "quantity": 100},
            request_details_snapshot={
                "customer_name": "Traffic Client",
                "utm_source": "instagram",
                "utm_medium": "social",
                "first_visit_referrer": "https://instagram.com/p/abc",
            },
        )
        requests = send_calculator_draft_to_shops(
            draft=draft,
            shops=[],
            request_details_snapshot={},
            traffic_source={"utm_campaign": "launch"},
        )
        self.assertEqual(len(requests), 1)
        quote_request = requests[0]
        self.assertEqual(quote_request.utm_source, "instagram")
        self.assertEqual(quote_request.utm_medium, "social")
        self.assertEqual(quote_request.utm_campaign, "launch")
        self.assertEqual(
            quote_request.first_visit_referrer, "https://instagram.com/p/abc"
        )

    def test_builder_send_copies_attribution_from_draft_request(self):
        draft_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.client_user,
            customer_name="Traffic Client",
            customer_email="traffic-client@example.test",
            status=QuoteStatus.DRAFT,
            utm_source="google",
            utm_medium="cpc",
            first_visit_referrer="https://google.com/",
        )
        item = QuoteItem.objects.create(
            quote_request=draft_request,
            title="Flyers",
            quantity=100,
        )
        created = send_quote_request_item_to_shop(
            draft=draft_request, item=item, user=self.client_user
        )
        self.assertEqual(created.utm_source, "google")
        self.assertEqual(created.utm_medium, "cpc")
        self.assertEqual(created.first_visit_referrer, "https://google.com/")

    def test_manager_created_request_for_client_captures_traffic_source(self):
        quote_request, _client_user, _invite = create_request_for_client(
            manager=self.manager,
            name="Walk In",
            phone="0700000002",
            contact_permitted=True,
            traffic_source={
                "utm_source": "referral",
                "utm_medium": "word-of-mouth",
                "first_visit_referrer": "https://example.com/referred",
            },
        )
        self.assertEqual(quote_request.utm_source, "referral")
        self.assertEqual(quote_request.utm_medium, "word-of-mouth")
        self.assertEqual(quote_request.utm_campaign, "")
        self.assertEqual(
            quote_request.first_visit_referrer, "https://example.com/referred"
        )


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    DIRECT_SHOP_STANDARD_MARKUP_RATE=Decimal("0.20"),
)
class TrafficSourceDirectShopTests(TestCase):
    def setUp(self):
        self.client_user = User.objects.create_user(
            email="traffic-direct@test.com",
            password="pass",
            role=User.Role.CLIENT,
            name="Direct Traffic Client",
        )
        self.shop_owner = User.objects.create_user(
            email="traffic-direct-shop@test.com",
            password="pass",
            role=User.Role.PRODUCTION,
        )
        self.shop = self._shop_with_pricing()
        PlatformFeePolicy.objects.update(is_active=False)
        PlatformFeePolicy.objects.create(
            name="Traffic direct policy",
            is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.10"),
            add_platform_fee_on_top=False,
        )

    def _shop_with_pricing(self):
        shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Traffic Direct Shop",
            slug="traffic-direct-shop",
            is_active=True,
            is_public=True,
        )
        machine = Machine.objects.create(
            shop=shop, name="Press", max_width_mm=320, max_height_mm=450, is_active=True
        )
        Paper.objects.create(
            shop=shop,
            name="300gsm Gloss",
            sheet_size="SRA3",
            gsm=300,
            paper_type="GLOSS",
            category="gloss",
            buying_price=Decimal("10.00"),
            selling_price=Decimal("20.00"),
            width_mm=320,
            height_mm=450,
            is_active=True,
        )
        PrintingRate.objects.create(
            machine=machine,
            sheet_size="SRA3",
            color_mode="COLOR",
            single_price=Decimal("35.00"),
            double_price=Decimal("70.00"),
            is_active=True,
        )
        FinishingRate.objects.create(
            shop=shop,
            name="Cutting",
            slug="cutting-traffic-direct",
            charge_unit=ChargeUnit.FLAT,
            billing_basis=FinishingBillingBasis.FLAT_PER_JOB,
            side_mode=FinishingSideMode.IGNORE_SIDES,
            price=Decimal("50.00"),
            is_active=True,
        )
        return shop

    def test_direct_shop_submission_captures_traffic_source(self):
        draft = CalculatorDraft.objects.create(
            user=self.client_user,
            direct_intake_shop=self.shop,
            intake_mode=CalculatorDraft.INTAKE_MODE_DIRECT_SHOP,
            title="Direct traffic job",
            calculator_inputs_snapshot={
                "product_type": "business_card",
                "quantity": 100,
                "width_mm": 85,
                "height_mm": 55,
                "paper_gsm": 300,
                "paper_type": "gloss",
                "print_sides": "SIMPLEX",
                "colour_mode": "COLOR",
            },
            request_details_snapshot={
                "customer_name": "Direct Traffic Client",
                "customer_email": "traffic-direct@test.com",
                "utm_source": "facebook",
                "utm_campaign": "eid-sale",
            },
        )
        result = submit_direct_shop_draft(
            draft=draft,
            client=self.client_user,
            traffic_source={"utm_medium": "social"},
        )
        self.assertEqual(result.quote_request.utm_source, "facebook")
        self.assertEqual(result.quote_request.utm_medium, "social")
        self.assertEqual(result.quote_request.utm_campaign, "eid-sale")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TrafficSourceAdminTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_superuser(
            email="traffic-admin@example.test", password="pass"
        )
        self.web = Client()
        self.web.force_login(self.staff)

        def _qr(name, **traffic):
            return QuoteRequest.objects.create(
                created_by=self.staff,
                customer_name=name,
                customer_email="buyer@example.test",
                status=QuoteStatus.SUBMITTED,
                **traffic,
            )

        self.google_paid = _qr(
            "Google Paid", utm_source="google", utm_medium="cpc", utm_campaign="spring"
        )
        self.google_unpaid = _qr(
            "Google Unpaid", utm_source="google", utm_medium="cpc", utm_campaign="spring"
        )
        self.unknown = _qr("Unknown Source")
        ManagedJob.objects.create(
            managed_reference="MJ-TRAFFIC-PAID",
            source_quote_request=self.google_paid,
            title="Paid job",
            status="payment_confirmed",
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
        )
        ManagedJob.objects.create(
            managed_reference="MJ-TRAFFIC-UNPAID",
            source_quote_request=self.google_unpaid,
            title="Unpaid job",
            status="awaiting_payment",
            payment_status=ManagedJobPaymentStatus.PENDING,
        )
        ManagedJob.objects.create(
            managed_reference="MJ-TRAFFIC-REFUNDED",
            source_quote_request=self.google_paid,
            title="Refunded job",
            status="cancelled",
            payment_status=ManagedJobPaymentStatus.REFUNDED,
        )

    def test_changelist_shows_traffic_columns_and_filters_work(self):
        url = reverse("admin:quotes_quoterequest_changelist")
        response = self.web.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertContains(response, "utm_source")
        self.assertContains(response, "Traffic source stats")

        filtered = self.web.get(url, {"utm_source": "google"})
        self.assertEqual(filtered.status_code, 200, filtered.content)
        self.assertContains(filtered, "Google Paid")
        self.assertContains(filtered, "Google Unpaid")
        self.assertNotContains(filtered, "Unknown Source")

    def test_source_stats_page_counts_requests_and_paid_jobs_per_source(self):
        response = self.web.get("/admin/quotes/quoterequest/source-stats/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertContains(response, "google")
        self.assertContains(response, "cpc")
        self.assertContains(response, "spring")
        self.assertContains(response, "(none)")

        stats = {(row["utm_source"], row["utm_medium"], row["utm_campaign"]): row for row in traffic_source_stats()}
        google = stats[("google", "cpc", "spring")]
        self.assertEqual(google["quote_requests"], 2)
        # One confirmed + one refunded on google requests; only confirmed counts.
        self.assertEqual(google["paid_jobs"], 1)
        unknown = stats[("(none)", "(none)", "(none)")]
        self.assertEqual(unknown["quote_requests"], 1)
        self.assertEqual(unknown["paid_jobs"], 0)

    def test_detail_page_shows_readonly_traffic_fieldset(self):
        url = reverse(
            "admin:quotes_quoterequest_change", args=[self.google_paid.pk]
        )
        response = self.web.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertContains(response, "Traffic source")
        self.assertContains(response, "google")
        self.assertContains(response, "first_visit_referrer")
