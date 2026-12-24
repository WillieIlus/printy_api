"""2.2 admin payout-run batching tests (sandbox fakes; no network)."""
from __future__ import annotations

from decimal import Decimal
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from config.test_settings import TEST_B2C_SETTINGS
from jobs import auto_payouts, payout_run_services
from jobs.choices import (
    JobAssignmentStatus,
    ManagedJobExceptionStatus,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)
from jobs.models import JobAssignment, ManagedJob, ManagedJobPayout as P, PayoutRun
from notifications.models import Notification
from payments.b2c import B2CAmbiguous, B2CNotSent
from payments.models import Payment
from pricing.models import PlatformFeePolicy
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteFinancialSplit, QuoteRequest
from shops.models import Shop

ON = override_settings(**TEST_B2C_SETTINGS)


class FakeB2C:
    def __init__(self, behaviour="accept"):
        self.behaviour = behaviour
        self.calls = []

    def send(self, *, msisdn, amount, originator_conversation_id, remarks, occasion=""):
        self.calls.append(
            {
                "msisdn": msisdn,
                "amount": amount,
                "key": originator_conversation_id,
                "remarks": remarks,
                "occasion": occasion,
            }
        )
        behaviour = self.behaviour(len(self.calls)) if callable(self.behaviour) else self.behaviour
        if isinstance(behaviour, Exception):
            raise behaviour
        return {
            "ConversationID": f"AG_RUN_{originator_conversation_id}",
            "OriginatorConversationID": originator_conversation_id,
            "ResponseCode": "0",
        }


def run_result_body(run, *, code=0, amount=None, receipt="RUNRCPT1", occ=None, conversation_id=None):
    params = [
        {"Key": "TransactionAmount", "Value": float(amount if amount is not None else run.total_amount)},
        {"Key": "TransactionReceipt", "Value": receipt},
    ]
    return {
        "Result": {
            "ResultType": 0,
            "ResultCode": code,
            "ResultDesc": "Processed" if code == 0 else "Declined",
            "OriginatorConversationID": occ if occ is not None else run.idempotency_key,
            "ConversationID": conversation_id if conversation_id is not None else run.b2c_conversation_id,
            "TransactionID": receipt,
            "ResultParameters": {"ResultParameter": params} if code == 0 else {},
        }
    }


