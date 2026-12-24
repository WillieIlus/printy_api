"""The shared cache on a real Redis, as in production.

Runs only when TEST_REDIS_URL is set (the PostgreSQL job in CI sets it).
"""

import os
from unittest import skipUnless

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts import presence
from accounts.models import User

REDIS_URL = os.environ.get("TEST_REDIS_URL", "")


@skipUnless(REDIS_URL, "TEST_REDIS_URL is not set")
@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": "printy-test",
        }
    }
)
class RedisCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(email="redis@example.test", password="pass12345")
        self.other = User.objects.create_user(email="away@example.test", password="pass12345")

    def test_values_and_expiry(self):
        cache.set("token", {"value": "abc"}, 60)
        self.assertEqual(cache.get("token"), {"value": "abc"})
        self.assertFalse(cache.add("token", "second", 60))
        cache.set("gone", 1, 0)
        self.assertIsNone(cache.get("gone"))

    def test_presence(self):
        presence.touch(self.user)
        seen = presence.last_seen([self.user.pk, self.other.pk])
        self.assertEqual(list(seen), [self.user.pk])
        self.assertTrue(presence.is_online(seen[self.user.pk]))

    def test_sign_in_limit_is_counted(self):
        client = APIClient()
        rates = {**settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"], "auth_login": "2/min"}
        with override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "DEFAULT_THROTTLE_RATES": rates}):
            answers = [
                client.post(
                    "/api/auth/login/", {"email": "redis@example.test", "password": "wrong"}, format="json"
                ).status_code
                for _ in range(3)
            ]
        self.assertNotIn(429, answers[:2])
        self.assertEqual(answers[2], 429)
