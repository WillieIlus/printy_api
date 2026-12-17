"""Regression tests for the Printy Backend Admin presentation facelift.

These tests focus on chrome, permissions, and the nested QuoteItem ->
QuoteItemFinishing inline admin, without changing any API/business logic.
"""
from decimal import Decimal

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from jobs.models import ManagedJob
from payments.models import Payment
from pricing.models import FinishingRate
from quotes.models import QuoteItem, QuoteItemFinishing, QuoteRequest
from shops.models import Shop

User = get_user_model()


class PrintyAdminBaseTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="ui-admin@example.test", password="pass12345", name="UI Admin"
        )
        cls.owner = User.objects.create_user(
            email="shop-owner@example.test", password="pass12345", name="Shop Owner", role="partner"
        )
        cls.shop = Shop.objects.create(name="Printy Test Shop", owner=cls.owner, slug="printy-test-shop")
        cls.rate = FinishingRate.objects.create(
            shop=cls.shop, name="Gloss Lamination", slug="gloss-lamination", price=Decimal("20.00")
        )
        cls.rate_two = FinishingRate.objects.create(
            shop=cls.shop, name="Matt Lamination", slug="matt-lamination", price=Decimal("25.00")
        )
        cls.quote_request = QuoteRequest.objects.create(
            shop=cls.shop,
            customer_name="Nested Buyer",
            customer_email="buyer@example.test",
            status="submitted",
        )
        cls.item = QuoteItem.objects.create(
            quote_request=cls.quote_request,
            quantity=100,
            pricing_mode="SHEET",
        )
        cls.finishing = QuoteItemFinishing.objects.create(
            quote_item=cls.item,
            finishing_rate=cls.rate,
            apply_to_sides="BOTH",
        )

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.admin)