class PayoutRunBase(TestCase):
    def setUp(self):
        PlatformFeePolicy.objects.update(is_active=False)
        self.policy = PlatformFeePolicy.objects.create(name="Payout run policy", is_active=True)
        self.admin = User.objects.create_superuser(email="pr-admin@example.com", password="x")
        self.buyer = User.objects.create_user(
            email="pr-buyer@example.com", password="x", role=User.Role.CLIENT
        )
        self.manager1 = User.objects.create_user(
            email="pr-m1@example.com", password="x", role=User.Role.PARTNER,
            partner_profile_enabled=True, name="Manager One",
        )
        self.manager2 = User.objects.create_user(
            email="pr-m2@example.com", password="x", role=User.Role.PARTNER,
            partner_profile_enabled=True, name="Manager Two",
        )
        self.manager3 = User.objects.create_user(
            email="pr-m3@example.com", password="x", role=User.Role.PARTNER,
            partner_profile_enabled=True, name="Manager Three",
        )
        self.printer1 = User.objects.create_user(
            email="pr-p1@example.com", password="x", role=User.Role.PRODUCTION, name="Printer One"
        )
        self.printer2 = User.objects.create_user(
            email="pr-p2@example.com", password="x", role=User.Role.PRODUCTION, name="Printer Two"
        )
        self.verify_phone(self.manager1, "254711000001")
        self.verify_phone(self.manager2, "254711000002")
        self.verify_phone(self.manager3, "254711000003")
        self.verify_phone(self.printer1, "254711000011")
        self.verify_phone(self.printer2, "254711000012")
        self.shop1 = Shop.objects.create(
            owner=self.printer1, name="PR Press 1", slug="pr-press-1", is_active=True
        )
        self.shop2 = Shop.objects.create(
            owner=self.printer2, name="PR Press 2", slug="pr-press-2", is_active=True
        )
        self._shops = {self.printer1.id: self.shop1, self.printer2.id: self.shop2}
        self._seq = 0
        self.api = APIClient()

    @staticmethod
    def verify_phone(user, number):
        UserProfile.objects.update_or_create(
            user=user,
            defaults={"phone_normalized": number, "phone_verified_at": timezone.now()},
        )

    def shop_for(self, printer):
        if printer is None:
            return None
        shop = self._shops.get(printer.id)
        if shop is None:
            self._seq += 1
            shop = Shop.objects.create(
                owner=printer,
                name=f"PR Press {printer.id}",
                slug=f"pr-press-{printer.id}-{self._seq}",
                is_active=True,
            )
            self._shops[printer.id] = shop
        return shop

    def make_job(
        self,
        *,
        manager="default",
        printer="default",
        shop_payout=Decimal("800.00"),
        manager_payout=Decimal("240.00"),
        printy_fee=Decimal("160.00"),
        status=ManagedJobStatus.COMPLETED,
        completion_method=ManagedJob.COMPLETION_BUYER_HANDOVER,
        paid=True,
        payment_status=ManagedJobPaymentStatus.CONFIRMED,
        dispute_open=False,
        payout_hold=False,
        tag=None,
        shop=None,
    ):
        self._seq += 1
        tag = tag or f"J{self._seq}"
        if manager == "default":
            manager = self.manager1
        if printer == "default":
            printer = self.printer1
        if shop is None:
            shop = self.shop_for(printer)
        client_total = Decimal(shop_payout) + Decimal(manager_payout) + Decimal(printy_fee)
        request = QuoteRequest.objects.create(
            shop=shop,
            created_by=self.buyer,
            customer_name="PR Buyer",
            status=QuoteStatus.CLOSED,
            request_snapshot={},
            request_reference=f"QR-PR-{tag}",
        )
        quote = Quote.objects.create(
            quote_request=request,
            shop=shop,
            created_by=manager or self.buyer,
            status=QuoteOfferStatus.ACCEPTED,
            total=client_total,
            quote_reference=f"Q-PR-{tag}",
        )
        QuoteFinancialSplit.objects.create(
            quote=quote,
            policy_used=self.policy,
            production_cost=shop_payout,
            broker_client_price=client_total,
            gross_margin=client_total - Decimal(shop_payout),
            printer_side_fee=Decimal("0.00"),
            broker_margin_fee=printy_fee,
            printy_fee=printy_fee,
            shop_payout=shop_payout,
            manager_payout=manager_payout,
            broker_payout=manager_payout,
            client_total=client_total,
            max_allowed_client_price=client_total * 2,
            applied_markup_multiple=Decimal("1.5000"),
        )
        job = ManagedJob.objects.create(
            managed_reference=f"MJ-PR-{tag}",
            title=f"Payout run job {tag}",
            source_quote_request=request,
            source_quote=quote,
            client=self.buyer,
            broker=manager,
            assigned_shop=shop,
            created_by=manager or self.buyer,
            status=status,
            payment_status=payment_status,
            client_total=client_total,
            printy_fee=printy_fee,
            broker_payout=manager_payout,
            delivered_at=timezone.now(),
            completed_at=timezone.now() if status == ManagedJobStatus.COMPLETED else None,
            completion_method=completion_method if status == ManagedJobStatus.COMPLETED else "",
            dispute_open=dispute_open,
            exception_status=(
                ManagedJobExceptionStatus.DISPUTE_OPEN if dispute_open else ManagedJobExceptionStatus.CLEAR
            ),
            payout_hold=payout_hold,
        )
        JobAssignment.objects.create(
            managed_job=job,
            assigned_shop=shop,
            source_quote=quote,
            shop_payout=shop_payout,
            status=JobAssignmentStatus.COMPLETED,
        )
        if paid:
            Payment.objects.create(
                quote=quote,
                managed_job=job,
                payer=self.buyer,
                amount=client_total,
                status=Payment.STATUS_PAID,
                mpesa_receipt_number=f"PAYPR{self._seq}",
            )
        return job

    def prepare(self, job):
        auto_payouts.prepare_job_payouts(job.id)
        return list(P.objects.filter(managed_job=job).order_by("id"))

    def execute(self, payout_ids=None, job_ids=None, token="tok-1", client=None, **kwargs):
        return payout_run_services.execute_payout_run(
            payout_ids=payout_ids or [],
            job_ids_to_prepare=job_ids or [],
            idempotency_token=token,
            admin=self.admin,
            client=client or FakeB2C(),
            **kwargs,
        )

    def as_admin(self):
        self.api.force_authenticate(self.admin)
        return self.api


