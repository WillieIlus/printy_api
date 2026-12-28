"""Speed carry-through (row 8): notifications, quote detail, share and public quote.

The chosen speed and timeline must survive quote -> share -> public quote -> job
without leaking shop identity or cost/margin fields to the wrong audience.
"""

import json
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import User
from api.quote_serializers import QuoteDetailSerializer
from notifications.models import Notification
from notifications.rendering import render_notification
from pricing.models import SpeedTier
from quotes.choices import QuoteStatus
from quotes.models import Quote, QuoteRequest, QuoteShareLink
from shops.models import Shop


SPEED_SNAPSHOT = {
    "speed": {
        "key": "faster",
        "label": "Faster +50%",
        "turnaround_hours": 24,
        "ready_by": "2026-12-30T10:00:00+00:00",
        "ready_label": "Ready in about 24 working hours",
        "surcharge_percent": 50,
        "tier": {"key": "faster", "label": "Faster +50%"},
    },
    "speed_options": [
        {
            "key": "standard",
            "label": "Standard",
            "price": "1500.00",
            "production_total": "1000.00",
            "surcharge_percent": 0,
            "turnaround_hours": 48,
            "tier": {"key": "standard", "label": "Standard"},
        },
        {
            "key": "faster",
            "label": "Faster +50%",
            "price": "2250.00",
            "production_total": "1500.00",
            "surcharge_percent": 50,
            "turnaround_hours": 24,
            "tier": {"key": "faster", "label": "Faster +50%"},
        },
    ],
    "production_total": "1000.00",
    "cost_breakdown": {"secret_margin": "900.00"},
}


