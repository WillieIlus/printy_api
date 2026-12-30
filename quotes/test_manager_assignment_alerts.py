"""LAW 42-44: manager assignment alerts (EmailOutbox email + SMS), no client contact.

Assignment sends the job summary and the manager-desk link only - never the
client's phone, email or full name. Provider is Africa's Talking behind the
existing MessagingProvider abstraction (stub by default); every attempt is
logged idempotently in ManagerAssignmentDelivery.
"""
from __future__ import annotations

from unittest.mock import patch

from django.contrib import admin
from django.test import TestCase, override_settings

from accounts.models import User, UserProfile
from accounts.services.phone import set_profile_phone
from clients.services.messaging import (
    AfricaTalkingMessagingProvider,
    DeliveryResult,
    get_provider,
)
from quotes.choices import CalculatorDraftContext, CalculatorDraftIntent, CalculatorDraftStatus, QuoteStatus
from quotes.manager_alerts import build_assignment_alert_messages, notify_manager_of_assignment
from quotes.models import CalculatorDraft, EmailOutbox, ManagerAssignmentDelivery, QuoteRequest
from quotes.services_workflow import send_calculator_draft_to_shops
from shops.models import Shop

FULL_NAME = "Zawadi Mwangi"
EMAIL = "zawadi.mwangi@example.test"
PHONE = "+254722123456"
MANAGER_PHONE = "+254700000099"
MANAGER_PHONE_NORMALIZED = "254700000099"