@ON
class PayoutRunGroupingTests(PayoutRunBase):
    def test_six_jobs_three_managers_two_printers_make_five_groups(self):
        jobs = [
            self.make_job(manager=self.manager1, printer=self.printer1, tag="g1"),
            self.make_job(manager=self.manager2, printer=self.printer1, tag="g2"),
            self.make_job(manager=self.manager3, printer=self.printer1, tag="g3"),
            self.make_job(manager=self.manager1, printer=self.printer2, tag="g4"),
            self.make_job(manager=self.manager2, printer=self.printer2, tag="g5"),
            self.make_job(manager=self.manager3, printer=self.printer2, tag="g6"),
        ]
        for job in jobs:
            self.prepare(job)
        preview = payout_run_services.build_payout_run_preview()
        self.assertEqual(len(preview["groups"]), 5)
        self.assertEqual(sum(group["payout_count"] for group in preview["groups"]), 12)
        by_recipient = {group["recipient_id"]: group for group in preview["groups"]}
        for manager in (self.manager1, self.manager2, self.manager3):
            group = by_recipient[manager.id]
            self.assertEqual(group["roles"], ["manager"])
            self.assertEqual(group["job_count"], 2)
            self.assertEqual(group["total"], "480.00")
            self.assertEqual(len(group["lines"]), 2)
        for printer in (self.printer1, self.printer2):
            group = by_recipient[printer.id]
            self.assertEqual(group["roles"], ["shop"])
            self.assertEqual(group["job_count"], 3)
            self.assertEqual(group["total"], "2400.00")
        self.assertTrue(all(group["executable"] for group in preview["groups"]))
        # Masked phone only; no client contact in the payload.
        raw = str(preview).lower()
        self.assertNotIn("pr-buyer@example.com", raw)
        self.assertNotIn("254711000001", raw)
        self.assertIn("*", by_recipient[self.manager1.id]["recipient_phone"])

    def test_person_who_is_both_manager_and_shop_owner_is_one_group(self):
        both = User.objects.create_user(
            email="pr-both@example.com", password="x", role=User.Role.PARTNER,
            partner_profile_enabled=True, name="Both Roles",
        )
        self.verify_phone(both, "254711000099")
        shop = Shop.objects.create(owner=both, name="Both Shop", slug="both-shop", is_active=True)
        job = self.make_job(
            manager=both,
            printer=both,
            shop=shop,
            shop_payout=Decimal("600.00"),
            manager_payout=Decimal("300.00"),
            printy_fee=Decimal("100.00"),
            tag="both",
        )
        self.prepare(job)
        preview = payout_run_services.build_payout_run_preview()
        groups = [group for group in preview["groups"] if group["recipient_id"] == both.id]
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["roles"], ["manager", "shop"])
        self.assertEqual(group["job_count"], 1)
        self.assertEqual(group["total"], "900.00")
        self.assertEqual(len(group["lines"]), 2)

        fake = FakeB2C()
        result = self.execute(payout_ids=group["lines"] and [line["payout_id"] for line in group["lines"]], client=fake, token="both-tok")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0]["amount"], 900)
        outcomes = result["outcomes"]
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["status"], "processing")
        self.assertEqual(len(outcomes[0]["run_ids"]), 1)
        run = PayoutRun.objects.get(pk=outcomes[0]["run_id"])
        self.assertEqual(run.recipient, both)
        self.assertEqual(set(run.recipient_role_snapshot.split(",")), {"manager", "shop"})
        self.assertEqual(run.total_amount, Decimal("900.00"))

    def test_unprepared_completed_job_is_previewed_and_can_be_prepared_on_execute(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="unprep")
        preview = payout_run_services.build_payout_run_preview()
        unprepared = [row for row in preview["unprepared_jobs"] if row["job_id"] == job.id]
        self.assertEqual(len(unprepared), 1)
        self.assertTrue(unprepared[0]["needs_preparing"])
        self.assertEqual({payee["role"] for payee in unprepared[0]["payees"]}, {"manager", "shop"})

        fake = FakeB2C()
        result = self.execute(job_ids=[job.id], client=fake, token="prepare-tok")
        self.assertFalse(result["replayed"])
        self.assertEqual(P.objects.filter(managed_job=job).count(), 2)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual({outcome["status"] for outcome in result["outcomes"]}, {"processing"})


