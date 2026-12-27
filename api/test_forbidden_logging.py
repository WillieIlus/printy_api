"""Forbidden denials must explain themselves in the logs.

Incident: one ``POST /api/intake/submit/`` returned 403 at 12:56 the day
after the CSRF fix (PR #35) and the access log showed no reason — there
have been no others since. Every 403 path on the intake submit has a
silent cause (auth CSRF proof/origin, buyer-actor gate, client check);
each now emits a reason-coded WARNING (no tokens, no bodies) so the next
occurrence is diagnosable. These tests pin the log lines.
"""

from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User

INTAKE = "/api/intake/submit/"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ForbiddenLoggingTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="forbidden-buyer@test.com", password="pass12345", role=User.Role.CLIENT, name="Forbidden Buyer"
        )
        self.manager = User.objects.create_user(
            email="forbidden-manager@test.com", password="pass12345", role=User.Role.PARTNER, name="Forbidden Manager"
        )

    def test_non_buyer_active_role_denied_and_logged(self):
        self.api.force_authenticate(user=self.manager)
        with self.assertLogs("api.permissions", level="WARNING") as logs:
            response = self.api.post(INTAKE, {}, format="json")
        self.assertEqual(response.status_code, 403, response.content[:300])
        joined = "\n".join(logs.output)
        self.assertIn("gate=buyer_actor", joined)
        self.assertIn("path=/api/intake/submit/", joined)

    def test_requested_role_not_held_denied_and_logged(self):
        # Buyer account presenting a partner active-role it does not hold.
        self.api.force_authenticate(user=self.buyer)
        self.api.credentials(HTTP_X_PRINTY_ACTIVE_ROLE="partner")
        with self.assertLogs("api.permissions", level="WARNING") as logs:
            response = self.api.post(INTAKE, {}, format="json")
        self.assertEqual(response.status_code, 403, response.content[:300])
        self.assertIn("reason=role_not_held", "\n".join(logs.output))

    def test_intake_client_check_denied_and_logged(self):
        self.api.force_authenticate(user=self.buyer)
        with mock.patch("api.workflow_views.is_client", return_value=False):
            with self.assertLogs("api.workflow", level="WARNING") as logs:
                response = self.api.post(INTAKE, {}, format="json")
        self.assertEqual(response.status_code, 403, response.content[:300])
        joined = "\n".join(logs.output)
        self.assertIn("gate=intake_client", joined)
        self.assertIn("path=/api/intake/submit/", joined)
