"""TextBee provider (``MESSAGE_PROVIDER=textbee``) behind MessagingProvider.

The fake client mirrors the real SDK's two response shapes: queued
(``smsBatchId``) and immediate (``successCount``). No network is touched;
one test constructs the real SDK client with a dummy key to prove the
integration point imports and builds.
"""

from __future__ import annotations

from unittest import mock

from django.test import SimpleTestCase, override_settings

from clients.models import MessageDelivery
from clients.services import messaging
from clients.services.messaging import ConsoleMessagingProvider, TextbeeMessagingProvider

SMS = MessageDelivery.Channel.SMS
WHATSAPP = MessageDelivery.Channel.WHATSAPP


class FakeTextbeeError(Exception):
    """Duck-type of textbee.TextbeeError (status/message attrs)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class FakeTextbeeClient:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def send_sms(self, *, recipients, message, device_id=None):
        self.calls.append({"recipients": recipients, "message": message, "device_id": device_id})
        if self.exc is not None:
            raise self.exc
        return self.result


def provider_for(client, **kwargs):
    return TextbeeMessagingProvider(api_key="test-key", client=client, **kwargs)


class TextbeeProviderSendTests(SimpleTestCase):
    def test_queued_response_is_accepted_as_queued_not_sent(self):
        client = FakeTextbeeClient(
            result={"success": True, "message": "queued", "smsBatchId": "batch-1", "recipientCount": 1}
        )
        result = provider_for(client).send(
            recipient="254712345678", body="Your code is 123456", channel=SMS
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.queued)  # device has not dispatched yet
        self.assertEqual(result.message_id, "batch-1")
        # Printy's normalised 2547… goes out in international format.
        self.assertEqual(client.calls[0]["recipients"], ["+254712345678"])
        self.assertEqual(client.calls[0]["message"], "Your code is 123456")

    def test_immediate_success_counts_as_sent(self):
        client = FakeTextbeeClient(result={"success": True, "successCount": 1, "failureCount": 0})
        result = provider_for(client).send(recipient="+254712345678", body="hi", channel=SMS)
        self.assertTrue(result.ok)
        self.assertFalse(result.queued)
        self.assertEqual(client.calls[0]["recipients"], ["+254712345678"])

    def test_immediate_zero_success_is_a_failure(self):
        client = FakeTextbeeClient(result={"success": False, "successCount": 0, "failureCount": 1})
        result = provider_for(client).send(recipient="254712345678", body="hi", channel=SMS)
        self.assertFalse(result.ok)
        self.assertIn("failure", result.error.lower())

    def test_api_error_is_recorded_with_its_status(self):
        client = FakeTextbeeClient(exc=FakeTextbeeError(400, "recipient number is invalid"))
        result = provider_for(client).send(recipient="254712345678", body="hi", channel=SMS)
        self.assertFalse(result.ok)
        self.assertIn("400", result.error)
        self.assertIn("invalid", result.error)

    def test_network_error_is_recorded_not_raised(self):
        client = FakeTextbeeClient(exc=OSError("timed out"))
        result = provider_for(client).send(recipient="254712345678", body="hi", channel=SMS)
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.error)

    def test_whatsapp_channel_is_refused_without_calling_the_api(self):
        client = FakeTextbeeClient(result={"successCount": 1})
        result = provider_for(client).send(recipient="254712345678", body="hi", channel=WHATSAPP)
        self.assertFalse(result.ok)
        self.assertIn("does not support channel", result.error)
        self.assertEqual(client.calls, [])

    def test_missing_api_key_fails_loudly_without_calling_the_api(self):
        client = FakeTextbeeClient(result={"successCount": 1})
        provider = TextbeeMessagingProvider(api_key="", client=client)
        result = provider.send(recipient="254712345678", body="hi", channel=SMS)
        self.assertFalse(result.ok)
        self.assertIn("not configured", result.error)
        self.assertEqual(client.calls, [])

    def test_device_id_is_passed_through_and_defaults_to_none(self):
        client = FakeTextbeeClient(result={"smsBatchId": "b", "success": True})
        provider_for(client).send(recipient="254712345678", body="hi", channel=SMS)
        self.assertIsNone(client.calls[0]["device_id"])

        provider_for(client, device_id="phone-9").send(
            recipient="254712345678", body="hi", channel=SMS
        )
        self.assertEqual(client.calls[1]["device_id"], "phone-9")

    def test_real_sdk_client_constructs_with_a_key(self):
        try:
            from textbee import Textbee
        except ImportError:  # pragma: no cover - package is in requirements
            self.skipTest("textbee SDK not installed")
        client = TextbeeMessagingProvider(api_key="dummy-key")._get_client()
        self.assertIsInstance(client, Textbee)


class TextbeeGetProviderTests(SimpleTestCase):
    @override_settings(MESSAGE_PROVIDER="textbee", TEXTBEE_API_KEY="key-123")
    def test_configured_textbee_is_selected(self):
        provider = messaging.get_provider()
        self.assertIsInstance(provider, TextbeeMessagingProvider)
        self.assertEqual(provider.api_key, "key-123")

    @override_settings(MESSAGE_PROVIDER="textbee", TEXTBEE_API_KEY="")
    def test_unconfigured_textbee_falls_back_to_console_in_dev(self):
        with mock.patch.object(messaging, "stub_messaging_allowed", return_value=True):
            provider = messaging.get_provider()
        self.assertIsInstance(provider, ConsoleMessagingProvider)

    @override_settings(MESSAGE_PROVIDER="textbee", TEXTBEE_API_KEY="")
    def test_unconfigured_textbee_fails_loudly_outside_dev(self):
        with mock.patch.object(messaging, "stub_messaging_allowed", return_value=False):
            provider = messaging.get_provider()
        self.assertIsInstance(provider, TextbeeMessagingProvider)
        result = provider.send(recipient="254712345678", body="hi", channel=SMS)
        self.assertFalse(result.ok)
        self.assertIn("not configured", result.error)


class TextbeeProviderCheckTests(SimpleTestCase):
    def test_textbee_is_a_real_provider_for_the_w904_check(self):
        from config.settings import _evaluate_messaging_provider

        self.assertEqual(_evaluate_messaging_provider(provider="textbee", debug=False), [])
        # Unknown names still warn (they resolve to the stub at call time).
        self.assertEqual(len(_evaluate_messaging_provider(provider="twilio", debug=False)), 1)
