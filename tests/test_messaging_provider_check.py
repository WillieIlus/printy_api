"""printy.W904: production must not run the logging SMS stub.

Phone verification (``POST /api/auth/phone/request-code/``) and every
client-link OTP go through ``MESSAGE_PROVIDER``. With the stub nothing is sent:
the OTP request answers 503, the number is never verified, and — because
automatic payouts require ``UserProfile.phone_verified_at`` — that account's
payouts stay pending forever with no obvious cause. The check makes the
misconfiguration loud at deploy time instead of at the first stuck payout.
"""

from __future__ import annotations

from django.test import SimpleTestCase, override_settings

from config.settings import _evaluate_messaging_provider, check_messaging_provider


class MessagingProviderCheckTests(SimpleTestCase):
    def test_stub_in_production_warns(self):
        messages = _evaluate_messaging_provider(provider="stub", debug=False)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].id, "printy.W904")
        self.assertIn("phone verification", str(messages[0]))
        self.assertIn("verify_profile_phone", messages[0].hint)

    def test_unset_provider_in_production_warns(self):
        self.assertEqual(len(_evaluate_messaging_provider(provider="", debug=False)), 1)

    def test_unknown_provider_in_production_warns(self):
        # Anything but africastalking resolves to the stub at call time.
        self.assertEqual(len(_evaluate_messaging_provider(provider="twilio", debug=False)), 1)

    def test_africastalking_in_production_is_quiet(self):
        self.assertEqual(_evaluate_messaging_provider(provider="africastalking", debug=False), [])

    def test_stub_in_debug_is_quiet(self):
        self.assertEqual(_evaluate_messaging_provider(provider="stub", debug=True), [])

    def test_registered_check_reads_settings(self):
        with override_settings(MESSAGE_PROVIDER="stub", DEBUG=False):
            messages = check_messaging_provider()
        self.assertEqual([message.id for message in messages], ["printy.W904"])

        with override_settings(MESSAGE_PROVIDER="africastalking", DEBUG=False):
            self.assertEqual(check_messaging_provider(), [])