class BrandingAndShellTests(PrintyAdminBaseTestCase):
    def test_login_page_is_branded_without_django_admin_branding(self):
        client = Client()
        response = client.get(reverse("admin:login"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Printy Backend Admin", html)
        self.assertIn("printy_admin/img/printy-logo.svg", html)
        self.assertIn("Sign in", html)
        self.assertNotIn("Django administration", html)
        self.assertNotIn("Django site admin", html)
        self.assertIn("pi-login-card", html)

    def test_login_and_logout_flow_still_works(self):
        client = Client()
        response = client.post(
            reverse("admin:login"),
            {"username": self.admin.email, "password": "pass12345", "next": reverse("admin:index")},
        )
        self.assertEqual(response.status_code, 302)
        dashboard = client.get(reverse("admin:index"))
        self.assertEqual(dashboard.status_code, 200)
        logged_out = client.post(reverse("admin:logout"))
        self.assertEqual(logged_out.status_code, 200)
        self.assertIn("You are signed out", logged_out.content.decode())
        # Protected page redirects to login again.
        self.assertEqual(client.get(reverse("admin:index")).status_code, 302)

    def test_dashboard_is_a_grouped_printy_landing_page(self):
        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Printy Backend Admin", html)
        self.assertIn("Backend Admin", html)
        self.assertIn("printy_admin/img/printy-logo.svg", html)
        self.assertIn("Operations overview", html)
        self.assertIn("Accounts and Users", html)
        self.assertIn("Shops and Printing Partners", html)
        self.assertIn("Quote Requests and Quotes", html)
        self.assertIn("Managed Jobs and Production", html)
        self.assertIn("Payments and Financial Records", html)
        self.assertIn("Pricing and Platform Configuration", html)
        self.assertIn("pi-model-card", html)
        self.assertIn("Recent actions", html)
        self.assertIn(reverse("admin:quotes_quoterequest_changelist"), html)
        self.assertIn("logout", html)
        self.assertNotIn("Django administration", html)
        self.assertNotIn("Django site admin", html)
        self.assertNotIn("admin/css/dashboard.css", html)

    def test_app_index_uses_model_cards(self):
        response = self.client.get(reverse("admin:app_list", args=["quotes"]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("pi-model-card", html)
        self.assertIn("Quote requests", html)
        self.assertIn("Printy Backend Admin", html)

    def test_theme_static_assets_are_resolvable(self):
        from django.contrib.staticfiles import finders

        for asset in (
            "printy_admin/css/printy_admin.css",
            "printy_admin/js/printy_admin.js",
            "printy_admin/img/printy-logo.svg",
            "printy_admin/img/printy-mark.svg",
            "printy_admin/img/favicon.svg",
        ):
            self.assertIsNotNone(finders.find(asset), asset)


class PermissionAwareNavigationTests(TestCase):
    def test_staff_with_only_shop_view_sees_only_permitted_models_and_actions(self):
        staff = User.objects.create_user(
            email="shop-viewer@example.test",
            password="pass12345",
            name="Shop Viewer",
            is_staff=True,
            is_active=True,
        )
        view_shop = Permission.objects.get(codename="view_shop")
        staff.user_permissions.add(view_shop)

        client = Client()
        client.force_login(staff)
        response = client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Shops and Printing Partners", html)
        self.assertIn("Shops", html)
        self.assertIn(reverse("admin:shops_shop_changelist"), html)
        self.assertNotIn(reverse("admin:shops_shop_add"), html)
        self.assertNotIn("Accounts and Users", html)
        self.assertNotIn(reverse("admin:quotes_quoterequest_changelist"), html)
        # Add URL remains forbidden.
        self.assertEqual(client.get(reverse("admin:shops_shop_add")).status_code, 403)

        changelist = client.get(reverse("admin:shops_shop_changelist"))
        self.assertEqual(changelist.status_code, 200)
        self.assertNotIn(reverse("admin:shops_shop_add"), changelist.content.decode())


class ChangelistAndFormTests(PrintyAdminBaseTestCase):
    def test_changelist_uses_printy_soft_table_and_keeps_search_filters_actions(self):
        response = self.client.get(reverse("admin:quotes_quoterequest_changelist"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("pi-results", html)
        self.assertIn("pi-table", html)
        self.assertIn('id="result_list"', html)
        self.assertIn('id="changelist-form"', html)
        self.assertIn('id="changelist-search"', html)
        self.assertIn("pi-filter-panel", html)
        self.assertIn("Traffic source stats", html)
        self.assertIn("action-select", html)
        self.assertNotIn("Django administration", html)

        searched = self.client.get(
            reverse("admin:quotes_quoterequest_changelist"), {"q": "Nested Buyer"}
        )
        self.assertEqual(searched.status_code, 200)
        self.assertContains(searched, "Nested Buyer")

        filtered = self.client.get(
            reverse("admin:quotes_quoterequest_changelist"), {"status__exact": "submitted"}
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertContains(filtered, "Nested Buyer")

        sorted_response = self.client.get(
            reverse("admin:quotes_quoterequest_changelist"), {"o": "5"}
        )
        self.assertEqual(sorted_response.status_code, 200)

    def test_all_registered_model_changelists_render(self):
        for model in admin.site._registry:
            url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, f"{model._meta.label} changelist failed")

    def test_all_registered_model_add_forms_render(self):
        request = RequestFactory().get("/admin/")
        request.user = self.admin
        checked = 0
        for model, model_admin in admin.site._registry.items():
            if not model_admin.has_add_permission(request):
                continue
            url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_add")
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, f"{model._meta.label} add form failed")
            checked += 1
        self.assertGreater(checked, 0)

    def test_quoterequest_change_form_renders_fieldsets_and_nested_finishings(self):
        url = reverse("admin:quotes_quoterequest_change", args=[self.quote_request.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Customer and request", html)
        self.assertIn("Traffic source", html)
        self.assertIn("Quote items", html)
        self.assertIn("pi-nested", html)
        self.assertIn("Finishings", html)
        self.assertIn("Gloss Lamination", html)
        self.assertIn("data-nested-add", html)
        self.assertIn("items-0-finishings-TOTAL_FORMS", html)
        self.assertIn("items-__prefix__-finishings", html)
        self.assertIn("pi-item-card", html)
        self.assertIn("History", html)

    def test_nested_finishings_create_update_and_delete_through_change_view(self):
        url = reverse("admin:quotes_quoterequest_change", args=[self.quote_request.pk])
        base_data = {
            "shop": str(self.shop.pk),
            "assigned_manager": "",
            "created_by": "",
            "customer_name": "Nested Buyer",
            "customer_email": "buyer@example.test",
            "customer_phone": "",
            "status": "submitted",
            "delivery_preference": "",
            "notes": "",
            "delivery_address": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": str(self.item.pk),
            "items-0-quote_request": str(self.quote_request.pk),
            "items-0-product": "",
            "items-0-quantity": "150",
            "items-0-pricing_mode": "SHEET",
            "items-0-paper": "",
            "items-0-chosen_width_mm": "",
            "items-0-chosen_height_mm": "",
            "items-0-sides": "SIMPLEX",
            "items-0-color_mode": "BW",
            "items-0-machine": "",
            "items-0-special_instructions": "",
            "items-0-finishings-TOTAL_FORMS": "2",
            "items-0-finishings-INITIAL_FORMS": "1",
            "items-0-finishings-MIN_NUM_FORMS": "0",
            "items-0-finishings-MAX_NUM_FORMS": "1000",
            "items-0-finishings-0-id": str(self.finishing.pk),
            "items-0-finishings-0-quote_item": str(self.item.pk),
            "items-0-finishings-0-finishing_rate": str(self.rate.pk),
            "items-0-finishings-0-apply_to_sides": "BOTH",
            "items-0-finishings-0-coverage_qty": "",
            "items-0-finishings-0-price_override": "",
            "items-0-finishings-1-id": "",
            "items-0-finishings-1-quote_item": str(self.item.pk),
            "items-0-finishings-1-finishing_rate": str(self.rate_two.pk),
            "items-0-finishings-1-apply_to_sides": "SINGLE",
            "items-0-finishings-1-coverage_qty": "10",
            "items-0-finishings-1-price_override": "",
            "attachments-TOTAL_FORMS": "0",
            "attachments-INITIAL_FORMS": "0",
            "attachments-MIN_NUM_FORMS": "0",
            "attachments-MAX_NUM_FORMS": "1000",
            "_continue": "Save and continue editing",
            "_save": "Save",
        }
        response = self.client.post(url, base_data)
        self.assertEqual(response.status_code, 302, response.content.decode()[:3000])
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 150)
        self.assertEqual(self.item.finishings.count(), 2)
        self.assertTrue(self.item.finishings.filter(finishing_rate=self.rate_two).exists())

        # Delete the original finishing by checking DELETE on the nested row.
        # The row keeps its existing index; Django formset deletion is by flag.
        self.finishing.refresh_from_db()
        delete_data = dict(base_data)
        delete_data["items-0-finishings-TOTAL_FORMS"] = "1"
        delete_data.pop("items-0-finishings-1-id", None)
        delete_data.pop("items-0-finishings-1-quote_item", None)
        delete_data.pop("items-0-finishings-1-finishing_rate", None)
        delete_data.pop("items-0-finishings-1-apply_to_sides", None)
        delete_data.pop("items-0-finishings-1-coverage_qty", None)
        delete_data.pop("items-0-finishings-1-price_override", None)
        delete_data["items-0-finishings-0-DELETE"] = "on"
        response = self.client.post(url, delete_data)
        self.assertEqual(response.status_code, 302, response.content.decode()[:3000])
        self.assertFalse(QuoteItemFinishing.objects.filter(pk=self.finishing.pk).exists())
        self.assertEqual(self.item.finishings.count(), 1)

    def test_nested_finishings_can_be_added_on_the_add_view(self):
        url = reverse("admin:quotes_quoterequest_add")
        data = {
            "shop": str(self.shop.pk),
            "customer_name": "Brand New Buyer",
            "customer_email": "new-buyer@example.test",
            "status": "submitted",
            "delivery_preference": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": "",
            "items-0-quote_request": "",
            "items-0-product": "",
            "items-0-quantity": "25",
            "items-0-pricing_mode": "SHEET",
            "items-0-paper": "",
            "items-0-chosen_width_mm": "",
            "items-0-chosen_height_mm": "",
            "items-0-sides": "SIMPLEX",
            "items-0-color_mode": "BW",
            "items-0-machine": "",
            "items-0-special_instructions": "",
            "items-0-finishings-TOTAL_FORMS": "1",
            "items-0-finishings-INITIAL_FORMS": "0",
            "items-0-finishings-MIN_NUM_FORMS": "0",
            "items-0-finishings-MAX_NUM_FORMS": "1000",
            "items-0-finishings-0-id": "",
            "items-0-finishings-0-quote_item": "",
            "items-0-finishings-0-finishing_rate": str(self.rate.pk),
            "items-0-finishings-0-apply_to_sides": "SINGLE",
            "items-0-finishings-0-coverage_qty": "5",
            "items-0-finishings-0-price_override": "",
            "attachments-TOTAL_FORMS": "0",
            "attachments-INITIAL_FORMS": "0",
            "attachments-MIN_NUM_FORMS": "0",
            "attachments-MAX_NUM_FORMS": "1000",
            "_continue": "Save and continue editing",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, response.content.decode()[:3000])
        created = QuoteRequest.objects.get(customer_name="Brand New Buyer")
        self.assertEqual(created.items.count(), 1)
        new_item = created.items.get()
        self.assertEqual(new_item.quantity, 25)
        self.assertEqual(new_item.finishings.count(), 1)
        finishing = new_item.finishings.get()
        self.assertEqual(finishing.finishing_rate_id, self.rate.pk)
        self.assertEqual(finishing.coverage_qty, Decimal("5"))

    def test_nested_finishing_validation_errors_are_shown_and_nothing_saves(self):
        url = reverse("admin:quotes_quoterequest_change", args=[self.quote_request.pk])
        data = {
            "shop": str(self.shop.pk),
            "customer_name": "Nested Buyer",
            "customer_email": "buyer@example.test",
            "status": "submitted",
            "delivery_preference": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "1",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-id": str(self.item.pk),
            "items-0-quote_request": str(self.quote_request.pk),
            "items-0-quantity": "999",
            "items-0-pricing_mode": "SHEET",
            "items-0-sides": "SIMPLEX",
            "items-0-color_mode": "BW",
            "items-0-finishings-TOTAL_FORMS": "1",
            "items-0-finishings-INITIAL_FORMS": "1",
            "items-0-finishings-MIN_NUM_FORMS": "0",
            "items-0-finishings-MAX_NUM_FORMS": "1000",
            "items-0-finishings-0-id": str(self.finishing.pk),
            "items-0-finishings-0-quote_item": str(self.item.pk),
            "items-0-finishings-0-finishing_rate": "",
            "items-0-finishings-0-apply_to_sides": "BOTH",
            "attachments-TOTAL_FORMS": "0",
            "attachments-INITIAL_FORMS": "0",
            "attachments-MIN_NUM_FORMS": "0",
            "attachments-MAX_NUM_FORMS": "1000",
            "_continue": "Save and continue editing",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Please correct the errors in the finishing details below.", html)
        self.assertIn("errorlist", html)
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 100)
        self.finishing.refresh_from_db()
        self.assertEqual(self.finishing.finishing_rate_id, self.rate.pk)

    def test_managedjob_change_form_has_structured_fieldsets_and_operation_inlines(self):
        job = ManagedJob.objects.create(managed_reference="MJ-UI-1", title="UI Job")
        response = self.client.get(reverse("admin:jobs_managedjob_change", args=[job.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Job overview", html)
        self.assertIn("Workflow and status", html)
        self.assertIn("Financials", html)
        self.assertIn("Shop assignments", html)
        self.assertIn("Job files", html)
        self.assertIn("Job status events", html)
        self.assertIn("Payouts", html)
        self.assertIn("Protected workflow state (read-only)", html)
        self.assertNotIn('name="handover_code"', html)
        self.assertNotIn('name="status"', html)

    def test_payment_change_form_has_linked_record_inlines(self):
        payment = Payment.objects.create(
            amount=Decimal("100.00"),
            currency="KES",
            method="mpesa",
            provider="mpesa",
            status="pending",
        )
        response = self.client.get(reverse("admin:payments_payment_change", args=[payment.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Payment overview", html)
        self.assertIn("M-Pesa STK requests", html)
        self.assertIn("Phone payment consents", html)

    def test_shop_change_form_has_grouped_fieldsets_and_resource_inlines(self):
        response = self.client.get(reverse("admin:shops_shop_change", args=[self.shop.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Shop identity", html)
        self.assertIn("Contact and location", html)
        self.assertIn("Operations and hours", html)
        self.assertIn("Machines", html)
        self.assertIn("Paper stock", html)
        self.assertIn("Finishing rates", html)

    def test_object_history_and_delete_confirmation_are_styled(self):
        job = ManagedJob.objects.create(managed_reference="MJ-UI-2", title="History Job")
        history = self.client.get(reverse("admin:jobs_managedjob_history", args=[job.pk]))
        self.assertEqual(history.status_code, 200)
        self.assertIn("Change history", history.content.decode())
        delete_page = self.client.get(reverse("admin:jobs_managedjob_delete", args=[job.pk]))
        self.assertEqual(delete_page.status_code, 200)
        html = delete_page.content.decode()
        self.assertIn("Yes, delete", html)
        self.assertIn("pi-btn-danger", html)
        self.assertNotIn("Django administration", html)

    def test_password_change_pages_render_in_printy_theme(self):
        response = self.client.get(reverse("admin:password_change"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Account security", html)
        self.assertIn("Change password", html)
        self.assertNotIn("Django administration", html)

    def test_no_visible_django_branding_on_key_admin_pages(self):
        from html.parser import HTMLParser

        class TextExtractor(HTMLParser):
            def __init__(self):
                super().__init__()
                self._skip = 0
                self.parts = []

            def handle_starttag(self, tag, attrs):
                if tag in {"script", "style", "template"}:
                    self._skip += 1

            def handle_endtag(self, tag):
                if tag in {"script", "style", "template"} and self._skip:
                    self._skip -= 1

            def handle_data(self, data):
                if not self._skip:
                    self.parts.append(data)

        job = ManagedJob.objects.create(managed_reference="MJ-UI-TEXT", title="Branding Job")
        pages = [
            reverse("admin:index"),
            reverse("admin:quotes_quoterequest_changelist"),
            reverse("admin:quotes_quoterequest_change", args=[self.quote_request.pk]),
            reverse("admin:jobs_managedjob_change", args=[job.pk]),
            reverse("admin:jobs_managedjob_history", args=[job.pk]),
            reverse("admin:jobs_managedjob_delete", args=[job.pk]),
            reverse("admin:password_change"),
            reverse("admin:app_list", args=["quotes"]),
        ]
        for url in pages:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            parser = TextExtractor()
            parser.feed(response.content.decode())
            visible = " ".join(parser.parts)
            self.assertNotIn("Django administration", visible, url)
            self.assertNotIn("Django site admin", visible, url)
            self.assertNotIn("Django", visible, url)