def assert_no_client_contact(testcase, blob):
    lowered = str(blob).lower()
    testcase.assertNotIn("mwangi", lowered)
    testcase.assertNotIn(EMAIL.lower(), lowered)
    testcase.assertNotIn("254722123456", lowered)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    MESSAGE_STUB_ALLOWED=True,
)
class ManagerAssignmentAlertTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(
            email=EMAIL,
            password="pass",
            role=User.Role.CLIENT,
            name=FULL_NAME,
        )
        set_profile_phone(self.buyer, PHONE)
        self.manager = self._manager("alert-manager@example.test", phone=MANAGER_PHONE)
        self.shop_owner = User.objects.create_user(
            email="alert-shop@example.test",
            password="pass",
            role=User.Role.PRODUCTION,
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner, name="Alert Shop", slug="alert-shop", is_active=True
        )

    def _manager(self, email, *, phone=None, system=False):
        manager = User.objects.create_user(
            email=email,
            password="pass",
            role=User.Role.PARTNER,
            name="Alert Manager",
        )
        profile, _ = UserProfile.objects.get_or_create(user=manager)
        profile.manager_verified = True
        profile.broker_profile_active = True
        profile.save(update_fields=["manager_verified", "broker_profile_active", "updated_at"])
        if phone:
            set_profile_phone(manager, phone)
        if system:
            profile.is_system_account = True
            profile.save(update_fields=["is_system_account", "updated_at"])
        return manager

    def _assigned_request_via_draft_send(self, *, manager=None):
        draft = CalculatorDraft.objects.create(
            user=self.buyer,
            title="Alert draft",
            status=CalculatorDraftStatus.DRAFT,
            calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
            intent=CalculatorDraftIntent.CLIENT_QUOTE_REQUEST,
            calculator_inputs_snapshot={"product_type": "flyer", "quantity": 100},
            request_details_snapshot={"customer_name": FULL_NAME},
        )
        with self.captureOnCommitCallbacks(execute=True):
            requests = send_calculator_draft_to_shops(
                draft=draft,
                shops=[],
                request_details_snapshot={
                    "customer_name": FULL_NAME,
                    "customer_email": EMAIL,
                    "customer_phone": PHONE,
                    "selected_manager_id": (manager or self.manager).id,
                    "manager_selection_mode": "client_selected",
                },
                caller=self.buyer,
            )
        self.assertEqual(len(requests), 1)
        return requests[0]

    def test_assignment_sends_email_and_sms_without_client_contact(self):
        quote_request = self._assigned_request_via_draft_send()
        self.assertEqual(quote_request.assigned_manager_id, self.manager.id)

        outbox = EmailOutbox.objects.get(recipient=self.manager)
        self.assertEqual(outbox.recipient_email, self.manager.email)
        self.assertIn(quote_request.request_reference, outbox.subject)
        self.assertIn("100", outbox.body)
        self.assertIn(f"/app/manager?quote_request={quote_request.id}", outbox.body)
        self.assertIn("Zawadi", outbox.body)
        assert_no_client_contact(self, f"{outbox.subject} {outbox.body}")

        deliveries = {
            row.channel: row for row in quote_request.assignment_deliveries.all()
        }
        self.assertEqual(set(deliveries), {"email", "sms"})
        email_row = deliveries["email"]
        self.assertEqual(email_row.email_outbox_id, outbox.id)
        self.assertEqual(email_row.status, ManagerAssignmentDelivery.Status.QUEUED)
        sms_row = deliveries["sms"]
        self.assertEqual(sms_row.recipient, MANAGER_PHONE_NORMALIZED)
        self.assertEqual(sms_row.provider, "stub")
        # Stub in dev/test queues, never claims sent.
        self.assertEqual(sms_row.status, ManagerAssignmentDelivery.Status.QUEUED)

    def test_alert_is_idempotent_per_assignment(self):
        quote_request = self._assigned_request_via_draft_send()
        with self.captureOnCommitCallbacks(execute=True):
            notify_manager_of_assignment(quote_request)
        self.assertEqual(
            ManagerAssignmentDelivery.objects.filter(quote_request=quote_request).count(), 2
        )
        self.assertEqual(
            EmailOutbox.objects.filter(
                quote_request=quote_request,
                context__kind="manager_assignment_alert",
            ).count(),
            1,
        )

    def test_no_assignment_no_alerts(self):
        draft = CalculatorDraft.objects.create(
            user=self.buyer,
            title="Unassigned draft",
            status=CalculatorDraftStatus.DRAFT,
            calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
            intent=CalculatorDraftIntent.CLIENT_QUOTE_REQUEST,
            calculator_inputs_snapshot={"product_type": "flyer", "quantity": 10},
            request_details_snapshot={"customer_name": FULL_NAME},
        )
        with self.captureOnCommitCallbacks(execute=True):
            requests = send_calculator_draft_to_shops(
                draft=draft, shops=[], request_details_snapshot={}, caller=self.buyer
            )
        quote_request = requests[0]
        self.assertIsNone(quote_request.assigned_manager_id)
        self.assertEqual(quote_request.assignment_deliveries.count(), 0)
        self.assertEqual(
            EmailOutbox.objects.filter(quote_request=quote_request).count(), 0
        )

    def test_self_assignment_and_house_account_send_nothing(self):
        self_assigned = QuoteRequest.objects.create(
            created_by=self.manager,
            assigned_manager=self.manager,
            customer_name=FULL_NAME,
            customer_email=EMAIL,
            customer_phone=PHONE,
            status=QuoteStatus.SUBMITTED,
        )
        self.assertEqual(notify_manager_of_assignment(self_assigned), [])

        house = self._manager(
            "traffic-house@example.test", phone=MANAGER_PHONE, system=True
        )
        house_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=house,
            customer_name=FULL_NAME,
            customer_email=EMAIL,
            customer_phone=PHONE,
            status=QuoteStatus.SUBMITTED,
        )
        self.assertEqual(notify_manager_of_assignment(house_request, actor=self.buyer), [])
        self.assertEqual(ManagerAssignmentDelivery.objects.count(), 0)

    def test_missing_phone_skips_sms_but_still_emails(self):
        phoneless = self._manager("alert-nophone@example.test")
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=phoneless,
            customer_name=FULL_NAME,
            customer_email=EMAIL,
            customer_phone=PHONE,
            status=QuoteStatus.SUBMITTED,
        )
        with self.captureOnCommitCallbacks(execute=True):
            deliveries = notify_manager_of_assignment(quote_request, actor=self.buyer)
        by_channel = {row.channel: row for row in deliveries}
        self.assertEqual(by_channel["sms"].status, ManagerAssignmentDelivery.Status.SKIPPED)
        self.assertIn("phone", by_channel["sms"].error)
        self.assertEqual(by_channel["email"].status, ManagerAssignmentDelivery.Status.QUEUED)
        self.assertIsNotNone(by_channel["email"].email_outbox_id)

    def test_missing_email_skips_email_but_still_smses(self):
        phone_only = User.objects.create_user(
            email=None,
            password="pass",
            role=User.Role.PARTNER,
            name="Phone Only Manager",
            phone=MANAGER_PHONE,
        )
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=phone_only,
            customer_name=FULL_NAME,
            customer_email=EMAIL,
            customer_phone=PHONE,
            status=QuoteStatus.SUBMITTED,
        )
        with self.captureOnCommitCallbacks(execute=True):
            deliveries = notify_manager_of_assignment(quote_request, actor=self.buyer)
        by_channel = {row.channel: row for row in deliveries}
        self.assertEqual(by_channel["email"].status, ManagerAssignmentDelivery.Status.SKIPPED)
        by_channel["sms"].refresh_from_db()
        self.assertEqual(
            by_channel["sms"].recipient, MANAGER_PHONE_NORMALIZED
        )

    def test_sms_body_is_clean_short_and_links_to_desk(self):
        calls = []

        class FakeProvider:
            name = "fake"

            def send(self, *, recipient, body, channel):
                calls.append({"recipient": recipient, "body": body})
                return DeliveryResult(ok=True, provider="fake", message_id="fake-1")

        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name=FULL_NAME,
            customer_email=EMAIL,
            customer_phone=PHONE,
            status=QuoteStatus.SUBMITTED,
            request_reference="QR-TEST-42",
        )
        with patch("clients.services.messaging.get_provider", return_value=FakeProvider()):
            with self.captureOnCommitCallbacks(execute=True):
                notify_manager_of_assignment(quote_request, actor=self.buyer)

        self.assertEqual(len(calls), 1)
        body = calls[0]["body"]
        self.assertLessEqual(len(body), 160)
        self.assertIn(quote_request.ticket_reference, body)  # canonical JT in new SMS; QR-TEST-42 remains an alias
        self.assertIn(f"/app/manager?quote_request={quote_request.id}", body)
        assert_no_client_contact(self, body)
        sms_row = quote_request.assignment_deliveries.get(channel="sms")
        self.assertEqual(sms_row.status, ManagerAssignmentDelivery.Status.SENT)
        self.assertEqual(sms_row.provider_message_id, "fake-1")
        self.assertEqual(sms_row.recipient, MANAGER_PHONE_NORMALIZED)
        self.assertIsNotNone(sms_row.sent_at)

    def test_messages_long_summary_truncates_but_keeps_link(self):
        from quotes.models import QuoteItem

        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name=FULL_NAME,
            status=QuoteStatus.SUBMITTED,
            request_reference="QR-LONG-1",
        )
        QuoteItem.objects.create(
            quote_request=quote_request,
            title="A very long product title " * 4,
            quantity=500,
        )
        _subject, _email_body, sms_body = build_assignment_alert_messages(quote_request)
        self.assertLessEqual(len(sms_body), 160)
        self.assertIn(f"/app/manager?quote_request={quote_request.id}", sms_body)
        assert_no_client_contact(self, sms_body)

    def test_delivery_log_is_registered_in_admin_readonly(self):
        self.assertIn(ManagerAssignmentDelivery, admin.site._registry)
        model_admin = admin.site._registry[ManagerAssignmentDelivery]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AfricaTalkingProviderTests(TestCase):
    def _provider(self, http_post, **overrides):
        kwargs = {
            "username": "printy",
            "api_key": "test-key",
            "sender_id": "PRINTY",
            "environment": "sandbox",
            "http_post": http_post,
        }
        kwargs.update(overrides)
        return AfricaTalkingMessagingProvider(**kwargs)

    def test_sandbox_send_posts_bulk_payload_with_api_key_header(self):
        captured = {}

        def fake_post(url, *, json_payload, headers, timeout=10):
            captured["url"] = url
            captured["payload"] = json_payload
            captured["headers"] = headers
            return 200, {
                "SMSMessageData": {
                    "Message": "Sent to 1/1 Total Cost: KES 0.8000",
                    "Recipients": [
                        {
                            "statusCode": 101,
                            "number": "+254711000000",
                            "status": "Success",
                            "cost": "KES 0.8000",
                            "messageId": "ATPid_123",
                        }
                    ],
                }
            }

        result = self._provider(fake_post).send(
            recipient="+254711000000", body="Hello", channel="sms"
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.message_id, "ATPid_123")
        self.assertEqual(result.provider, "africastalking")
        self.assertEqual(
            captured["url"],
            "https://api.sandbox.africastalking.com/version1/messaging/bulk",
        )
        self.assertEqual(captured["headers"]["apiKey"], "test-key")
        self.assertEqual(captured["payload"]["username"], "printy")
        self.assertEqual(captured["payload"]["senderId"], "PRINTY")
        self.assertEqual(captured["payload"]["phoneNumbers"], ["+254711000000"])
        self.assertEqual(captured["payload"]["message"], "Hello")

    def test_live_host_and_rejection_surface_status_code(self):
        def fake_post(url, *, json_payload, headers, timeout=10):
            self.assertEqual(url, "https://api.africastalking.com/version1/messaging/bulk")
            return 200, {
                "SMSMessageData": {
                    "Recipients": [{"statusCode": 403, "status": "Forbidden", "messageId": ""}]
                }
            }

        result = self._provider(fake_post, environment="live").send(
            recipient="+254711000000", body="Hello", channel="sms"
        )
        self.assertFalse(result.ok)
        self.assertIn("403", result.error)

    def test_missing_credentials_never_calls_http(self):
        def boom_post(url, *, json_payload, headers, timeout=10):  # pragma: no cover
            raise AssertionError("http must not be called without credentials")

        result = self._provider(boom_post, sender_id="").send(
            recipient="+254711000000", body="Hello", channel="sms"
        )
        self.assertFalse(result.ok)
        self.assertIn("not configured", result.error)

    @override_settings(
        MESSAGE_PROVIDER="africastalking",
        AFRICAS_TALKING_USERNAME="sandbox",
        AFRICAS_TALKING_API_KEY="test-key",
        AFRICAS_TALKING_SENDER_ID="PRINTY",
    )
    def test_get_provider_selects_africas_talking_when_configured(self):
        self.assertIsInstance(get_provider(), AfricaTalkingMessagingProvider)

    @override_settings(MESSAGE_PROVIDER="stub")
    def test_get_provider_defaults_to_stub(self):
        self.assertEqual(get_provider().name, "stub")
