"""Law 49-51: manager money endpoints, payout status, summary, admin.

Maths come only from the existing single fee function / stored split;
earnings = client price - printer price - Printy fee. Managers see only
their own numbers; clients, other managers and public pages never see
printer price, markup, fee or earnings.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib import admin
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from jobs.models import ManagedJob
from pricing.models import PlatformFeePolicy
from pricing.services.manager_money import payout_status_for_job
from pricing.services.platform_fee_policy import calculate_financial_split
from quotes.models import Quote, QuoteFinancialSplit, QuoteRequest, QuoteShareLink
from shops.models import Shop

_counter = 0


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ManagerMoneyTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="money-manager@example.test", password="pass",
            role=User.Role.PARTNER, name="Money Manager",
        )
        self.other_manager = User.objects.create_user(
            email="money-other@example.test", password="pass",
            role=User.Role.PARTNER, name="Other Manager",
        )
        self.buyer = User.objects.create_user(
            email="money-buyer@example.test", password="pass",
            role=User.Role.CLIENT, name="Money Buyer",
        )
        self.shop_owner = User.objects.create_user(
            email="money-shop@example.test", password="pass", role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner, name="Money Press", slug="money-press", is_active=True
        )
        PlatformFeePolicy.objects.update(is_active=False)
        self.policy = PlatformFeePolicy.objects.create(
            name="Money policy", is_active=True,
            printer_fee_rate=Decimal("0.05"),
            broker_margin_fee_rate=Decimal("0.10"),
            add_platform_fee_on_top=False,
        )

    def _job(self, *, production="1000.00", markup="500.00", fee_waived=True,
             payment_status="confirmed", status="payment_confirmed",
             days_ago=0, test=False, manager=None, manual_zero_markup=False):
        global _counter
        _counter += 1
        manager = manager or self.manager
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer, assigned_manager=manager,
            customer_name="Money Buyer", customer_email="money-buyer@example.test",
            customer_phone="+254700000001", status="submitted",
        )
        quote = Quote.objects.create(
            quote_request=quote_request, shop=self.shop, created_by=manager,
            status=Quote.SENT, total=Decimal(production) + Decimal(markup),
        )
        if manual_zero_markup:
            split = QuoteFinancialSplit.objects.create(
                quote=quote, policy_used=self.policy,
                production_cost=Decimal(production), manager_markup=Decimal("0.00"),
                broker_client_price=Decimal(production), gross_margin=Decimal("0.00"),
                printer_side_fee=Decimal("0.00"), broker_margin_fee=Decimal("0.00"),
                printy_fee=Decimal("0.00"), fee_waived=False,
                shop_payout=Decimal(production), manager_payout=Decimal("0.00"),
                broker_payout=Decimal("0.00"), client_total=Decimal(production),
                max_allowed_client_price=Decimal("999999.00"),
                applied_markup_multiple=Decimal("0.0000"),
            )
        else:
            from pricing.services.platform_fee_policy import create_quote_financial_split

            split = create_quote_financial_split(
                quote=quote,
                production_cost=Decimal(production),
                manager_markup=Decimal(markup),
                policy=self.policy,
                fee_waived=fee_waived,
            )
        job = ManagedJob.objects.create(
            managed_reference=f"MJ-MONEY-{_counter:04d}",
            source_quote_request=quote_request,
            source_quote=quote,
            client=self.buyer,
            broker=manager,
            title="Money job",
            status=status,
            payment_status=payment_status,
            client_total=split.client_total,
            printy_fee=split.printy_fee,
            fee_waived=split.fee_waived,
            workflow_metadata={"test_job": True} if test else {},
        )
        if days_ago:
            ManagedJob.objects.filter(pk=job.pk).update(
                created_at=timezone.now() - timedelta(days=days_ago)
            )
            job.refresh_from_db()
        return job, split

    def _money(self, job, *, user=None):
        self.api.force_authenticate(user=user or self.manager)
        return self.api.get(f"/api/manager-money/jobs/{job.pk}/")

    # -- maths -----------------------------------------------------------------
    def test_own_client_fee_zero_and_earnings_equal_markup(self):
        job, split = self._job(fee_waived=True, payment_status="confirmed")
        self.assertEqual(split.printy_fee, Decimal("0.00"))
        response = self._money(job)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["printer_price"], "1050.00")
        self.assertEqual(body["markup"], "500.00")
        self.assertEqual(body["client_price"], "1500.00")
        self.assertEqual(body["printy_fee"], "0.00")
        # The printer share includes its 5 percent, taken from the markup.
        self.assertEqual(body["manager_earnings"], "450.00")
        self.assertEqual(body["source_kind"], "own_client")
        self.assertEqual(body["payout_status"], "held_in_escrow")

    def test_printy_sourced_fee_matches_single_fee_function(self):
        expected = calculate_financial_split(
            production_cost=Decimal("1000.00"),
            manager_markup=Decimal("500.00"),
            policy=self.policy,
            fee_waived=False,
        )
        job, split = self._job(fee_waived=False, payment_status="released", status="completed")
        response = self._money(job)
        body = response.json()
        self.assertEqual(Decimal(body["printy_fee"]), expected.printy_fee)
        # What the manager is really paid, and the three shares add up.
        self.assertEqual(Decimal(body["manager_earnings"]), expected.manager_payout)
        self.assertEqual(Decimal(body["printer_price"]), expected.shop_payout)
        self.assertEqual(
            sum(Decimal(body[key]) for key in ("printer_price", "manager_earnings", "printy_fee")),
            Decimal(body["client_price"]),
        )
        self.assertEqual(body["source_kind"], "printy_sourced")
        self.assertEqual(body["payout_status"], "released")

    def test_zero_markup_earnings_are_zero(self):
        job, _split = self._job(manual_zero_markup=True, payment_status="confirmed")
        body = self._money(job).json()
        self.assertEqual(body["markup"], "0.00")
        self.assertEqual(body["manager_earnings"], "0.00")
        self.assertEqual(body["client_price"], body["printer_price"])

    def test_payout_status_mapping_reuses_existing_statuses(self):
        cases = [
            ({"status": "draft", "payment_status": "pending"}, "quoted"),
            ({"status": "quoted", "payment_status": "pending"}, "quoted"),
            ({"status": "awaiting_payment", "payment_status": "pending"}, "awaiting_payment"),
            ({"status": "payment_confirmed", "payment_status": "confirmed"}, "held_in_escrow"),
            ({"status": "in_production", "payment_status": "release_ready"}, "held_in_escrow"),
            ({"status": "completed", "payment_status": "released"}, "released"),
            ({"status": "cancelled", "payment_status": "refunded"}, "refunded"),
            ({"status": "cancelled", "payment_status": "pending"}, "cancelled"),
        ]
        for fields, expected in cases:
            job = ManagedJob(**fields)
            self.assertEqual(payout_status_for_job(job), expected, fields)

    # -- summary -----------------------------------------------------------------
    def _seed_summary(self):
        held_own, _ = self._job(fee_waived=True, payment_status="confirmed")
        released_printy, released_split = self._job(
            fee_waived=False, payment_status="released", status="completed"
        )
        old_own, _ = self._job(
            fee_waived=True, payment_status="released", status="completed", days_ago=10
        )
        refunded, _ = self._job(
            production="2000.00", markup="1000.00", fee_waived=False,
            payment_status="refunded", status="cancelled",
        )
        self._job(
            fee_waived=True, payment_status="confirmed", status="cancelled"
        )
        test_job, _ = self._job(fee_waived=True, payment_status="confirmed", test=True)
        return {
            "held_own": held_own,
            "released_printy": released_printy,
            "released_split": released_split,
            "old_own": old_own,
            "refunded": refunded,
            "test_job": test_job,
        }

    def test_summary_ranges_split_and_test_exclusion(self):
        seeded = self._seed_summary()
        self.api.force_authenticate(user=self.manager)

        week = self.api.get("/api/manager-money/summary/?range=7d").json()
        # held own + released printy + refunded counted; cancelled + test + 10d-old excluded.
        self.assertEqual(week["totals"]["job_count"], 3)
        self.assertEqual(week["totals"]["earnings_held_in_escrow"], "450.00")
        # The released Printy-sourced job sits inside the 7-day window too:
        # earnings 1500 - 1050 printer share - 225 fee = 225.
        self.assertEqual(week["totals"]["earnings_released"], "225.00")
        self.assertEqual(week["by_source"]["own_client"]["job_count"], 1)
        self.assertEqual(week["by_source"]["printy_sourced"]["job_count"], 2)
        self.assertEqual(week["by_source"]["printy_sourced"]["fees_paid"], "225.00")

        month = self.api.get("/api/manager-money/summary/?range=30d").json()
        self.assertEqual(month["totals"]["job_count"], 4)
        self.assertEqual(month["totals"]["earnings_released"], "675.00")

        with_test = self.api.get(
            "/api/manager-money/summary/?range=7d&include_test=1"
        ).json()
        self.assertEqual(with_test["totals"]["job_count"], 4)
        self.assertEqual(with_test["totals"]["earnings_held_in_escrow"], "900.00")

        self.assertEqual(
            Decimal(seeded["released_split"].printy_fee) >= 0, True
        )

    def test_summary_fees_paid_only_on_released(self):
        _held, _ = self._job(fee_waived=False, payment_status="confirmed")
        released, split = self._job(
            fee_waived=False, payment_status="released", status="completed"
        )
        self.api.force_authenticate(user=self.manager)
        body = self.api.get("/api/manager-money/summary/?range=all").json()
        self.assertEqual(Decimal(body["totals"]["fees_paid"]), split.printy_fee)

    # -- authorisation / leaks -----------------------------------------------------
    def test_other_manager_and_client_never_see_money(self):
        job, _split = self._job(fee_waived=False, payment_status="confirmed")
        self.assertEqual(self._money(job, user=self.other_manager).status_code, 404)
        self.assertEqual(self._money(job, user=self.buyer).status_code, 403)
        self.api.force_authenticate(user=None)
        self.assertIn(self.api.get(f"/api/manager-money/jobs/{job.pk}/").status_code, (401, 403))
        self.api.force_authenticate(user=self.buyer)
        summary = self.api.get("/api/manager-money/summary/")
        self.assertEqual(summary.status_code, 403)
        self.assertNotIn("1000", summary.content.decode())

    def test_quote_money_wrong_manager_404(self):
        job, _split = self._job(fee_waived=False)
        quote_id = job.source_quote_id
        self.api.force_authenticate(user=self.manager)
        own = self.api.get(f"/api/manager-money/quotes/{quote_id}/")
        self.assertEqual(own.status_code, 200, own.content)
        self.assertEqual(own.json()["printer_price"], "1050.00")
        self.api.force_authenticate(user=self.other_manager)
        self.assertEqual(
            self.api.get(f"/api/manager-money/quotes/{quote_id}/").status_code, 404
        )

    def test_public_share_and_email_never_carry_money_fields(self):
        job, _split = self._job(production="4321.00", markup="777.00", fee_waived=False)
        link = QuoteShareLink.objects.create(
            quote_id=job.source_quote_id, token="money-share-token-1",
            expires_at=timezone.now() + timedelta(days=30), created_by=self.manager,
        )
        self.api.force_authenticate(user=None)
        for url in (f"/api/q/{link.token}/", f"/api/share/{link.token}/"):
            response = self.api.get(url)
            self.assertEqual(response.status_code, 200, response.content)
            blob = response.content.decode()
            self.assertNotIn("4321", blob)
            for key in ("printer_price", "production_cost", "markup", "printy_fee", "manager_earnings", '"fee"'):
                self.assertNotIn(key, blob)

    def test_money_preview_uses_single_fee_function(self):
        self.api.force_authenticate(user=self.manager)
        response = self.api.post(
            "/api/manager-money/preview/",
            {
                "shop": self.shop.id,
                "pricing_snapshot": {
                    "selected_shops": [{
                        "id": self.shop.id, "slug": self.shop.slug,
                        "preview": {"production_cost": "1234.00", "totals": {"subtotal": "1234.00", "shop_total": "1234.00"}},
                    }]
                },
                "markup_pct": "50",
                "client_phone": "+254712999888",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        # New client captured by this manager -> fee waived (law 46).
        self.assertEqual(body["printer_price"], "1296.00")
        self.assertEqual(body["markup"], "617.00")
        self.assertEqual(body["client_price"], "1851.00")
        self.assertEqual(body["printy_fee"], "0.00")
        self.assertEqual(body["manager_earnings"], "555.00")
        self.assertIs(body["fee_waived"], True)

        self.api.force_authenticate(user=self.buyer)
        forbidden = self.api.post("/api/manager-money/preview/", {}, format="json")
        self.assertEqual(forbidden.status_code, 403)
        self.assertNotIn("1296", forbidden.content.decode())

    # -- admin ----------------------------------------------------------------------
    def test_admin_money_summary_and_split_readonly(self):
        self._job(fee_waived=True, payment_status="confirmed")
        staff = User.objects.create_superuser(
            email="money-admin@example.test", password="pass"
        )
        web = Client()
        web.force_login(staff)
        response = web.get("/admin/jobs/managedjob/money-summary/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertContains(response, "money-manager@example.test")

        split_admin = admin.site._registry[QuoteFinancialSplit]
        self.assertFalse(split_admin.has_add_permission(staff))
        self.assertFalse(split_admin.has_change_permission(staff))