class SpeedSpeedFixtureMixin:
    def _setup_actors(self):
        self.api = APIClient()
        self.manager = User.objects.create_user(
            email="speed-mgr@test.com",
            password="pass12345",
            role=User.Role.PARTNER,
            name="Speed Manager",
        )
        self.buyer = User.objects.create_user(
            email="speed-buyer@test.com",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Speed Buyer",
        )
        self.shop_owner = User.objects.create_user(
            email="speed-shop@test.com",
            password="pass12345",
            role=User.Role.PRODUCTION,
            name="Speed Shop Owner",
        )
        self.shop = Shop.objects.create(
            owner=self.shop_owner,
            name="Hidden Speed Press",
            slug="hidden-speed-press",
            is_active=True,
            is_public=True,
            standard_turnaround_hours=4,
        )
        SpeedTier.objects.get_or_create(
            key="standard",
            defaults={
                "label": "Standard",
                "multiplier": Decimal("1.000"),
                "target_turnaround_hours": {"default": 48},
                "sort_order": 10,
            },
        )
        SpeedTier.objects.get_or_create(
            key="faster",
            defaults={
                "label": "Faster",
                "multiplier": Decimal("1.500"),
                "target_turnaround_hours": {"default": 24},
                "sort_order": 20,
            },
        )

    def _request(self, *, status=QuoteStatus.SUBMITTED, reference="QR-SPEED-0001"):
        return QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Speed Buyer",
            customer_email="speed-buyer@test.com",
            customer_phone="+254700111222",
            request_reference=reference,
            status=status,
            request_snapshot={"request_snapshot": {"quantity": 250}},
        )

    def _quote(self, request, **overrides):
        values = {
            "quote_request": request,
            "shop": self.shop,
            "created_by": self.manager,
            "status": Quote.SENT,
            "total": Decimal("2250.00"),
            "response_snapshot": json.loads(json.dumps(SPEED_SNAPSHOT)),
            "expires_at": timezone.now() + timedelta(days=3),
            "estimated_ready_at": timezone.now() + timedelta(hours=24),
            "human_ready_text": "Ready in about 24 working hours",
        }
        values.update(overrides)
        return Quote.objects.create(**values)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SpeedChangeNotificationTests(SpeedSpeedFixtureMixin, TestCase):
    def setUp(self):
        self._setup_actors()
        self.request = self._request()

    def _post_speed(self, *, standard, tiers):
        self.api.force_authenticate(self.shop_owner)
        return self.api.post(
            "/api/pricing/shop-speed-settings/",
            {"shop": self.shop.id, "standard_turnaround_hours": standard, "tiers": tiers},
            format="json",
        )

    def test_speed_change_notification_is_rendered_without_shop_identity(self):
        response = self._post_speed(
            standard=6,
            tiers=[{"key": "faster", "enabled": True, "hours": 12}],
        )
        self.assertEqual(response.status_code, 200, response.content)
        note = Notification.objects.get(user=self.buyer, notification_type=Notification.QUOTE_SPEED_CHANGED)
        self.assertEqual(note.template_key, "quote_speed_changed")
        self.assertEqual(note.params["standard_turnaround_hours"], 6)
        self.assertEqual(note.params["reference"], "QR-SPEED-0001")
        self.assertNotIn("Hidden Speed Press", note.message)

        rendered = render_notification(note, user=self.buyer)
        body = " ".join(segment["text"] for segment in rendered["body"])
        self.assertEqual(rendered["title"], "Speed options changed")
        self.assertIn("Standard turnaround is now 6 working hours.", body)
        self.assertIn("Faster (12 working hours)", body)
        self.assertIn("QR-SPEED-0001", body)
        self.assertNotIn("Hidden Speed Press", body)
        self.assertNotIn("speed-shop@test.com", body)

    def test_each_speed_change_notifies_again_and_only_open_requests(self):
        closed = self._request(status=QuoteStatus.CANCELLED, reference="QR-SPEED-CLOSED")
        self.assertEqual(self._post_speed(standard=6, tiers=[]).status_code, 200)
        self.assertEqual(self._post_speed(standard=8, tiers=[]).status_code, 200)
        rows = Notification.objects.filter(user=self.buyer, notification_type=Notification.QUOTE_SPEED_CHANGED)
        self.assertEqual(rows.count(), 2)
        self.assertFalse(
            Notification.objects.filter(
                user=self.buyer, notification_type=Notification.QUOTE_SPEED_CHANGED, quote_request=closed
            ).exists()
        )
        latest = rows.order_by("-id").first()
        body = " ".join(seg["text"] for seg in render_notification(latest, user=self.buyer)["body"])
        self.assertIn("Standard turnaround is now 8 working hours.", body)
        self.assertIn("No faster options are offered", body)

    def test_unchanged_speed_save_does_not_notify(self):
        self.assertEqual(self._post_speed(standard=4, tiers=[]).status_code, 200)
        self.assertFalse(
            Notification.objects.filter(user=self.buyer, notification_type=Notification.QUOTE_SPEED_CHANGED).exists()
        )


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SpeedProjectionSerializationTests(SpeedSpeedFixtureMixin, TestCase):
    def setUp(self):
        self._setup_actors()
        self.request = self._request()
        self.quote = self._quote(self.request)
        self.link = QuoteShareLink.objects.create(
            quote=self.quote,
            token="speed-share-token-1234567890",
            expires_at=timezone.now() + timedelta(days=30),
            created_by=self.manager,
        )

    def _serialize(self, user):
        request = APIRequestFactory().get("/api/quotes/1/")
        request.user = user
        return QuoteDetailSerializer(self.quote, context={"request": request}).data

    def test_quote_detail_carries_buyer_safe_speed_and_hides_margin_from_shop(self):
        buyer_data = self._serialize(self.buyer)
        self.assertEqual(buyer_data["speed"]["key"], "faster")
        self.assertEqual(buyer_data["speed"]["label"], "Faster +50%")
        self.assertEqual([row["key"] for row in buyer_data["speed_options"]], ["standard", "faster"])
        buyer_blob = json.dumps(buyer_data, default=str)
        self.assertNotIn("production_total", buyer_blob)
        self.assertNotIn("secret_margin", buyer_blob)

        shop_data = self._serialize(self.shop_owner)
        self.assertEqual(shop_data["speed"]["key"], "faster")
        self.assertEqual(shop_data["speed_options"], [])
        shop_blob = json.dumps(shop_data, default=str)
        self.assertNotIn("secret_margin", shop_blob)
        self.assertNotIn("2250.00", json.dumps(shop_data["speed"], default=str))

    def test_public_share_and_token_carry_speed_but_strip_it_when_expired(self):
        self.api.force_authenticate(user=None)
        share = self.api.get(f"/api/share/{self.link.token}/")
        self.assertEqual(share.status_code, 200, share.content)
        self.assertEqual(share.json()["speed"]["key"], "faster")
        self.assertEqual(share.json()["speed"]["label"], "Faster +50%")
        self.assertNotIn("production_total", share.content.decode())
        self.assertNotIn("Hidden Speed Press", share.content.decode())

        token = self.api.get(f"/api/q/{self.link.token}/")
        self.assertEqual(token.status_code, 200, token.content)
        body = token.json()
        self.assertEqual(body["speed"]["key"], "faster")
        self.assertEqual([row["key"] for row in body["speed_options"]], ["standard", "faster"])
        blob = token.content.decode()
        self.assertNotIn("production_total", blob)
        self.assertNotIn("Hidden Speed Press", blob)
        self.assertNotIn("2250.00", json.dumps(body["speed"], default=str))
        self.assertIn("no-store", token.get("Cache-Control", ""))

        QuoteShareLink.objects.filter(pk=self.link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        expired = self.api.get(f"/api/q/{self.link.token}/")
        self.assertEqual(expired.status_code, 200, expired.content)
        expired_body = expired.json()
        self.assertEqual(expired_body["state"], "expired")
        self.assertIsNone(expired_body["speed"])
        self.assertEqual(expired_body["speed_options"], [])
        self.assertEqual(expired_body["items"], [])
        self.assertIsNone(expired_body["price"]["amount"])
