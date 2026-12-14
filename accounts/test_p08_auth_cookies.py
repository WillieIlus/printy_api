from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from allauth.account.models import EmailAddress
from rest_framework_simplejwt.tokens import RefreshToken


User = get_user_model()


def _make_user(email="buyer@example.com", password="Pass12345!", **extra):
    user = User.objects.create_user(email=email, password=password, name="Buyer", **extra)
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
    return user


@override_settings(
    AUTH_COOKIE_SECURE=False,  # test client is http
    AUTH_COOKIE_DOMAIN=None,
    AUTH_COOKIE_SAMESITE="Lax",
    AUTH_COOKIE_REFRESH_REUSE_WINDOW_SECONDS=30,
)
class P08AuthCookieTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.password = "Pass12345!"
        self.user = _make_user(password=self.password)

    def test_login_sets_httponly_cookies_and_no_tokens_in_body(self):
        res = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": self.password, "remember_me": True},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertNotIn("access", res.data)
        self.assertNotIn("refresh", res.data)
        self.assertIn("user", res.data)
        for name in ("__Host-printy-access", "__Secure-printy-refresh", "__Secure-printy-session"):
            self.assertIn(name, res.cookies)
        # access/refresh must be HttpOnly; hint must NOT be HttpOnly.
        self.assertTrue(res.cookies["__Host-printy-access"]["httponly"])
        self.assertTrue(res.cookies["__Secure-printy-refresh"]["httponly"])
        self.assertFalse(res.cookies["__Secure-printy-session"]["httponly"])
        # no JS-readable token cookie names
        self.assertNotIn("__Host-printy-access_token", res.cookies)
        self.assertNotIn("__Secure-printy-refresh_token", res.cookies)

    def test_cookie_auth_allows_protected_route(self):
        login = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": self.password},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        # client keeps cookies automatically
        me = self.client.get("/api/auth/me/")
        self.assertEqual(me.status_code, 200, me.content)
        self.assertEqual(me.data["email"], self.user.email)

    def test_refresh_rotates_cookies_and_keeps_session(self):
        login = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": self.password, "remember_me": True},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        first_refresh = self.client.cookies.get("__Secure-printy-refresh").value
        res = self.client.post("/api/auth/token/refresh/", {}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.data.get("ok"))
        self.assertEqual(res.data.get("user", {}).get("email"), self.user.email)
        self.assertIn("__Host-printy-access", res.cookies)
        self.assertIn("__Secure-printy-refresh", res.cookies)
        second_refresh = res.cookies["__Secure-printy-refresh"].value
        self.assertNotEqual(first_refresh, second_refresh)
        me = self.client.get("/api/auth/me/")
        self.assertEqual(me.status_code, 200, me.content)

    def test_two_concurrent_refreshes_do_not_log_out(self):
        # Simulate two tabs: both hold the same refresh cookie value (R1).
        login = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": self.password, "remember_me": True},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        r1 = login.cookies["__Secure-printy-refresh"].value

        tab_a = APIClient()
        tab_b = APIClient()
        tab_a.cookies["__Secure-printy-refresh"] = r1
        tab_a.cookies["__Secure-printy-session"] = "persistent"
        tab_b.cookies["__Secure-printy-refresh"] = r1
        tab_b.cookies["__Secure-printy-session"] = "persistent"

        res_a = tab_a.post("/api/auth/token/refresh/", {}, format="json")
        res_b = tab_b.post("/api/auth/token/refresh/", {}, format="json")

        self.assertEqual(res_a.status_code, 200, res_a.content)
        self.assertEqual(res_b.status_code, 200, res_b.content)
        # Both tabs end up with a working authenticated session.
        me_a = tab_a.get("/api/auth/me/")
        me_b = tab_b.get("/api/auth/me/")
        self.assertEqual(me_a.status_code, 200, me_a.content)
        self.assertEqual(me_b.status_code, 200, me_b.content)

    def test_logout_clears_cookies_and_blocks_refresh(self):
        login = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": self.password, "remember_me": True},
            format="json",
        )
        self.assertEqual(login.status_code, 200)
        refresh_before = self.client.cookies.get("__Secure-printy-refresh").value

        logout = self.client.post("/api/auth/logout/", {}, format="json")
        self.assertEqual(logout.status_code, 200, logout.content)
        # Cookies cleared (max-age 0 / empty value).
        self.assertEqual(self.client.cookies.get("__Host-printy-access").value, "")
        self.assertEqual(self.client.cookies.get("__Secure-printy-refresh").value, "")

        # Old refresh token cannot be used after logout.
        attacker = APIClient()
        attacker.cookies["__Secure-printy-refresh"] = refresh_before
        res = attacker.post("/api/auth/token/refresh/", {}, format="json")
        self.assertEqual(res.status_code, 401, res.content)

    def test_refresh_without_cookie_returns_401(self):
        res = self.client.post("/api/auth/token/refresh/", {}, format="json")
        self.assertEqual(res.status_code, 401, res.content)

    def test_bearer_fallback_still_works(self):
        # Backward-compat for non-browser callers.
        login = self.client.post(
            "/api/auth/login/",
            {"email": self.user.email, "password": self.password},
            format="json",
        )
        token = login.cookies["__Host-printy-access"].value
        c = APIClient()
        res = c.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(res.status_code, 200, res.content)


