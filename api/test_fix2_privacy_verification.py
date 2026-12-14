"""FIX 2 — privacy entitlement before escrow + verified-manager action gates.

Covers:
* Part A: a returning client's old paid job no longer unlocks a brand-new
  unpaid quote request (or the partner client list / brief / messages /
  notifications / emails / job card / track / payment summary). The same
  request unlocks once its own linked job is paid. Origin clients stay exempt.
* Part B: unverified managers can sign in, read their desk and edit profile /
  pricing, but every money/client-facing write returns the exact
  ``403 {"code":"manager_not_verified","detail":"Your account is pending verification."}``
  response. Admin approval unlocks immediately. No assignment path selects an
  unverified manager.
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import User, UserProfile
from accounts.services.client_visibility import manager_can_see_client_identity
from accounts.services.manager_recommendation import auto_assign_manager
from jobs.choices import (
    JobAssignmentStatus,
    JobFileStatus,
    JobFileType,
    JobFileVisibility,
    ManagedJobAssignmentStatus,
    ManagedJobPaymentStatus,
    ManagedJobStatus,
)
from jobs.job_codes import job_code
from jobs.messaging import create_job_message
from jobs.models import JobEvent, JobFile, ManagedJob
from jobs.timing_services import record_job_event
from notifications.models import Notification
from notifications.rendering import render_notification
from notifications.services import notify
from payments.models import Payment
from payments.payment_actor_serializers import PaymentBrokerSerializer
from pricing.models import PlatformFeePolicy
from pricing.services.platform_fee_policy import create_quote_financial_split
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.messaging import _default_subject, create_quote_message
from quotes.models import ProductionOption, Quote, QuoteRequest, QuoteRequestMessage
from quotes.request_brief import build_quote_request_brief
from quotes.services_workflow import resolve_assigned_manager
from shops.models import Shop

PENDING_JSON = '{"code":"manager_not_verified","detail":"Your account is pending verification."}'

FIRST = "Zawadi"
SURNAME = "Mwangi"
FULL_NAME = "Zawadi Mwangi"
EMAIL = "zawadi.mwangi@example.test"
PHONE = "+254722123456"
PHONE_DIGITS = "254722123456"

FRESH_FIRST = "Baraka"
FRESH_FULL = "Baraka Otieno"
FRESH_EMAIL = "baraka.otieno@example.test"
FRESH_PHONE = "+254733987654"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PrivacyEntitlementFixTests(TestCase):
    def setUp(self):
        cache.clear()
        self.api = APIClient()
        self.manager = self._manager("fix2-privacy-manager@example.test", "Privacy Manager")
        self.other_manager = self._manager("fix2-other-manager@example.test", "Other Manager")
        self.admin = User.objects.create_superuser(
            email="fix2-privacy-admin@example.test", password="pass"
        )
        self.printer = User.objects.create_user(
            email="fix2-printer@example.test", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.printer, name="Fix2 Press", slug="fix2-press", is_active=True
        )
        self.client = self._client(EMAIL, FULL_NAME, PHONE)
        self.fresh_client = self._client(FRESH_EMAIL, FRESH_FULL, FRESH_PHONE)
        self.origin_client = self._client(
            "origin.fix2@example.test", "Olive Origin", "+254744555666"
        )
        origin_profile, _ = UserProfile.objects.get_or_create(user=self.origin_client)
        origin_profile.origin_manager = self.manager
        origin_profile.save(update_fields=["origin_manager", "updated_at"])
        self.api.force_authenticate(user=None)

    def tearDown(self):
        cache.clear()

    def _manager(self, email, name):
        user = User.objects.create_user(
            email=email,
            password="pass",
            role=User.Role.PARTNER,
            name=name,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.manager_verified = True
        profile.broker_profile_active = True
        profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        return user

    def _client(self, email, name, phone):
        user = User.objects.create_user(
            email=email, password="pass", role=User.Role.CLIENT, name=name
        )
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.phone = phone
        profile.phone_normalized = phone.lstrip("+")
        profile.save(update_fields=["phone", "phone_normalized", "updated_at"])
        return user

    def _as(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _scenario(self, *, client, name, email, phone, manager=None):
        manager = manager or self.manager
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=manager,
            assigned_manager=manager,
            on_behalf_of=client,
            customer_name=name,
            customer_email=email,
            customer_phone=phone,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={
                "quote_source": "partner_quote_builder",
                "pending_client": {"name": name, "phone": phone, "email": email},
            },
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1500.00"),
            sent_at=timezone.now(),
        )
        job = ManagedJob.objects.create(
            title="Business cards",
            source_quote_request=quote_request,
            source_quote=quote,
            client=client,
            broker=manager,
            assigned_shop=self.shop,
            created_by=client,
            status=ManagedJobStatus.AWAITING_PAYMENT,
            payment_status=ManagedJobPaymentStatus.PENDING,
            client_total=Decimal("1500.00"),
        )
        return quote_request, quote, job

    def _decorate_job(self, job, client):
        record_job_event(
            managed_job=job,
            stage="quote_accepted",
            event=JobEvent.STAGE_STARTED,
            actor=client,
            actor_role="buyer",
            source=JobEvent.SOURCE_BUYER,
            metadata={"reason": "quote_accepted"},
        )
        JobFile.objects.create(
            managed_job=job,
            file_type=JobFileType.ARTWORK,
            visibility=JobFileVisibility.CLIENT,
            status=JobFileStatus.UPLOADED,
            original_filename=f"{FULL_NAME}-artwork.pdf",
            uploaded_by=client,
        )
        create_job_message(
            job=job,
            user=client,
            body="Please print these cards.",
            stage_key="quote_accepted",
        )

    def _assert_no_client_secrets(self, blob):
        lowered = str(blob).lower()
        for secret in (SURNAME, EMAIL, PHONE, PHONE_DIGITS):
            self.assertNotIn(secret.lower(), lowered)

    def test_returning_client_with_past_paid_job_stays_masked_on_new_unpaid_request(self):
        old_qr, _old_quote, old_job = self._scenario(
            client=self.client, name=FULL_NAME, email=EMAIL, phone=PHONE
        )
        old_job.payment_status = ManagedJobPaymentStatus.CONFIRMED
        old_job.save(update_fields=["payment_status", "updated_at"])
        new_qr, _new_quote, new_job = self._scenario(
            client=self.client, name=FULL_NAME, email=EMAIL, phone=PHONE
        )
        self._decorate_job(new_job, self.client)

        # Old request is entitled; the brand-new request is not.
        self.assertTrue(
            manager_can_see_client_identity(
                self.manager, client_user=self.client, quote_request=old_qr
            )
        )
        self.assertFalse(
            manager_can_see_client_identity(
                self.manager, client_user=self.client, quote_request=new_qr
            )
        )

        api = self._as(self.manager)

        # Dashboard quote detail + list.
        detail = api.get(f"/api/dashboard/partner/quotes/{new_qr.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["client_name"], FIRST)
        self.assertEqual(payload["client_email"], "")
        self.assertEqual(payload["client_phone"], "")
        self._assert_no_client_secrets(detail.content.decode())

        listing = api.get("/api/dashboard/partner/quotes/")
        self.assertEqual(listing.status_code, 200, listing.content)
        new_row = next(r for r in listing.json()["results"] if r["id"] == new_qr.id)
        self.assertEqual(new_row["customer_name"], FIRST)
        self._assert_no_client_secrets(json.dumps(new_row, default=str))

        # Workflow quote list.
        workflow_list = api.get("/api/workflow/quote-requests/")
        self.assertEqual(workflow_list.status_code, 200, workflow_list.content)
        wf_row = next(r for r in workflow_list.json() if r["id"] == new_qr.id)
        self.assertEqual(wf_row["customer_name"], FIRST)
        self.assertEqual(wf_row["customer_email"], "")
        self.assertEqual(wf_row["customer_phone"], "")
        self._assert_no_client_secrets(json.dumps(wf_row, default=str))

        # Partner home + legacy partner quotes.
        home = api.get("/api/dashboard/partner-home/")
        self.assertEqual(home.status_code, 200, home.content)
        home_job = next(r for r in home.json()["recent_jobs"] if r["id"] == new_job.id)
        self.assertEqual(home_job["client_name"], FIRST)
        self._assert_no_client_secrets(json.dumps(home_job, default=str))
        home_qr = next(r for r in home.json()["quote_requests"] if r["id"] == new_qr.id)
        self.assertEqual(home_qr["customer_name"], FIRST)
        self._assert_no_client_secrets(json.dumps(home_qr, default=str))

        legacy = api.get("/api/partner/quotes/")
        self.assertEqual(legacy.status_code, 200, legacy.content)
        legacy_row = next(r for r in legacy.json() if r["quote_request_id"] == new_qr.id)
        self.assertEqual(legacy_row["client_name"], FIRST)
        self._assert_no_client_secrets(json.dumps(legacy_row, default=str))

        # Request brief.
        brief = build_quote_request_brief(
            new_qr, include_buyer_contact=True, viewer_role="manager"
        )
        self.assertEqual(brief["buyer"]["name"], FIRST)
        self.assertEqual(brief["buyer"]["email"], "")
        self.assertEqual(brief["buyer"]["phone"], "")
        self._assert_no_client_secrets(json.dumps(brief, default=str))

        # Manager messaging payload + email subject/body.
        subject = _default_subject(
            quote_request=new_qr,
            message_type=QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED,
            recipient_role=QuoteRequestMessage.RecipientRole.MANAGER,
            recipient=self.manager,
        )
        self.assertEqual(subject, f"New quote request from {FIRST}")
        message = create_quote_message(
            quote_request=new_qr,
            sender=None,
            recipient=self.manager,
            recipient_role=QuoteRequestMessage.RecipientRole.MANAGER,
            message_type=QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED,
            send_email_copy=False,
        )
        self._assert_no_client_secrets(f"{message.subject or ''} {message.body or ''}")

        # Notification copy.
        notification = notify(
            recipient=self.manager,
            notification_type=Notification.QUOTE_REQUEST_SUBMITTED,
            message="New quote request.",
            object_type="quote_request",
            object_id=new_qr.id,
            actor=self.client,
            params={"client_name": FULL_NAME},
            dedupe=False,
        )
        rendered = render_notification(notification, user=self.manager)
        self._assert_no_client_secrets(json.dumps(rendered, default=str))
        self.assertIn(FIRST, json.dumps(rendered, default=str))

        # Job list/detail, job card thread/file names, job messages, track.
        job_list = api.get("/api/dashboard/partner/jobs/")
        self.assertEqual(job_list.status_code, 200, job_list.content)
        job_row = next(r for r in job_list.json()["results"] if r["id"] == new_job.id)
        self.assertEqual(job_row["client_name"], FIRST)
        self._assert_no_client_secrets(json.dumps(job_row, default=str))

        job_detail = api.get(f"/api/dashboard/partner/jobs/{new_job.id}/")
        self.assertEqual(job_detail.status_code, 200, job_detail.content)
        self.assertEqual(job_detail.json()["job"]["client_name"], FIRST)
        self._assert_no_client_secrets(job_detail.content.decode())

        card = api.get(
            f"/api/managed-jobs/{new_job.id}/card/",
            HTTP_X_PRINTY_ACTIVE_ROLE="partner",
        )
        self.assertEqual(card.status_code, 200, card.content)
        item = card.json()["jobs"][0]
        self.assertEqual(item["client"]["name"], FIRST)
        actor_names = {
            row["actor"]["name"]
            for row in item["thread"]
            if row["actor"]["role"] == "buyer"
        }
        self.assertEqual(actor_names, {FIRST})
        file_bodies = {
            row["body"] for row in item["thread"] if row["type"] in {"artwork", "file"}
        }
        self.assertEqual(file_bodies, {"Artwork file"})
        self._assert_no_client_secrets(card.content.decode())

        messages = api.get(f"/api/managed-jobs/{new_job.id}/messages/")
        self.assertEqual(messages.status_code, 200, messages.content)
        senders = {
            message["sender_name"]
            for stage in messages.json()["stages"]
            for message in stage["messages"]
            if message["sender_role"] == "client"
        }
        self.assertEqual(senders, {FIRST})
        self._assert_no_client_secrets(messages.content.decode())

        track = api.get(f"/api/track/{job_code(new_job)}/")
        self.assertEqual(track.status_code, 200, track.content)
        self.assertEqual(track.json()["client_name"], FIRST)
        self._assert_no_client_secrets(track.content.decode())

        # Payment payer summary.
        payment = Payment.objects.create(
            quote=_new_quote,
            managed_job=new_job,
            payer=self.client,
            amount=Decimal("1500.00"),
            status=Payment.STATUS_PENDING,
        )
        payment_payload = PaymentBrokerSerializer(payment).data
        self.assertEqual(payment_payload["payer_summary"]["name"], FIRST)
        self.assertEqual(payment_payload["payer_summary"]["email"], "")
        self._assert_no_client_secrets(json.dumps(payment_payload, default=str))

        # Partner clients list follows the same visibility rule.
        clients = api.get("/api/dashboard/partner/clients/")
        self.assertEqual(clients.status_code, 200, clients.content)
        client_row = next(
            r for r in clients.json()["results"] if r.get("client_id") == self.client.id
        )
        self.assertEqual(client_row["name"], FIRST, clients.content)
        self.assertEqual(client_row["email"], "")
        self.assertEqual(client_row["phone"], "")
        self._assert_no_client_secrets(clients.content.decode())

        # Same request after its own linked job is paid into escrow -> revealed.
        new_job.payment_status = ManagedJobPaymentStatus.CONFIRMED
        new_job.save(update_fields=["payment_status", "updated_at"])
        self.assertTrue(
            manager_can_see_client_identity(
                self.manager, client_user=self.client, quote_request=new_qr
            )
        )
        paid_detail = api.get(f"/api/dashboard/partner/quotes/{new_qr.id}/")
        self.assertEqual(paid_detail.status_code, 200, paid_detail.content)
        paid_payload = paid_detail.json()["quote"]
        self.assertEqual(paid_payload["client_name"], FULL_NAME)
        self.assertEqual(paid_payload["client_email"], EMAIL)
        self.assertEqual(paid_payload["client_phone"], PHONE)

        # The manager brief stays default-deny (it has no viewer object to
        # evaluate escrow/origin against), so it remains first-name only.
        paid_brief = build_quote_request_brief(
            new_qr, include_buyer_contact=True, viewer_role="manager"
        )
        self.assertEqual(paid_brief["buyer"]["name"], FIRST)
        self.assertEqual(paid_brief["buyer"]["email"], "")
        self.assertEqual(paid_brief["buyer"]["phone"], "")

        paid_clients = api.get("/api/dashboard/partner/clients/")
        self.assertEqual(paid_clients.status_code, 200, paid_clients.content)
        paid_row = next(
            r for r in paid_clients.json()["results"] if r.get("client_id") == self.client.id
        )
        self.assertEqual(paid_row["name"], FULL_NAME)
        self.assertEqual(paid_row["email"], EMAIL)

        payment.refresh_from_db()
        payment.status = Payment.STATUS_PAID
        payment.save(update_fields=["status", "updated_at"])
        paid_payment = PaymentBrokerSerializer(payment).data
        self.assertEqual(paid_payment["payer_summary"]["name"], FULL_NAME)
        self.assertEqual(paid_payment["payer_summary"]["email"], EMAIL)

    def test_fresh_pair_is_masked_everywhere(self):
        fresh_qr, _quote, fresh_job = self._scenario(
            client=self.fresh_client,
            name=FRESH_FULL,
            email=FRESH_EMAIL,
            phone=FRESH_PHONE,
        )
        self.assertFalse(
            manager_can_see_client_identity(
                self.manager, client_user=self.fresh_client, quote_request=fresh_qr
            )
        )
        self.assertFalse(
            manager_can_see_client_identity(
                self.manager, client_user=self.fresh_client, job=fresh_job
            )
        )
        api = self._as(self.manager)
        detail = api.get(f"/api/dashboard/partner/quotes/{fresh_qr.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["client_name"], FRESH_FIRST)
        self.assertEqual(payload["client_email"], "")
        self.assertEqual(payload["client_phone"], "")
        for secret in (FRESH_FULL.split()[1], FRESH_EMAIL, FRESH_PHONE):
            self.assertNotIn(secret.lower(), detail.content.decode().lower())

        clients = api.get("/api/dashboard/partner/clients/")
        row = next(
            r for r in clients.json()["results"] if r.get("client_id") == self.fresh_client.id
        )
        self.assertEqual(row["name"], FRESH_FIRST)
        self.assertEqual(row["email"], "")
        self.assertEqual(row["phone"], "")

    def test_origin_client_exception_still_applies_before_payment(self):
        origin_qr, _quote, origin_job = self._scenario(
            client=self.origin_client,
            name="Olive Origin",
            email="origin.fix2@example.test",
            phone="+254744555666",
        )
        self.assertEqual(origin_job.payment_status, ManagedJobPaymentStatus.PENDING)
        detail = self._as(self.manager).get(f"/api/dashboard/partner/quotes/{origin_qr.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["client_name"], "Olive Origin")
        self.assertEqual(payload["client_email"], "origin.fix2@example.test")
        self.assertEqual(payload["client_phone"], "+254744555666")

    def test_paid_job_with_another_broker_does_not_unlock_this_manager(self):
        quote_request, _quote, job = self._scenario(
            client=self.client,
            name=FULL_NAME,
            email=EMAIL,
            phone=PHONE,
            manager=self.other_manager,
        )
        job.payment_status = ManagedJobPaymentStatus.CONFIRMED
        job.save(update_fields=["payment_status", "updated_at"])
        self.assertFalse(
            manager_can_see_client_identity(
                self.manager, client_user=self.client, job=job
            )
        )
        self.assertFalse(
            manager_can_see_client_identity(
                self.manager, client_user=self.client, quote_request=quote_request
            )
        )


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class VerifiedManagerGateTests(TestCase):
    def setUp(self):
        cache.clear()
        self.api = APIClient()
        self.unverified = self._manager("fix2-unverified@example.test", "Pending Manager", verified=False)
        self.verified = self._manager("fix2-verified@example.test", "Verified Manager", verified=True)
        self.admin = User.objects.create_superuser(
            email="fix2-admin@example.test", password="pass", name="Fix2 Admin"
        )
        self.client_user = User.objects.create_user(
            email="fix2-client@example.test",
            password="pass",
            role=User.Role.CLIENT,
            name="Fix2 Client",
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.client_user)
        profile.phone = "+254711000111"
        profile.phone_normalized = "254711000111"
        profile.save(update_fields=["phone", "phone_normalized", "updated_at"])
        self.shop_owner = User.objects.create_user(
            email="fix2-shop@example.test", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Fix2 Gate Press",
            slug="fix2-gate-press",
            is_active=True,
            is_public=True,
            city="Nairobi",
            service_area="CBD",
        )
        PlatformFeePolicy.objects.update(is_active=False)
        self.policy = PlatformFeePolicy.objects.create(
            name="Fix2 gate policy",
            is_active=True,
            printer_fee_rate=Decimal("0.0500"),
            broker_margin_fee_rate=Decimal("0.1500"),
            add_platform_fee_on_top=False,
        )
        self.future = timezone.now() + timedelta(days=2)

    def tearDown(self):
        cache.clear()

    def _as(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _manager(self, email, name, *, verified):
        user = User.objects.create_user(
            email=email,
            password="pass",
            role=User.Role.PARTNER,
            name=name,
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
            partner_profile_enabled=True,
        )
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.manager_verified = verified
        profile.manager_verified_at = timezone.now() if verified else None
        profile.broker_profile_active = True
        profile.save(
            update_fields=[
                "manager_verified",
                "manager_verified_at",
                "broker_profile_active",
                "updated_at",
            ]
        )
        return user

    def _pricing_snapshot(self):
        return {
            "currency": "KES",
            "selected_shops": [
                {
                    "id": self.shop.id,
                    "slug": self.shop.slug,
                    "name": self.shop.name,
                    "price_available": True,
                    "production_cost": "650.00",
                    "preview": {
                        "quantity": 100,
                        "totals": {"subtotal": "650.00", "grand_total": "650.00"},
                        "breakdown": {"imposition": {"good_sheets": 5}},
                    },
                }
            ],
        }

    def _calculator_body(self, **overrides):
        body = {
            "shop": self.shop.id,
            "pricing_snapshot": self._pricing_snapshot(),
            "calculator_inputs_snapshot": {
                "product_type": "business_card",
                "quantity": 100,
                "finished_size": "85x55mm",
            },
            "markup_pct": "50",
            "client_name": "Gate Client",
            "client_phone": "+254 712 345 678",
            "ready_by": self.future.isoformat(),
        }
        body.update(overrides)
        return body

    def _partner_draft_body(self):
        return {
            "shop": self.shop.id,
            "title": "Gate draft",
            "client_name": "Gate Client",
            "client_phone": "254700000003",
            "client_company": "Gate Co",
            "calculator_inputs_snapshot": {
                "product_type": "business_card",
                "quantity": 100,
                "finished_size": "90x50mm",
            },
            "pricing_snapshot": self._pricing_snapshot(),
            "partner_markup": "250.00",
            "save_as_draft": True,
        }

    def _assigned_request(self, manager, *, status=QuoteStatus.SUBMITTED):
        return QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.client_user,
            assigned_manager=manager,
            on_behalf_of=self.client_user,
            customer_name="Fix2 Client",
            customer_email=self.client_user.email,
            customer_phone="+254711000111",
            status=status,
            request_snapshot={"source": "fix2_gate", "quote_source": "partner_quote_builder"},
        )

    def _draft_request(self, manager):
        return QuoteRequest.objects.create(
            created_by=manager,
            assigned_manager=manager,
            customer_name="Gate Draft",
            status=QuoteStatus.DRAFT,
        )

    def _job_fixture(self, manager):
        quote_request = self._assigned_request(manager, status=QuoteStatus.QUOTED)
        production_option = ProductionOption.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            production_cost=Decimal("1000.00"),
            created_by=manager,
            status=ProductionOption.SELECTED,
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            production_option=production_option,
            created_by=manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1500.00"),
            sent_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
            response_snapshot={
                "totals": {"grand_total": "1500.00"},
                "pricing": {"grand_total": "1500.00"},
            },
        )
        create_quote_financial_split(
            quote=quote,
            production_option=production_option,
            production_cost=Decimal("1000.00"),
            broker_client_price=Decimal("1500.00"),
            policy=self.policy,
        )
        job = ManagedJob.objects.create(
            source_quote_request=quote_request,
            source_quote=quote,
            client=self.client_user,
            broker=manager,
            assigned_shop=self.shop,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            assignment_status=ManagedJobAssignmentStatus.UNASSIGNED,
            title="Gate job",
        )
        return job, quote_request

    def _assert_pending(self, response):
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(
            response.json(),
            {
                "code": "manager_not_verified",
                "detail": "Your account is pending verification.",
            },
        )
        self.assertEqual(response.content.decode(), PENDING_JSON)

    def test_unverified_reads_and_profile_pricing_edits_stay_allowed(self):
        api = self._as(self.unverified)
        for url in (
            "/api/dashboard/partner-home/",
            "/api/dashboard/partner/quotes/",
            "/api/manager-quotes/",
        ):
            response = api.get(url)
            self.assertEqual(response.status_code, 200, f"{url}: {response.content}")

        profile = api.get("/api/dashboard/partner/profile/")
        self.assertEqual(profile.status_code, 200, profile.content)
        self.assertIs(profile.json()["manager_verified"], False)
        self.assertEqual(profile.json()["verification_status"], "pending")

        patched = api.patch(
            "/api/dashboard/partner/profile/",
            {"default_markup_rate": "0.7500"},
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.content)
        self.assertIs(patched.json()["manager_verified"], False)

        profile_bundle = api.patch(
            "/api/profiles/me/manager-profile/",
            {"bio": "Finishing my profile", "publicOptIn": True},
            format="json",
        )
        self.assertEqual(profile_bundle.status_code, 200, profile_bundle.content)
        self.assertEqual(profile_bundle.json()["profile"]["verificationStatus"], "pending")

    def test_calculator_quote_endpoints_gate_unverified_and_work_verified(self):
        api = self._as(self.unverified)
        self._assert_pending(api.post("/api/manager-quotes/", self._calculator_body(), format="json"))
        for suffix in ("send", "resend", "revise"):
            self._assert_pending(
                api.post(f"/api/manager-quotes/999999/{suffix}/", {}, format="json")
            )

        verified_api = self._as(self.verified)
        created = verified_api.post(
            "/api/manager-quotes/", self._calculator_body(send_now=False), format="json"
        )
        self.assertEqual(created.status_code, 201, created.content)
        record_id = created.json()["id"]
        self.assertEqual(created.json()["status"], "draft")

        sent = verified_api.post(f"/api/manager-quotes/{record_id}/send/", {}, format="json")
        self.assertEqual(sent.status_code, 200, sent.content)

        resent = verified_api.post(f"/api/manager-quotes/{record_id}/resend/", {}, format="json")
        self.assertEqual(resent.status_code, 200, resent.content)

        revised = verified_api.post(
            f"/api/manager-quotes/{record_id}/revise/",
            {"markup_amount": "300.00", "markup_pct": None},
            format="json",
        )
        self.assertEqual(revised.status_code, 201, revised.content)

    def test_admin_verification_approval_unlocks_immediately(self):
        api = self._as(self.unverified)
        self._assert_pending(api.post("/api/manager-quotes/", self._calculator_body(), format="json"))

        admin_api = self._as(self.admin)
        decision = admin_api.post(
            f"/api/admin/verifications/managers/{self.unverified.id}/decision/",
            {"decision": "approve"},
            format="json",
        )
        self.assertEqual(decision.status_code, 200, decision.content)
        self.assertTrue(decision.json()["manager_verified"])
        profile = UserProfile.objects.get(user=self.unverified)
        self.assertTrue(profile.manager_verified)
        self.assertTrue(profile.broker_profile_active)
        self.unverified.refresh_from_db()

        unlocked = api.post("/api/manager-quotes/", self._calculator_body(), format="json")
        self.assertEqual(unlocked.status_code, 201, unlocked.content)

    def test_all_money_and_client_facing_endpoints_return_exact_403(self):
        api = self._as(self.unverified)
        job, _quote_request = self._job_fixture(self.unverified)

        self._assert_pending(
            api.post("/api/partner/quotes/create/", self._partner_draft_body(), format="json")
        )
        self._assert_pending(
            api.post(
                "/api/dashboard/partner/quotes/create/",
                self._partner_draft_body(),
                format="json",
            )
        )
        self._assert_pending(
            api.post("/api/dashboard/partner/quotes/999999/prepare/", {}, format="json")
        )
        self._assert_pending(
            api.post(
                "/api/dashboard/partner/quotes/999999/send-to-client/", {}, format="json"
            )
        )
        self._assert_pending(
            api.post(
                "/api/dashboard/partner/quotes/999999/decline/",
                {"reason": "Cannot take this"},
                format="json",
            )
        )
        self._assert_pending(
            api.patch(
                "/api/dashboard/partner/quotes/999999/attach-client/",
                {"client_id": self.client_user.id},
                format="json",
            )
        )
        self._assert_pending(
            api.post(f"/api/dashboard/partner/jobs/{job.id}/dispatch/", {}, format="json")
        )
        self._assert_pending(
            api.post(
                f"/api/dashboard/partner/jobs/{job.id}/overrides/",
                {"field": "markup", "new_value": {"amount": "100.00"}, "reason": "Rush"},
                format="json",
            )
        )
        self._assert_pending(
            api.post(
                "/api/dashboard/partner/clients/",
                {"name": "Gate Client", "phone": "254700000099"},
                format="json",
            )
        )
        self._assert_pending(
            api.post(
                "/api/client-portal/manager/quote-requests/",
                {"name": "Gate Client", "phone": "254700000098", "contact_permitted": True},
                format="json",
            )
        )
        request_link = self._draft_request(self.unverified)
        self._assert_pending(
            api.post(
                f"/api/client-portal/manager/quote-requests/{request_link.id}/link/",
                {},
                format="json",
            )
        )
        self._assert_pending(
            api.post("/api/client-portal/manager/links/999999/revoke/", {}, format="json")
        )
        self._assert_pending(
            api.post(
                f"/api/quote-requests/{job.source_quote_request_id}/artwork/",
                {"action": "approve"},
                format="json",
            )
        )
        self._assert_pending(
            api.post(
                f"/api/managed-jobs/{job.id}/artwork/workflow/",
                {"action": "manager_approve"},
                format="json",
            )
        )
        self._assert_pending(
            api.post(
                f"/api/managed-jobs/{job.id}/messages/",
                {"body": "Checking in"},
                format="json",
            )
        )

    def test_verified_manager_can_use_partner_quote_client_link_and_artwork_actions(self):
        api = self._as(self.verified)

        # Partner quote create + prepare + send-to-client.
        created = api.post(
            "/api/dashboard/partner/quotes/create/", self._partner_draft_body(), format="json"
        )
        self.assertEqual(created.status_code, 201, created.content)
        draft_id = created.json()["quote_request_id"]

        request = self._assigned_request(self.verified)
        prepared = api.post(
            f"/api/dashboard/partner/quotes/{request.id}/prepare/",
            {
                "shop": self.shop.id,
                "pricing_snapshot": self._pricing_snapshot(),
                "markup_pct": "75.00",
                "note": "Prepared by verified manager.",
            },
            format="json",
        )
        self.assertEqual(prepared.status_code, 201, prepared.content)

        with self.captureOnCommitCallbacks(execute=True):
            sent = api.post(
                f"/api/dashboard/partner/quotes/{request.id}/send-to-client/",
                {},
                format="json",
            )
        self.assertEqual(sent.status_code, 200, sent.content)

        # Decline.
        decline_request = self._assigned_request(self.verified)
        declined = api.post(
            f"/api/dashboard/partner/quotes/{decline_request.id}/decline/",
            {"reason": "Fully booked"},
            format="json",
        )
        self.assertEqual(declined.status_code, 200, declined.content)

        # Attach client to draft.
        attach_draft = self._draft_request(self.verified)
        attached = api.patch(
            f"/api/dashboard/partner/quotes/{attach_draft.id}/attach-client/",
            {"client_id": self.client_user.id},
            format="json",
        )
        self.assertEqual(attached.status_code, 200, attached.content)

        # Client list create + managed client request + single-job link + revoke.
        client_created = api.post(
            "/api/dashboard/partner/clients/",
            {"name": "Walk In", "phone": "254700000077"},
            format="json",
        )
        self.assertEqual(client_created.status_code, 201, client_created.content)

        created_request = api.post(
            "/api/client-portal/manager/quote-requests/",
            {"name": "Managed Client", "phone": "254700000078", "contact_permitted": True},
            format="json",
        )
        self.assertEqual(created_request.status_code, 201, created_request.content)
        managed_request_id = created_request.json()["quote_request_id"]
        link = api.post(
            f"/api/client-portal/manager/quote-requests/{managed_request_id}/link/",
            {},
            format="json",
        )
        self.assertEqual(link.status_code, 201, link.content)
        revoked = api.post(
            f"/api/client-portal/manager/links/{link.json()['link_id']}/revoke/",
            {},
            format="json",
        )
        self.assertEqual(revoked.status_code, 200, revoked.content)

        # Artwork review (unlocks client payment) is gated and succeeds verified.
        artwork_request = self._assigned_request(self.verified, status=QuoteStatus.QUOTED)
        artwork_request.request_snapshot = {
            "artwork_claim": {"state": "with_manager", "message": "Held in shop"}
        }
        artwork_request.save(update_fields=["request_snapshot", "updated_at"])
        approved = api.post(
            f"/api/quote-requests/{artwork_request.id}/artwork/",
            {"action": "approve", "note": "Checked"},
            format="json",
        )
        self.assertEqual(approved.status_code, 200, approved.content)

    def test_verified_manager_dispatch_override_and_profile_actions_succeed(self):
        api = self._as(self.verified)
        job, _request = self._job_fixture(self.verified)

        override = api.post(
            f"/api/dashboard/partner/jobs/{job.id}/overrides/",
            {"field": "markup", "new_value": {"amount": "100.00"}, "reason": "Rush"},
            format="json",
        )
        self.assertEqual(override.status_code, 200, override.content)

        dispatch = api.post(
            f"/api/dashboard/partner/jobs/{job.id}/dispatch/",
            {"shop_id": self.shop.id},
            format="json",
        )
        self.assertEqual(dispatch.status_code, 201, dispatch.content)
        self.assertIs(dispatch.json().get("dispatched"), True)

    def test_no_assignment_path_selects_an_unverified_manager(self):
        # Recommended manager list excludes the unverified manager.
        client_api = self._as(self.client_user)
        response = client_api.get(
            "/api/intake/recommended-managers/",
            {
                "product_type": "business_card",
                "quantity": 500,
                "paper_gsm": 300,
                "size": "90x55mm",
            },
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )
        self.assertEqual(response.status_code, 200, response.content)
        ids = [row["id"] for row in response.json()["results"]]
        self.assertNotIn(self.unverified.id, ids)

        # Service-level resolution and auto-assignment reject/ignore unverified.
        with self.assertRaises(ValueError):
            resolve_assigned_manager(self.unverified.id)
        self.assertIsNotNone(resolve_assigned_manager(self.verified.id))
        chosen = auto_assign_manager(product_type="business_card")
        self.assertNotEqual(getattr(chosen, "id", None), self.unverified.id)

        # Public manager lock refuses the unverified manager.
        profile = UserProfile.objects.get(user=self.unverified)
        lock = client_api.put(
            f"/api/buyer/locked-managers/{profile.public_id}/",
            {},
            format="json",
        )
        self.assertEqual(lock.status_code, 409, lock.content)
        self.assertEqual(lock.json()["code"], "manager_not_verified")

        # Direct client-selected intake with the unverified id is rejected, not assigned.
        draft = client_api.post(
            "/api/calculator/drafts/",
            {
                "title": "Business cards · 100 pcs",
                "calculator_inputs_snapshot": {
                    "product_type": "business_card",
                    "quantity": 100,
                    "print_sides": "DUPLEX",
                    "color_mode": "COLOR",
                },
                "pricing_snapshot": {"total": 5200},
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )
        self.assertEqual(draft.status_code, 201, draft.content)
        blocked = client_api.post(
            f"/api/calculator/drafts/{draft.json()['id']}/send/",
            {
                "selected_manager_id": self.unverified.id,
                "manager_selection_mode": "client_selected",
            },
            format="json",
            HTTP_X_PRINTY_ACTIVE_ROLE="client",
        )
        self.assertEqual(blocked.status_code, 400, blocked.content)
        self.assertFalse(
            QuoteRequest.objects.filter(assigned_manager=self.unverified).exists()
        )
