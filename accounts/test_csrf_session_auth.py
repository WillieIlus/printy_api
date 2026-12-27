"""Session-carrying SPA writes must not die on Django's CSRF token format.

Production incident (printy.ke -> api.printy.ke): the SPA sends our readable
double-submit proof (``__Secure-printy-csrf``, 43 chars) in ``X-CSRFToken``.
DRF's stock ``SessionAuthentication`` re-validated that header with Django's
masked-token rules (32/64-char ``csrftoken`` cookie), so every write that
also carried a Django ``sessionid`` cookie failed with
"CSRF token from the 'X-Csrftoken' HTTP header has incorrect length" (403) —
including the public POSTs ``/api/calculator/public-preview/`` and
``/api/public/recommended-managers/``.

These tests use ``Client(enforce_csrf_checks=True)``: the default test client
sets ``_dont_enforce_csrf_checks``, which silently disables DRF's CSRFCheck
and would hide the bug.
"""

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

User = get_user_model()

CUSTOM_CSRF = "x" * 43  # secrets.token_urlsafe(32) shape
DJANGO_CSRF_SECRET = "a" * 32  # what a browser holds from any Django HTML page

PREVIEW = "/api/calculator/public-preview/"


class SessionCsrfFormatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="csrf-session@test.com", password="csrf-pass-123", role=User.Role.CLIENT, name="CSRF Session"
        )
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        # Browsers accumulate all of these: the Django session, Django's own
        # csrftoken cookie (from any HTML page on the API host), and our
        # readable SPA proof.
        self.client.cookies["csrftoken"] = DJANGO_CSRF_SECRET
        self.client.cookies["__Secure-printy-csrf"] = CUSTOM_CSRF

    def test_spa_write_with_custom_proof_not_rejected_for_token_length(self):
        response = self.client.post(
            PREVIEW,
            data="{}",
            content_type="application/json",
            HTTP_X_CSRFTOKEN=CUSTOM_CSRF,
            HTTP_ORIGIN="https://printy.ke",
        )
        # 400 (empty-payload validation) proves the view ran; the bug was a
        # 403 "incorrect length" before the view.
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertNotIn(b"incorrect length", response.content)

    def test_spa_write_with_trusted_origin_without_proof_allowed(self):
        response = self.client.post(
            PREVIEW,
            data="{}",
            content_type="application/json",
            HTTP_ORIGIN="https://printy.ke",
        )
        self.assertEqual(response.status_code, 400, response.content[:300])

    def test_write_without_proof_or_trusted_origin_still_blocked(self):
        # The denial must be diagnosable after the fact (a lone 403 in the
        # access log once gave no reason): a reason-coded WARNING is emitted.
        with self.assertLogs("accounts.authentication", level="WARNING") as logs:
            response = self.client.post(
                PREVIEW,
                data="{}",
                content_type="application/json",
                HTTP_ORIGIN="https://evil.example",
            )
        self.assertEqual(response.status_code, 403, response.content[:300])
        joined = "\n".join(logs.output)
        self.assertIn("auth_csrf_denied", joined)
        self.assertIn("auth=session", joined)
        self.assertIn("path=/api/calculator/public-preview/", joined)

    def test_wrong_proof_from_untrusted_origin_still_blocked(self):
        response = self.client.post(
            PREVIEW,
            data="{}",
            content_type="application/json",
            HTTP_X_CSRFTOKEN="y" * 43,
            HTTP_ORIGIN="https://evil.example",
        )
        self.assertEqual(response.status_code, 403, response.content[:300])

    def test_auth_me_carries_cors_header_for_frontend_origin(self):
        response = self.client.get("/api/auth/me/", HTTP_ORIGIN="https://printy.ke")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "https://printy.ke")

    def test_preflight_carries_cors_header(self):
        response = self.client.options(
            "/api/auth/me/",
            HTTP_ORIGIN="https://printy.ke",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="x-csrftoken,content-type",
        )
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "https://printy.ke")