@ON
class PayoutRunExecuteTests(PayoutRunBase):
    def test_execute_sends_exactly_one_b2c_per_group_and_replay_sends_none(self):
        job1 = self.make_job(manager=self.manager1, printer=self.printer1, tag="e1")
        job2 = self.make_job(manager=self.manager2, printer=self.printer1, tag="e2")
        rows = self.prepare(job1) + self.prepare(job2)
        fake = FakeB2C()
        first = self.execute(payout_ids=[row.id for row in rows], client=fake, token="same-token")
        self.assertFalse(first["replayed"])
        # 2 managers + 1 printer (3 jobs' shop payouts? job1+job2 -> printer1 one group) => 3 groups
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(len(first["outcomes"]), 3)
        self.assertEqual({outcome["status"] for outcome in first["outcomes"]}, {"processing"})
        run_ids = {outcome["run_id"] for outcome in first["outcomes"]}
        self.assertEqual(PayoutRun.objects.count(), 3)

        replay = self.execute(payout_ids=[row.id for row in rows], client=fake, token="same-token")
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual({outcome["run_id"] for outcome in replay["outcomes"]}, run_ids)
        self.assertEqual(PayoutRun.objects.count(), 3)
        self.assertEqual(P.objects.filter(status=P.STATUS_PROCESSING).count(), 4)

    def test_execute_pays_unverified_but_valid_numbers(self):
        """The payout run must not wait for phone verification (default policy)."""
        UserProfile.objects.filter(user=self.manager1).update(phone_verified_at=None)
        UserProfile.objects.filter(user=self.printer1).update(phone_verified_at=None)
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="uv1")
        rows = self.prepare(job)
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id for row in rows], client=fake, token="uv-token")
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual({outcome["status"] for outcome in result["outcomes"]}, {"processing"})
        self.assertEqual(
            sorted(call["msisdn"] for call in fake.calls),
            ["254711000001", "254711000011"],
        )
        self.assertEqual(P.objects.filter(status=P.STATUS_PROCESSING).count(), 2)

    def test_validation_blocks_only_its_group_and_other_groups_proceed(self):
        good_manager_job = self.make_job(manager=self.manager1, printer=self.printer2, tag="v1")
        disputed_job = self.make_job(manager=self.manager1, printer=self.printer2, tag="v2")
        disputed_job.dispute_open = True
        disputed_job.exception_status = ManagedJobExceptionStatus.DISPUTE_OPEN
        disputed_job.save(update_fields=["dispute_open", "exception_status", "updated_at"])
        other_job = self.make_job(manager=self.manager2, printer=self.printer2, tag="v3")
        rows = self.prepare(good_manager_job) + self.prepare(disputed_job) + self.prepare(other_job)
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id for row in rows], client=fake, token="val-tok")
        by_recipient = {outcome["recipient_id"]: outcome for outcome in result["outcomes"]}
        self.assertEqual(by_recipient[self.manager1.id]["status"], "rejected")
        self.assertIn("dispute_open", {b["code"] for b in by_recipient[self.manager1.id]["blockers"]})
        self.assertIsNone(by_recipient[self.manager1.id]["run_id"])
        self.assertEqual(by_recipient[self.manager2.id]["status"], "processing")
        # The printer's group contains the disputed job's shop payout too, so
        # the whole recipient group is blocked and nothing is sent for it.
        self.assertEqual(by_recipient[self.printer2.id]["status"], "rejected")
        self.assertIn("dispute_open", {b["code"] for b in by_recipient[self.printer2.id]["blockers"]})
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual({call["msisdn"] for call in fake.calls}, {"254711000002"})
        manager_rows = P.objects.filter(managed_job__in=[good_manager_job, disputed_job], recipient_role="manager")
        self.assertEqual(set(manager_rows.values_list("status", flat=True)), {P.STATUS_PENDING})
        self.assertEqual(PayoutRun.objects.count(), 1)

    def test_validation_rejects_disputed_uncompleted_no_phone_and_in_flight(self):
        cases = []

        disputed = self.make_job(manager=self.manager1, printer=self.printer2, tag="d1")
        disputed.dispute_open = True
        disputed.exception_status = ManagedJobExceptionStatus.DISPUTE_OPEN
        disputed.save(update_fields=["dispute_open", "exception_status", "updated_at"])
        cases.append(("dispute_open", disputed, self.prepare(disputed)))

        uncompleted = self.make_job(
            manager=self.manager2, printer=self.printer2, status=ManagedJobStatus.IN_PRODUCTION, tag="d2"
        )
        # prepare_job_payouts still creates rows with waiting_reason on a non-completed job.
        auto_payouts.prepare_job_payouts(uncompleted.id)
        cases.append(("job_not_completed", uncompleted, list(P.objects.filter(managed_job=uncompleted))))

        nophone_mgr = User.objects.create_user(
            email="pr-nophone@example.com", password="x", role=User.Role.PARTNER,
            partner_profile_enabled=True, name="No Phone",
        )
        nophone = self.make_job(manager=nophone_mgr, printer=self.printer2, tag="d3")
        # No number at all: unverified-but-valid numbers are payable while
        # PAYOUT_REQUIRE_VERIFIED_PHONE is off, so this case removes the phone.
        cases.append(("recipient_phone_missing", nophone, self.prepare(nophone)))

        inflight = self.make_job(manager=self.manager3, printer=self.printer2, tag="d4")
        inflight_rows = self.prepare(inflight)
        P.objects.filter(pk=inflight_rows[0].pk).update(status=P.STATUS_PROCESSING)
        cases.append(("payout_processing", inflight, inflight_rows))

        for expected_code, job, rows in cases:
            with self.subTest(code=expected_code):
                before = P.objects.get(pk=rows[0].pk).status
                before_run = P.objects.get(pk=rows[0].pk).payout_run_id
                fake = FakeB2C()
                result = self.execute(
                    payout_ids=[rows[0].id],
                    client=fake,
                    token=f"reject-{expected_code}-{job.id}",
                )
                self.assertEqual(fake.calls, [])
                self.assertEqual(result["outcomes"][0]["status"], "rejected")
                codes = {item["code"] for item in result["outcomes"][0]["blockers"]}
                self.assertIn(expected_code, codes)
                after = P.objects.get(pk=rows[0].pk)
                self.assertEqual(after.status, before)
                self.assertEqual(after.payout_run_id, before_run)

    def test_cap_split_into_fewest_batches_under_per_txn_cap(self):
        jobs = [
            self.make_job(
                manager=None, printer=self.printer1, shop_payout=Decimal("400.00"),
                manager_payout=Decimal("0.00"), printy_fee=Decimal("100.00"), tag=f"cap{i}",
            )
            for i in range(3)
        ]
        rows = []
        for job in jobs:
            rows.extend(self.prepare(job))
        self.assertEqual(len(rows), 3)
        fake = FakeB2C()
        with override_settings(AUTO_PAYOUT_MAX_AMOUNT=1000, AUTO_PAYOUT_DAILY_CAP=200000):
            result = self.execute(payout_ids=[row.id for row in rows], client=fake, token="cap-tok")
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(sorted(call["amount"] for call in fake.calls), [400, 800])
        self.assertEqual(result["outcomes"][0]["status"], "processing")
        self.assertEqual(len(result["outcomes"][0]["run_ids"]), 2)
        self.assertEqual(PayoutRun.objects.count(), 2)
        self.assertEqual(sorted(PayoutRun.objects.values_list("total_amount", flat=True)),
                         [Decimal("400.00"), Decimal("800.00")])

    def test_daily_cap_includes_batches(self):
        job1 = self.make_job(
            manager=None, printer=self.printer1, shop_payout=Decimal("600.00"),
            manager_payout=Decimal("0.00"), printy_fee=Decimal("100.00"), tag="daily1",
        )
        job2 = self.make_job(
            manager=None, printer=self.printer1, shop_payout=Decimal("600.00"),
            manager_payout=Decimal("0.00"), printy_fee=Decimal("100.00"), tag="daily2",
        )
        row1 = self.prepare(job1)[0]
        row2 = self.prepare(job2)[0]
        with override_settings(AUTO_PAYOUT_MAX_AMOUNT=1000, AUTO_PAYOUT_DAILY_CAP=1000):
            fake = FakeB2C()
            first = self.execute(payout_ids=[row1.id], client=fake, token="daily-a")
            self.assertEqual(first["outcomes"][0]["status"], "processing")
            self.assertEqual(len(fake.calls), 1)
            second = self.execute(payout_ids=[row2.id], client=fake, token="daily-b")
            self.assertEqual(second["outcomes"][0]["status"], "rejected")
            self.assertIn("daily_cap_reached", {b["code"] for b in second["outcomes"][0]["blockers"]})
            self.assertEqual(len(fake.calls), 1)

    def test_minimum_threshold_rolls_over(self):
        job = self.make_job(
            manager=None, printer=self.printer1, shop_payout=Decimal("400.00"),
            manager_payout=Decimal("0.00"), printy_fee=Decimal("50.00"), tag="min",
        )
        row = self.prepare(job)[0]
        with override_settings(PAYOUT_RUN_MIN_AMOUNT_KES=1000):
            preview = payout_run_services.build_payout_run_preview()
            group = next(g for g in preview["groups"] if g["recipient_id"] == self.printer1.id)
            self.assertFalse(group["executable"])
            self.assertIn("below_minimum", {b["code"] for b in group["blockers"]})
            self.assertIn("rolls over to next run", group["blockers"][0]["detail"])
            fake = FakeB2C()
            result = self.execute(payout_ids=[row.id], client=fake, token="min-tok")
            self.assertEqual(fake.calls, [])
            self.assertEqual(result["outcomes"][0]["status"], "rejected")
            self.assertIn("below_minimum", {b["code"] for b in result["outcomes"][0]["blockers"]})


