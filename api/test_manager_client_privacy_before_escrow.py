"""LAW 37-41: managers see no client phone/email/full name before escrow.

Before a client pays into escrow (law 38), every manager surface returns the
job spec and the client's first name only. The origin exception (law 39)
keeps a manager's own originated clients visible; attaching/selecting an
existing marketplace client, or another manager's origin client, does not
unlock anything. Printy sends all client notifications itself (law 40), so
manager email/notification copies carry no client contact either.
"""
from __future__ import annotations

import json
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import User, UserProfile
from accounts.services.client_visibility import manager_can_see_client_identity
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.messaging import create_job_message
from jobs.models import JobEvent, JobFile, ManagedJob
from jobs.timing_services import record_job_event
from notifications.models import Notification
from notifications.rendering import render_notification
from notifications.services import notify
from payments.models import Payment
from payments.payment_actor_serializers import PaymentBrokerSerializer
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.guardrails import expire_quote
from quotes.messaging import _default_subject, create_quote_message
from quotes.models import Quote, QuoteRequest, QuoteRequestMessage
from quotes.quote_request_actor_serializers import QuoteRequestBrokerSerializer
from shops.models import Shop

FIRST = "Zawadi"
SURNAME = "Mwangi"
FULL_NAME = "Zawadi Mwangi"
EMAIL = "zawadi.mwangi@example.test"
PHONE = "+254722123456"
PHONE_DIGITS = "254722123456"

FIRST2 = "Baraka"
SURNAME2 = "Otieno"
FULL_NAME2 = "Baraka Otieno"
EMAIL2 = "baraka.otieno@example.test"
PHONE2 = "+254733987654"