@ON
class PayoutRunCallbackTests(PayoutRunBase):
    def _execute_two_payout_groups(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="cb1")
        rows = self.prepare(job)
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id for row in rows], client=fake, token="cb-tok")
        runs = list(PayoutRun.objects.order_by("id"))
        self.assertEqual(len(runs), 2)
        return job, rows, runs

    def test_success_callback_releases_run_and_all_rows_and_notifies(self):
        job, rows, runs = self._execute_two_payout_groups()
        manager_run = next(run for run in runs if run.recipient_id == self.manager1.id)
        shop_run = next(run for run in runs if run.recipient_id == self.printer1.id)

        self.assertEqual(auto_payouts.process_b2c_callback(run_result_body(manager_run, receipt="MRCPT1")), "released")
        manager_run.refresh_from_db()
        self.assertEqual(manager_run.status, PayoutRun.STATUS_RELEASED)
        self.assertEqual(manager_run.receipt, "MRCPT1")
        self.assertIsNotNone(manager_run.completed_at)
        manager_row = P.objects.get(managed_job=job, recipient_role="manager")
        self.assertEqual(manager_row.status, P.STATUS_RELEASED)
        self.assertEqual(manager_row.b2c_transaction_id, "MRCPT1")
        self.assertEqual(manager_row.payout_run_id, manager_run.id)
        # The job is NOT released while the shop row is still unpaid.
        job.refresh_from_db()
        self.assertEqual(job.payment_status, ManagedJobPaymentStatus.CONFIRMED)
        self.assertTrue(
            Notification.objects.filter(
                user=self.manager1, message__icontains="Payout of KSh"
            ).exists()
        )

        self.assertEqual(auto_payouts.process_b2c_callback(run_result_body(shop_run, receipt="SRCPT1")), "released")
        shop_row = P.objects.get(managed_job=job, recipient_role="shop")
        self.assertEqual(shop_row.status, P.STATUS_RELEASED)
        self.assertEqual(shop_row.b2c_transaction_id, "SRCPT1")
        job.refresh_from_db()
        self.assertEqual(job.payment_status, ManagedJobPaymentStatus.RELEASED)
        self.assertTrue(
            Notification.objects.filter(
                user=self.printer1, message__icontains="Payout of KSh"
            ).exists()
        )
        # Rendered notification is role-safe and contains only this recipient's amount.
        note = Notification.objects.filter(user=self.manager1, template_key="payout_run_released").first()
        from notifications.rendering import render_notification

        rendered = render_notification(note, user=self.manager1)
        self.assertIn("Payout of KSh", rendered["body"][0]["text"])
        self.assertNotIn("printer", str(rendered).lower())
        self.assertNotIn("pr-buyer", str(rendered).lower())

    def test_wrong_amount_or_conversation_id_goes_to_needs_review(self):
        job1, rows1, runs1 = self._execute_two_payout_groups()
        run1 = runs1[0]
        self.assertEqual(
            auto_payouts.process_b2c_callback(run_result_body(run1, amount=run1.total_amount + Decimal("1.00"))),
            "needs_review",
        )
        run1.refresh_from_db()
        self.assertEqual(run1.status, PayoutRun.STATUS_NEEDS_REVIEW)
        self.assertFalse(P.objects.filter(payout_run=run1, status=P.STATUS_RELEASED).exists())

        # Fresh job/run for wrong ConversationID.
        job2 = self.make_job(manager=self.manager2, printer=self.printer2, tag="cb2")
        rows2 = self.prepare(job2)
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id for row in rows2], client=fake, token="cb-tok-2")
        run2 = PayoutRun.objects.get(pk=result["outcomes"][0]["run_id"])
        body = run_result_body(run2, conversation_id="WRONG_CONV")
        outcome = auto_payouts.process_b2c_callback(body)
        self.assertEqual(outcome, "needs_review")
        run2.refresh_from_db()
        self.assertEqual(run2.status, PayoutRun.STATUS_NEEDS_REVIEW)
        self.assertFalse(P.objects.filter(payout_run=run2, status=P.STATUS_RELEASED).exists())

    def test_failure_is_retryable_and_never_double_pays(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="fail1")
        rows = self.prepare(job)
        shop_row = next(row for row in rows if row.recipient_role == "shop")
        failing = FakeB2C(behaviour=B2CNotSent("definite rejection"))
        result = self.execute(payout_ids=[shop_row.id], client=failing, token="fail-tok")
        self.assertEqual(result["outcomes"][0]["status"], "failed")
        run = PayoutRun.objects.get(pk=result["outcomes"][0]["run_id"])
        self.assertEqual(run.status, PayoutRun.STATUS_FAILED)
        shop_row.refresh_from_db()
        self.assertEqual(shop_row.status, P.STATUS_FAILED)
        self.assertIsNone(shop_row.payout_run_id)
        self.assertEqual(shop_row.released_at, None)

        # Retry with a new token succeeds; the old run cannot double-pay.
        retry_fake = FakeB2C()
        retry = self.execute(payout_ids=[shop_row.id], client=retry_fake, token="fail-tok-retry")
        self.assertEqual(len(retry_fake.calls), 1)
        self.assertEqual(retry["outcomes"][0]["status"], "processing")
        new_run = PayoutRun.objects.get(pk=retry["outcomes"][0]["run_id"])
        self.assertNotEqual(new_run.id, run.id)
        self.assertEqual(auto_payouts.process_b2c_callback(run_result_body(new_run, receipt="NEWRCPT")), "released")
        shop_row.refresh_from_db()
        self.assertEqual(shop_row.status, P.STATUS_RELEASED)
        self.assertEqual(shop_row.b2c_transaction_id, "NEWRCPT")

        # Ambiguous outcome goes straight to needs_review and is not sent again.
        job2 = self.make_job(manager=self.manager2, printer=self.printer2, tag="amb1")
        row2 = next(r for r in self.prepare(job2) if r.recipient_role == "shop")
        ambiguous_fake = FakeB2C(behaviour=B2CAmbiguous("read timeout"))
        amb = self.execute(payout_ids=[row2.id], client=ambiguous_fake, token="amb-tok")
        self.assertEqual(amb["outcomes"][0]["status"], "needs_review")
        row2.refresh_from_db()
        self.assertEqual(row2.status, P.STATUS_NEEDS_REVIEW)
        self.assertIsNone(row2.payout_run_id)

    def test_job_payment_status_released_only_when_both_rows_released(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="roll")
        rows = self.prepare(job)
        manager_row = next(row for row in rows if row.recipient_role == "manager")
        shop_row = next(row for row in rows if row.recipient_role == "shop")
        # Release only manager manually (external). Job stays confirmed.
        payout_run_services.mark_paid_externally([manager_row.id], "EXT-MGR-1", self.admin)
        job.refresh_from_db()
        self.assertEqual(job.payment_status, ManagedJobPaymentStatus.CONFIRMED)
        payout_run_services.mark_paid_externally([shop_row.id], "EXT-SHOP-1", self.admin)
        job.refresh_from_db()
        self.assertEqual(job.payment_status, ManagedJobPaymentStatus.RELEASED)

    def test_notification_failure_never_affects_released_run(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="notif-fail")
        row = next(r for r in self.prepare(job) if r.recipient_role == "shop")
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id], client=fake, token="notif-fail-tok")
        run = PayoutRun.objects.get(pk=result["outcomes"][0]["run_id"])
        with mock.patch("jobs.payout_run_services.notify", side_effect=RuntimeError("notify blew up")):
            outcome = auto_payouts.process_b2c_callback(run_result_body(run, receipt="NOTIFRCPT"))
        self.assertEqual(outcome, "released")
        run.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.STATUS_RELEASED)
        self.assertEqual(row.status, P.STATUS_RELEASED)
        self.assertEqual(row.b2c_transaction_id, "NOTIFRCPT")

    def test_callback_timeout_moves_run_and_rows_to_needs_review(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="to1")
        row = next(r for r in self.prepare(job) if r.recipient_role == "shop")
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id], client=fake, token="timeout-tok")
        run = PayoutRun.objects.get(pk=result["outcomes"][0]["run_id"])
        outcome = auto_payouts.process_b2c_callback({"Result": {"OriginatorConversationID": run.idempotency_key}}, kind="timeout")
        self.assertEqual(outcome, "needs_review")
        run.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.STATUS_NEEDS_REVIEW)
        self.assertEqual(row.status, P.STATUS_NEEDS_REVIEW)
        self.assertIsNone(row.payout_run_id)