FIRST3 = "Nyasha"
SURNAME3 = "Karanja"
FULL_NAME3 = "Nyasha Karanja"
EMAIL3 = "nyasha.karanja@example.test"
PHONE3 = "+254744555666"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ManagerClientPrivacyBeforeEscrowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="privacy-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Privacy Manager",
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        self.other_manager = User.objects.create_user(
            email="privacy-other-manager@example.test",
            password="pass",
            role=User.Role.PARTNER,
            name="Other Manager",
            capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
        )
        for manager in (self.manager, self.other_manager):
            manager_profile, _ = UserProfile.objects.get_or_create(user=manager)
            manager_profile.manager_verified = True
            manager_profile.broker_profile_active = True
            manager_profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        self.admin = User.objects.create_superuser(email="privacy-admin@example.test", password="pass")
        self.printer = User.objects.create_user(
            email="privacy-printer@example.test", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.printer, name="Privacy Press", slug="privacy-press", is_active=True
        )
        self.client = self._client(EMAIL, FULL_NAME, PHONE)
        self.origin_client = self._client(EMAIL2, FULL_NAME2, PHONE2)
        self.other_origin_client = self._client(EMAIL3, FULL_NAME3, PHONE3)
        self._set_origin(self.origin_client, self.manager)
        self._set_origin(self.other_origin_client, self.other_manager)

        self.quote_request, self.quote, self.job = self._scenario(
            client=self.client,
            name=FULL_NAME,
            email=EMAIL,
            phone=PHONE,
        )
        self.origin_qr, _origin_quote, self.origin_job = self._scenario(
            client=self.origin_client,
            name=FULL_NAME2,
            email=EMAIL2,
            phone=PHONE2,
        )
        self.other_qr, _other_quote, self.other_job = self._scenario(
            client=self.other_origin_client,
            name=FULL_NAME3,
            email=EMAIL3,
            phone=PHONE3,
        )

    def tearDown(self):
        cache.clear()

    # -- fixtures ------------------------------------------------------------
    def _client(self, email, name, phone):
        user = User.objects.create_user(
            email=email, password="pass", role=User.Role.CLIENT, name=name
        )
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.phone = phone
        profile.phone_normalized = phone.lstrip("+")
        profile.save(update_fields=["phone", "phone_normalized", "updated_at"])
        return user

    def _set_origin(self, client_user, manager):
        profile, _ = UserProfile.objects.get_or_create(user=client_user)
        profile.origin_manager = manager
        profile.save(update_fields=["origin_manager", "updated_at"])

    def _scenario(self, *, client, name, email, phone):
        quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=client,
            assigned_manager=self.manager,
            customer_name=name,
            customer_email=email,
            customer_phone=phone,
            status=QuoteStatus.SUBMITTED,
            request_snapshot={
                "quote_source": "partner_quote_builder",
                "pending_client": {"name": name, "phone": phone, "email": email},
                "calculator_inputs": {
                    "product_type": "business_card",
                    "quantity": 100,
                    "finished_size": "85x55mm",
                },
                "request_details": {"product_type": "business_card", "quantity": 100},
            },
        )
        quote = Quote.objects.create(
            quote_request=quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1500.00"),
            sent_at=timezone.now(),
        )
        job = ManagedJob.objects.create(
            title="Business cards",
            source_quote_request=quote_request,
            source_quote=quote,
            client=client,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=client,
            status=ManagedJobStatus.AWAITING_PAYMENT,
            payment_status=ManagedJobPaymentStatus.PENDING,
            client_total=Decimal("1500.00"),
        )
        return quote_request, quote, job

    def _as(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def assert_no_secrets(self, blob, *secrets):
        lowered = str(blob).lower()
        for secret in secrets:
            self.assertNotIn(str(secret).lower(), lowered)

    def assert_default_no_secrets(self, blob):
        self.assert_no_secrets(blob, SURNAME, EMAIL, PHONE, PHONE_DIGITS)

    # -- dashboard home & lists ----------------------------------------------
    def test_partner_dashboard_home_first_name_only(self):
        response = self._as(self.manager).get("/api/dashboard/partner-home/")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        names = {row["client_name"] for row in body["recent_jobs"]}
        self.assertIn(FIRST, names)
        self.assertNotIn(FULL_NAME, names)
        quote_names = {row["customer_name"] for row in body["quote_requests"]}
        self.assertIn(FIRST, quote_names)
        self.assert_default_no_secrets(response.content.decode())

    def test_partner_quote_list_and_detail_first_name_only(self):
        api = self._as(self.manager)
        listing = api.get("/api/dashboard/partner/quotes/")
        self.assertEqual(listing.status_code, 200, listing.content)
        row = next(r for r in listing.json()["results"] if r["id"] == self.quote_request.id)
        self.assertEqual(row["customer_name"], FIRST)
        self.assert_default_no_secrets(listing.content.decode())

        detail = api.get(f"/api/dashboard/partner/quotes/{self.quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["customer_name"], FIRST)
        self.assertEqual(payload["client_name"], FIRST)
        self.assertEqual(payload["client_email"], "")
        self.assertEqual(payload["client_phone"], "")
        self.assert_default_no_secrets(detail.content.decode())

    def test_workflow_quote_list_and_detail_first_name_only(self):
        api = self._as(self.manager)
        listing = api.get("/api/workflow/quote-requests/")
        self.assertEqual(listing.status_code, 200, listing.content)
        row = next(r for r in listing.json() if r["id"] == self.quote_request.id)
        self.assertEqual(row["customer_name"], FIRST)
        self.assertEqual(row["customer_email"], "")
        self.assertEqual(row["customer_phone"], "")
        self.assert_default_no_secrets(listing.content.decode())

        # The legacy workflow detail route is the shop-manager view: an
        # assigned manager who does not own the shop is denied outright, so
        # there is no manager detail leak (and no contact in the denial).
        detail = api.get(f"/api/workflow/quote-requests/{self.quote_request.id}/")
        self.assertEqual(detail.status_code, 403, detail.content)
        self.assert_default_no_secrets(detail.content.decode())

    def test_partner_job_list_and_detail_first_name_only(self):
        api = self._as(self.manager)
        listing = api.get("/api/dashboard/partner/jobs/")
        self.assertEqual(listing.status_code, 200, listing.content)
        row = next(r for r in listing.json()["results"] if r["id"] == self.job.id)
        self.assertEqual(row["client_name"], FIRST)
        self.assert_default_no_secrets(listing.content.decode())

        detail = api.get(f"/api/dashboard/partner/jobs/{self.job.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["job"]["client_name"], FIRST)
        self.assert_default_no_secrets(detail.content.decode())

    def test_partner_client_list_first_name_only_and_no_search_oracle(self):
        api = self._as(self.manager)
        response = api.get("/api/dashboard/partner/clients/")
        self.assertEqual(response.status_code, 200, response.content)
        row = next(
            r for r in response.json()["results"] if r.get("client_id") == self.client.id
        )
        self.assertEqual(row["name"], FIRST)
        self.assertEqual(row["email"], "")
        self.assertEqual(row["phone"], "")
        self.assert_default_no_secrets(response.content.decode())

        for probe in (EMAIL, SURNAME):
            probed = api.get("/api/dashboard/partner/clients/", {"search": probe})
            self.assertEqual(probed.status_code, 200, probed.content)
            ids = {r.get("client_id") for r in probed.json()["results"]}
            self.assertNotIn(self.client.id, ids, probe)

    def test_partner_legacy_quote_list_first_name_only(self):
        response = self._as(self.manager).get("/api/partner/quotes/")
        self.assertEqual(response.status_code, 200, response.content)
        row = next(r for r in response.json() if r["quote_request_id"] == self.quote_request.id)
        self.assertEqual(row["client_name"], FIRST)
        self.assert_default_no_secrets(response.content.decode())

    def test_quote_card_first_name_only(self):
        api = self._as(self.manager)
        response = api.get(
            f"/api/quote-cards/quote/{self.quote.id}/",
            HTTP_X_PRINTY_ACTIVE_ROLE="partner",
        )
        self.assertEqual(response.status_code, 200, response.content)
        item = response.json()["quotes"][0]
        self.assertEqual(item["client"]["name"], FIRST)
        self.assertEqual(item["to"]["name"], FIRST)
        self.assert_default_no_secrets(response.content.decode())

    # -- job card, messages, track -------------------------------------------
    def _decorate_job(self):
        record_job_event(
            managed_job=self.job,
            stage="quote_accepted",
            event=JobEvent.STAGE_STARTED,
            actor=self.client,
            actor_role="buyer",
            source=JobEvent.SOURCE_BUYER,
            metadata={"reason": "quote_accepted"},
        )
        JobFile.objects.create(
            managed_job=self.job,
            file_type="artwork",
            visibility="client",
            status="uploaded",
            original_filename=f"{FULL_NAME}-artwork.pdf",
            uploaded_by=self.client,
        )
        create_job_message(
            job=self.job,
            user=self.client,
            body="Please print these cards.",
            stage_key="quote_accepted",
        )

    def test_job_card_first_name_only_including_thread_and_files(self):
        self._decorate_job()
        response = self._as(self.manager).get(
            f"/api/managed-jobs/{self.job.id}/card/",
            HTTP_X_PRINTY_ACTIVE_ROLE="partner",
        )
        self.assertEqual(response.status_code, 200, response.content)
        item = response.json()["jobs"][0]
        self.assertEqual(item["client"]["name"], FIRST)
        actor_names = {
            row["actor"]["name"] for row in item["thread"] if row["actor"]["role"] == "buyer"
        }
        self.assertEqual(actor_names, {FIRST})
        file_bodies = {
            row["body"] for row in item["thread"] if row["type"] in {"artwork", "file"}
        }
        self.assertEqual(file_bodies, {"Artwork file"})
        self.assert_default_no_secrets(response.content.decode())

    def test_job_messages_sender_label_first_name_only(self):
        self._decorate_job()
        response = self._as(self.manager).get(f"/api/managed-jobs/{self.job.id}/messages/")
        self.assertEqual(response.status_code, 200, response.content)
        senders = {
            message["sender_name"]
            for stage in response.json()["stages"]
            for message in stage["messages"]
            if message["sender_role"] == "client"
        }
        self.assertEqual(senders, {FIRST})
        self.assert_default_no_secrets(response.content.decode())

    def test_track_job_manager_first_name_only_and_signed_out_clean(self):
        from jobs.job_codes import job_code

        code = job_code(self.job)
        response = self._as(self.manager).get(f"/api/track/{code}/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["client_name"], FIRST)
        self.assert_default_no_secrets(response.content.decode())

        signed_out = self.api.get(f"/api/track/{code}/", {"phone": PHONE})
        self.assertEqual(signed_out.status_code, 200, signed_out.content)
        self.assertNotIn("client_name", signed_out.json())
        self.assert_default_no_secrets(signed_out.content.decode())

        public = self.api.get(f"/api/public/managed-jobs/track/{self.job.tracking_token}/")
        self.assertEqual(public.status_code, 200, public.content)
        self.assert_default_no_secrets(public.content.decode())

    # -- serializers (unit) ----------------------------------------------------
    def test_broker_and_read_serializers_redact_before_escrow(self):
        payload = QuoteRequestBrokerSerializer(self.quote_request).data
        self.assertEqual(payload["client"]["name"], FIRST)
        self.assertEqual(payload["client"]["email"], "")
        self.assertEqual(payload["client"]["phone"], "")
        self.assert_default_no_secrets(json.dumps(payload, default=str))

        factory = APIRequestFactory()
        request = factory.get("/")
        request.user = self.manager
        from api.workflow_serializers import QuoteRequestReadSerializer

        read = QuoteRequestReadSerializer(self.quote_request, context={"request": request}).data
        self.assertEqual(read["customer_name"], FIRST)
        self.assertEqual(read["customer_email"], "")
        self.assertEqual(read["customer_phone"], "")

    def test_payment_broker_serializer_redacts_unpaid_payer(self):
        payment = Payment.objects.create(
            quote=self.quote,
            managed_job=self.job,
            payer=self.client,
            amount=Decimal("1500.00"),
            status=Payment.STATUS_PENDING,
        )
        payload = PaymentBrokerSerializer(payment).data
        self.assertEqual(payload["payer_summary"]["name"], FIRST)
        self.assertEqual(payload["payer_summary"]["email"], "")
        self.assert_default_no_secrets(json.dumps(payload, default=str))

    # -- attach by id does not unlock ------------------------------------------
    def test_attach_existing_client_by_id_does_not_unlock_contact(self):
        draft = QuoteRequest.objects.create(
            created_by=self.manager,
            assigned_manager=self.manager,
            customer_name="Draft",
            status=QuoteStatus.DRAFT,
        )
        response = self._as(self.manager).patch(
            f"/api/dashboard/partner/quotes/{draft.id}/attach-client/",
            {"client_id": self.client.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["client_name"], FIRST)
        self.assertEqual(body["client_email"], "")
        self.assertEqual(body["client_phone"], "")
        self.assert_default_no_secrets(response.content.decode())

    # -- notifications & emails --------------------------------------------------
    def test_notifications_to_manager_carry_first_name_only(self):
        notification = notify(
            recipient=self.manager,
            notification_type=Notification.QUOTE_REQUEST_SUBMITTED,
            message="New quote request.",
            object_type="quote_request",
            object_id=self.quote_request.id,
            actor=self.client,
            params={"client_name": FULL_NAME},
        )
        rendered = render_notification(notification, user=self.manager)
        self.assert_default_no_secrets(json.dumps(rendered, default=str))
        self.assertIn(FIRST, json.dumps(rendered, default=str))

        clarification = notify(
            recipient=self.manager,
            notification_type=Notification.BUYER_CLARIFICATION_SENT,
            message="Client replied.",
            object_type="quote_request",
            object_id=self.quote_request.id,
            actor=self.client,
            params={"client_name": FULL_NAME},
            dedupe=False,
        )
        rendered = render_notification(clarification, user=self.manager)
        self.assert_default_no_secrets(json.dumps(rendered, default=str))
        self.assertIn(FIRST, json.dumps(rendered, default=str))

    def test_email_subjects_to_manager_carry_first_name_only(self):
        subject = _default_subject(
            quote_request=self.quote_request,
            message_type=QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED,
            recipient_role=QuoteRequestMessage.RecipientRole.MANAGER,
            recipient=self.manager,
        )
        self.assertEqual(subject, f"New quote request from {FIRST}")

        message = create_quote_message(
            quote_request=self.quote_request,
            sender=None,
            recipient=self.manager,
            recipient_role=QuoteRequestMessage.RecipientRole.MANAGER,
            message_type=QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED,
            send_email_copy=False,
        )
        self.assert_default_no_secrets(message.subject or "")

    @override_settings(EMAIL_OUTBOX_AUTO_SEND=False)
    def test_quote_expiry_email_to_manager_carry_first_name_only(self):
        expiring = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1500.00"),
            sent_to_client_by=self.manager,
            expires_at=timezone.now() - timezone.timedelta(hours=1),
        )
        self.assertTrue(expire_quote(quote=expiring))
        message = QuoteRequestMessage.objects.filter(
            quote=expiring, recipient=self.manager
        ).order_by("-id").first()
        self.assertIsNotNone(message)
        self.assert_default_no_secrets(f"{message.subject} {message.body}")
        self.assertIn(FIRST, message.body)

    # -- unlocks -----------------------------------------------------------------
    def test_paid_into_escrow_unlocks_full_contact(self):
        self.assertFalse(
            manager_can_see_client_identity(self.manager, client_user=self.client, job=self.job)
        )
        self.job.payment_status = ManagedJobPaymentStatus.CONFIRMED
        self.job.save(update_fields=["payment_status", "updated_at"])
        self.assertTrue(
            manager_can_see_client_identity(self.manager, client_user=self.client, job=self.job)
        )

        api = self._as(self.manager)
        detail = api.get(f"/api/dashboard/partner/quotes/{self.quote_request.id}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["client_name"], FULL_NAME)
        self.assertEqual(payload["client_email"], EMAIL)
        self.assertEqual(payload["client_phone"], PHONE)

        job_detail = api.get(f"/api/dashboard/partner/jobs/{self.job.id}/")
        self.assertEqual(job_detail.json()["job"]["client_name"], FULL_NAME)

    def test_confirmation_pending_and_refunded_do_not_unlock(self):
        for status in (ManagedJobPaymentStatus.PENDING, ManagedJobPaymentStatus.CONFIRMATION_PENDING, ManagedJobPaymentStatus.REFUNDED):
            self.job.payment_status = status
            self.assertFalse(
                manager_can_see_client_identity(
                    self.manager, client_user=self.client, job=self.job
                ),
                status,
            )

    def test_origin_client_stays_visible_before_payment(self):
        self.assertFalse(self.origin_job.payment_status == ManagedJobPaymentStatus.CONFIRMED)
        detail = self._as(self.manager).get(
            f"/api/dashboard/partner/quotes/{self.origin_qr.id}/"
        )
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["client_name"], FULL_NAME2)
        self.assertEqual(payload["client_email"], EMAIL2)
        self.assertEqual(payload["client_phone"], PHONE2)

        listing = self._as(self.manager).get("/api/dashboard/partner/clients/")
        row = next(
            r for r in listing.json()["results"] if r.get("client_id") == self.origin_client.id
        )
        self.assertEqual(row["name"], FULL_NAME2)
        self.assertEqual(row["email"], EMAIL2)

    def test_other_managers_origin_client_stays_hidden(self):
        detail = self._as(self.manager).get(
            f"/api/dashboard/partner/quotes/{self.other_qr.id}/"
        )
        self.assertEqual(detail.status_code, 200, detail.content)
        payload = detail.json()["quote"]
        self.assertEqual(payload["client_name"], FIRST3)
        self.assertEqual(payload["client_email"], "")
        self.assertEqual(payload["client_phone"], "")
        self.assert_no_secrets(detail.content.decode(), SURNAME3, EMAIL3, PHONE3)

    # -- unchanged audiences ------------------------------------------------------
    def test_client_own_view_and_ops_serializer_unchanged(self):
        own = self._as(self.client).get(
            f"/api/dashboard/client/quotes/{self.quote_request.id}/"
        )
        self.assertEqual(own.status_code, 200, own.content)
        self.assertEqual(own.json()["quote"]["customer_name"], FULL_NAME)
        self.assertEqual(own.json()["quote"]["customer_email"], EMAIL)

        factory = APIRequestFactory()
        request = factory.get("/")
        request.user = self.admin
        from api.workflow_serializers import QuoteRequestReadSerializer

        ops_read = QuoteRequestReadSerializer(
            self.quote_request, context={"request": request}
        ).data
        self.assertEqual(ops_read["customer_name"], FULL_NAME)
        self.assertEqual(ops_read["customer_email"], EMAIL)
        self.assertEqual(ops_read["customer_phone"], PHONE)