@ON
class PayoutRunEndpointsAndExternalTests(PayoutRunBase):
    def test_mark_paid_externally_requires_reference_audits_and_never_calls_b2c(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="ext1")
        rows = self.prepare(job)
        payout_ids = [row.id for row in rows]
        api = self.as_admin()
        no_ref = api.post(
            "/api/admin/payout-run/mark-paid-externally/",
            {"payout_ids": payout_ids, "reference": ""},
            format="json",
        )
        self.assertEqual(no_ref.status_code, 400)
        self.assertEqual(no_ref.json()["code"], "reference_required")

        with mock.patch(
            "jobs.payout_run_services.get_b2c_client",
            side_effect=AssertionError("B2C must not be called"),
        ):
            response = api.post(
                "/api/admin/payout-run/mark-paid-externally/",
                {"payout_ids": payout_ids, "reference": "BANK-REF-77"},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["marked"], 2)
        for row in P.objects.filter(managed_job=job):
            self.assertEqual(row.status, P.STATUS_RELEASED)
            self.assertEqual(row.transfer_reference, "BANK-REF-77")
            self.assertEqual(row.disbursement_mode, P.DISBURSEMENT_MANUAL)
        job.refresh_from_db()
        self.assertEqual(job.payment_status, ManagedJobPaymentStatus.RELEASED)
        self.assertTrue(
            LogEntry.objects.filter(change_message__contains="payout_mark_paid_external").exists()
        )
        # Already released rows are rejected.
        again = api.post(
            "/api/admin/payout-run/mark-paid-externally/",
            {"payout_ids": payout_ids[:1], "reference": "BANK-REF-77"},
            format="json",
        )
        self.assertEqual(again.status_code, 400)

    def test_preview_execute_detail_endpoints_and_permissions(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="api1")
        rows = self.prepare(job)
        api = self.as_admin()
        preview = api.get("/api/admin/payout-run/")
        self.assertEqual(preview.status_code, 200, preview.content)
        body = preview.json()
        self.assertEqual(body["mode"], "sandbox")
        self.assertIsNone(body["available_balance"])
        self.assertFalse(body["fee_estimate_configured"])
        self.assertEqual(len(body["groups"]), 2)
        self.assertNotIn("estimated_fee", body["groups"][0])

        fake = FakeB2C()
        with mock.patch("jobs.payout_run_services.get_b2c_client", return_value=fake):
            executed = api.post(
                "/api/admin/payout-run/execute/",
                {
                    "payout_ids": [row.id for row in rows],
                    "job_ids": [],
                    "idempotency_token": "endpoint-tok",
                },
                format="json",
            )
        self.assertEqual(executed.status_code, 200, executed.content)
        payload = executed.json()
        self.assertEqual(len(payload["outcomes"]), 2)
        self.assertEqual(len(fake.calls), 2)
        run_id = payload["outcomes"][0]["run_id"]
        detail = api.get(f"/api/admin/payout-run/{run_id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["status"], "processing")
        self.assertTrue(detail.json()["payouts"])

        # Non-admin cannot use the payout-run endpoints.
        self.api.force_authenticate(self.manager1)
        self.assertIn(api.get("/api/admin/payout-run/").status_code, {403, 401})
        self.assertIn(
            api.post("/api/admin/payout-run/execute/", {"payout_ids": [rows[0].id]}, format="json").status_code,
            {403, 401},
        )

    def test_job_detail_includes_per_recipient_payout_fields_and_retained_by_printy(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="jd1")
        rows = self.prepare(job)
        fake = FakeB2C()
        result = self.execute(payout_ids=[row.id for row in rows], client=fake, token="jd-tok")
        detail = self.as_admin().get(f"/api/admin/jobs/{job.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        body = detail.json()
        self.assertEqual(body["retained_by_printy"], "160.00")
        payouts = body["payouts"]
        self.assertEqual(len(payouts), 2)
        for line in payouts:
            for key in ("role", "name", "amount", "status", "run_id", "receipt"):
                self.assertIn(key, line)
        self.assertEqual({line["role"] for line in payouts}, {"manager", "shop"})
        self.assertIsNotNone(payouts[0]["run_id"])

    def test_fee_estimate_only_when_configured_and_mode_from_settings(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="fee1")
        self.prepare(job)
        with override_settings(
            B2C_FEE_TABLE=[{"max_amount": 1000, "fee": 13}],
            MPESA_ENV="production",
        ):
            preview = payout_run_services.build_payout_run_preview()
        self.assertEqual(preview["mode"], "live")
        self.assertTrue(preview["fee_estimate_configured"])
        self.assertEqual(preview["estimated_fee_total"], "26.00")
        self.assertTrue(all(group["estimated_fee"] == "13.00" for group in preview["groups"]))

    def test_execute_with_job_ids_only_prepares_and_sends(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="jobonly")
        fake = FakeB2C()
        result = self.execute(job_ids=[job.id], client=fake, token="jobonly-tok")
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(P.objects.filter(managed_job=job).count(), 2)
        self.assertEqual({outcome["status"] for outcome in result["outcomes"]}, {"processing"})

    def test_custody_release_missing_shop_owner_is_a_blocker_not_a_silent_skip(self):
        job = self.make_job(manager=self.manager1, printer=self.printer1, tag="noshopowner")
        JobAssignment.objects.filter(managed_job=job).update(assigned_shop=None)
        response = self.as_admin().post(f"/api/admin/custody/{job.id}/release/", {}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        body = response.json()
        self.assertEqual(body["code"], "no_recipient")
        self.assertFalse(P.objects.filter(managed_job=job).exists())
