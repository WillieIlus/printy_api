"""Realtime layer tests: events, typing, queue, locks, friendly throttles,
hot-page caching and presence-aware matching.

Redis is faked with a tiny in-memory stand-in (``FakeRedis``) patched in at
``realtime.events._get_client`` — the same seam the production code uses to
reach redis-py. The Django-cache locks run against the test LocMem cache,
which is exactly the shared-cache semantics they rely on in production.
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from collections import deque
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from realtime import events, locks, queue, typing


class FakePubSub:
    def __init__(self, client):
        self.client = client
        self.channels = []
        self.inbox = deque()

    def subscribe(self, channel):
        with self.client._cond:
            self.channels.append(channel)
            self.client._pubsubs.append(self)

    def get_message(self, timeout=0):
        deadline = time.monotonic() + (timeout or 0)
        with self.client._cond:
            while not self.inbox:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.client._cond.wait(timeout=remaining)
            return {"type": "message", "data": self.inbox.popleft()}

    def close(self):
        with self.client._cond:
            if self in self.client._pubsubs:
                self.client._pubsubs.remove(self)


class FakePipeline:
    def __init__(self, client):
        self.client = client
        self.ops = []

    def rpush(self, key, value):
        self.ops.append(("rpush", key, value))
        return self

    def zrem(self, key, member):
        self.ops.append(("zrem", key, member))
        return self

    def execute(self):
        for op, key, value in self.ops:
            if op == "rpush":
                self.client.rpush(key, value)
            else:
                self.client.zrem(key, value)
        self.ops = []
        return []


import threading


class FakeRedis:
    """publish/pubsub + hashes + lists + sorted sets, thread-safe enough."""

    def __init__(self):
        self._cond = threading.Condition()
        self._pubsubs = []
        self._lists = {}
        self._hashes = {}
        self._zsets = {}
        self.published = []  # (channel, data) log for assertions

    # pub/sub
    def publish(self, channel, data):
        with self._cond:
            self.published.append((channel, data))
            for pubsub in list(self._pubsubs):
                if channel in pubsub.channels:
                    pubsub.inbox.append(data)
            self._cond.notify_all()
        return 1

    def pubsub(self, ignore_subscribe_messages=True):
        return FakePubSub(self)

    # hashes
    def hset(self, key, field, value):
        with self._cond:
            self._hashes.setdefault(key, {})[field] = value

    def hgetall(self, key):
        with self._cond:
            return dict(self._hashes.get(key, {}))

    def hdelete(self, key, field):
        with self._cond:
            self._hashes.get(key, {}).pop(field, None)

    def expire(self, key, seconds):
        return True

    # lists
    def rpush(self, key, value):
        with self._cond:
            self._lists.setdefault(key, []).append(value)
            self._cond.notify_all()

    def blpop(self, key, timeout=0):
        deadline = time.monotonic() + (timeout or 0)
        with self._cond:
            while not self._lists.get(key):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)
            return (key, self._lists[key].pop(0))

    def llen(self, key):
        return len(self._lists.get(key, []))

    def lrange(self, key, start, stop):
        return list(self._lists.get(key, []))

    # sorted sets
    def zadd(self, key, mapping):
        with self._cond:
            zset = self._zsets.setdefault(key, {})
            for member, score in mapping.items():
                zset[member] = score

    def zrangebyscore(self, key, minimum, maximum):
        with self._cond:
            zset = self._zsets.get(key, {})
            return [
                member
                for member, score in sorted(zset.items(), key=lambda item: item[1])
                if minimum <= score <= maximum
            ]

    def zrem(self, key, member):
        with self._cond:
            self._zsets.get(key, {}).pop(member, None)

    def pipeline(self):
        return FakePipeline(self)


class RedisBackedTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.fake = FakeRedis()
        patcher = mock.patch.object(events, "_get_client", lambda: self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)


class EventsTests(RedisBackedTestCase):
    def test_publish_reaches_only_that_users_stream(self):
        # Pub/sub has no replay: publish only after the stream subscribed.
        timer = threading.Timer(
            0.3, lambda: events.publish(7, "message", {"conversation": "quote:3", "message_id": 9})
        )
        frames = []
        stream = events.iter_user_events(
            7, heartbeat_seconds=1, deadline=time.monotonic() + 2.5
        )
        frames.append(next(stream))  # ":ok"
        timer.start()
        frames.extend(stream)
        timer.join()
        self.assertEqual(frames[0], ":ok\n\n")
        event_frames = [f for f in frames if f.startswith("event: message")]
        self.assertEqual(len(event_frames), 1)
        payload = json.loads(event_frames[0].split("data: ", 1)[1])
        self.assertEqual(payload["payload"]["message_id"], 9)

        other_frames = list(
            events.iter_user_events(8, heartbeat_seconds=1, deadline=time.monotonic() + 1.2)
        )
        self.assertFalse(any(f.startswith("event:") for f in other_frames))

    def test_publish_without_redis_is_a_noop_not_an_error(self):
        with mock.patch.object(events, "_get_client", lambda: None):
            self.assertFalse(events.publish(7, "notification", {}))
            frames = list(
                events.iter_user_events(7, heartbeat_seconds=1, deadline=time.monotonic() + 1.2)
            )
        self.assertEqual(frames[0], ":ok\n\n")


class TypingTests(RedisBackedTestCase):
    def test_typing_roundtrip_excludes_self_and_stale(self):
        typing.set_typing("quote:5", 11, True)
        typing.set_typing("quote:5", 12, True)
        self.assertEqual(typing.typing_user_ids("quote:5"), [11, 12])
        self.assertEqual(typing.typing_user_ids("quote:5", exclude_user_id=11), [12])

        typing.set_typing("quote:5", 11, False)
        self.assertEqual(typing.typing_user_ids("quote:5"), [12])

        # A field heartbeated long ago is stale even if still in the hash.
        self.fake.hset("printy:typing:quote:5", "99", int(time.time()) - 3600)
        self.assertNotIn(99, typing.typing_user_ids("quote:5"))

    def test_notify_typing_publishes_to_the_other_person_only(self):
        typing.notify_typing("job:3:client", 21, [21, 22], True)
        channels = [channel for channel, _ in self.fake.published]
        self.assertEqual(channels, [events.user_channel(22)])
        payload = json.loads(self.fake.published[0][1])
        self.assertEqual(payload["type"], "typing")
        self.assertEqual(payload["payload"]["user_id"], 21)
        self.assertTrue(payload["payload"]["typing"])


class QueueTests(RedisBackedTestCase):
    def setUp(self):
        super().setUp()
        self.seen = []
        queue.HANDLERS["test.echo"] = lambda payload: self.seen.append(payload)

    def tearDown(self):
        queue.HANDLERS.pop("test.echo", None)
        queue.HANDLERS.pop("test.boom", None)
        super().tearDown()

    def test_enqueue_and_process(self):
        task_id = queue.enqueue("test.echo", {"hello": "world"})
        self.assertIsNotNone(task_id)
        self.assertTrue(queue.process_one(block_timeout=1))
        self.assertEqual(self.seen, [{"hello": "world"}])

    def test_failed_task_retries_with_delay_then_dead_letters(self):
        calls = {"count": 0}

        def boom(payload):
            calls["count"] += 1
            raise RuntimeError("provider down")

        queue.HANDLERS["test.boom"] = boom
        queue.enqueue("test.boom", {})
        self.assertTrue(queue.process_one(block_timeout=1))
        self.assertEqual(calls["count"], 1)
        # Parked in the delayed set, not lost.
        delayed = self.fake.zrangebyscore(queue.DELAYED_KEY, 0, time.time() + 3600)
        self.assertEqual(len(delayed), 1)
        self.assertEqual(json.loads(delayed[0])["attempts"], 1)

        # An exhausted task dead-letters instead of looping forever.
        exhausted = {
            "id": "x", "name": "test.boom", "payload": {}, "attempts": 99,
            "enqueued_at": time.time(),
        }
        self.fake.rpush(queue.QUEUE_KEY, json.dumps(exhausted))
        self.assertTrue(queue.process_one(block_timeout=1))
        dead = self.fake.lrange(queue.DEAD_KEY, 0, -1)
        self.assertEqual(len(dead), 1)
        self.assertIn("provider down", json.loads(dead[0])["error"])

    def test_enqueue_without_redis_returns_none(self):
        with mock.patch.object(events, "_get_client", lambda: None):
            self.assertIsNone(queue.enqueue("test.echo", {}))
            self.assertFalse(queue.enabled())


class LockTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_acquire_release_and_ownership(self):
        token = locks.acquire_lock("demo", timeout=30)
        self.assertIsNotNone(token)
        # Second acquire fails while held.
        self.assertIsNone(locks.acquire_lock("demo", timeout=30))
        # A non-owner cannot release it.
        locks.release_lock("demo", "someone-else")
        self.assertIsNone(locks.acquire_lock("demo", timeout=30))
        locks.release_lock("demo", token)
        self.assertIsNotNone(locks.acquire_lock("demo", timeout=30))

    def test_payout_run_duplicate_token_is_refused(self):
        from jobs.payout_run_services import execute_payout_run

        token = "test-token-123"
        cache.set(f"payout-run:{token}", "held", 300)
        result = execute_payout_run(idempotency_token=token)
        self.assertTrue(result.get("already_running"))
        self.assertEqual(result.get("outcomes"), [])

    def test_auto_payouts_skip_when_a_run_holds_the_lock(self):
        from jobs.auto_payouts import run_auto_payouts

        cache.set("auto-payouts:run", "held", 300)
        summary = run_auto_payouts()
        self.assertIn("skipped", summary)


class FriendlyThrottleTests(TestCase):
    def test_throttled_response_says_how_long_to_wait(self):
        from rest_framework.exceptions import Throttled

        from api.exception_handlers import api_exception_handler

        response = api_exception_handler(Throttled(wait=42.2), {"request": None, "view": None})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["code"], "THROTTLED")
        self.assertEqual(response.data["retry_after_seconds"], 43)
        self.assertIn("43 seconds", response.data["message"])
        self.assertEqual(response["Retry-After"], "43")

    def test_otp_throttled_carries_retry_seconds(self):
        from clients.models import ClientOtp
        from clients.services.otp import OtpThrottled, request_otp

        now = timezone.now()
        ClientOtp.objects.create(
            phone_normalized="254700000099",
            purpose=ClientOtp.Purpose.CLIENT_ACTIONS,
            code_hash="unused",
            expires_at=now + timedelta(minutes=10),
            last_sent_at=now,
        )
        with self.assertRaises(OtpThrottled) as raised:
            request_otp(phone_normalized="254700000099")
        self.assertIsNotNone(raised.exception.retry_after_seconds)
        self.assertGreaterEqual(raised.exception.retry_after_seconds, 1)
        self.assertLessEqual(raised.exception.retry_after_seconds, 60)


class StkInitiateLockTests(TestCase):
    def setUp(self):
        cache.clear()

    def _payment_stub(self):
        class _QS:
            def order_by(self, *args):
                return self

            def first(self):
                return None

        class _Related:
            def filter(self, **kwargs):
                return _QS()

        class _Payment:
            pk = 424242
            mpesa_stk_requests = _Related()

            def refresh_from_db(self, fields=None):
                pass

        return _Payment()

    def test_held_lock_blocks_a_second_initiation(self):
        from django.core.exceptions import ValidationError

        from payments import services as payment_services

        cache.set("stk-init:424242", "other-worker", 30)
        with mock.patch.object(
            payment_services, "_initiate_stk_push_locked", side_effect=AssertionError("must not run")
        ), mock.patch("time.sleep", lambda *_: None):
            with self.assertRaises(ValidationError):
                payment_services.initiate_stk_push(payment=self._payment_stub(), phone_number="254700000001")

    def test_free_lock_initiates_and_releases(self):
        from payments import services as payment_services

        sentinel = object()
        with mock.patch.object(
            payment_services, "_initiate_stk_push_locked", return_value=sentinel
        ) as locked:
            result = payment_services.initiate_stk_push(
                payment=self._payment_stub(), phone_number="254700000001"
            )
        self.assertIs(result, sentinel)
        locked.assert_called_once()
        self.assertIsNone(cache.get("stk-init:424242"))


class CalculatorConfigCacheTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_config_rebuilds_once_then_serves_from_cache(self):
        from services.pricing import calculator_config

        builds = {"count": 0}
        real_build = calculator_config._build_calculator_config

        def counting_build():
            builds["count"] += 1
            return real_build()

        with override_settings(PRINTY_CALC_CONFIG_CACHE_SECONDS=300), mock.patch.object(
            calculator_config, "_build_calculator_config", side_effect=counting_build
        ):
            first = calculator_config.get_calculator_config()
            second = calculator_config.get_calculator_config()
        self.assertEqual(builds["count"], 1)
        # LocMemCache pickles values, so equality (not identity) is the proof.
        self.assertEqual(first, second)


class PresenceMatchingTests(TestCase):
    def setUp(self):
        cache.clear()
        from accounts.models import User, UserProfile

        self.User = User

        def manager(email, name):
            user = User.objects.create_user(
                email=email,
                password="pass",
                role=User.Role.PARTNER,
                name=name,
                capability_overrides={"can_source_jobs": True, "can_manage_clients": True},
                partner_profile_enabled=True,
            )
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.manager_verified = True
            profile.broker_profile_active = True
            # _manager_snapshot treats capacity 0 as "cannot take work".
            profile.max_concurrent_jobs = 5
            profile.save(
                update_fields=[
                    "manager_verified", "broker_profile_active",
                    "max_concurrent_jobs", "updated_at",
                ]
            )
            return user

        self.older = manager("presence-older@example.com", "Older Manager")
        self.online = manager("presence-online@example.com", "Online Manager")

    def test_auto_assign_prefers_the_manager_who_is_online_now(self):
        from accounts import presence
        from accounts.services.manager_recommendation import auto_assign_manager

        # Nobody online: the older account wins the id tiebreak, as before.
        self.assertEqual(auto_assign_manager(product_type="business_card").id, self.older.id)

        # The other manager opens the app: they now win despite the later id.
        presence.touch(self.online)
        self.assertEqual(auto_assign_manager(product_type="business_card").id, self.online.id)


class ChatTypingViewTests(RedisBackedTestCase):
    def setUp(self):
        super().setUp()
        from accounts.models import User
        from quotes.models import QuoteRequest

        self.buyer = User.objects.create_user(
            email="typing-buyer@example.com", password="pass",
            role=User.Role.CLIENT, name="Typing Buyer",
        )
        self.manager = User.objects.create_user(
            email="typing-manager@example.com", password="pass",
            role=User.Role.PARTNER, name="Typing Manager",
        )
        self.outsider = User.objects.create_user(
            email="typing-outsider@example.com", password="pass",
            role=User.Role.CLIENT, name="Typing Outsider",
        )
        self.quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            status="quoted",
            customer_name="Typing Buyer",
            customer_email="typing-buyer@example.com",
            request_snapshot={"request_details": {}},
        )

    def api(self, user):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_typing_heartbeat_reaches_the_other_person(self):
        key = f"quote:{self.quote_request.id}"
        response = self.api(self.buyer).post(
            f"/api/me/chats/{key}/typing/", {"typing": True}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)

        response = self.api(self.manager).get(f"/api/me/chats/{key}/typing/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["typing_user_ids"], [self.buyer.pk])

        # The sender does not see their own indicator...
        response = self.api(self.buyer).get(f"/api/me/chats/{key}/typing/")
        self.assertEqual(response.data["typing_user_ids"], [])

        # ...and stopping flips it off immediately.
        self.api(self.buyer).post(f"/api/me/chats/{key}/typing/", {"typing": False}, format="json")
        response = self.api(self.manager).get(f"/api/me/chats/{key}/typing/")
        self.assertEqual(response.data["typing_user_ids"], [])

    def test_non_participant_is_refused_and_unknown_conversation_404s(self):
        key = f"quote:{self.quote_request.id}"
        response = self.api(self.outsider).post(
            f"/api/me/chats/{key}/typing/", {"typing": True}, format="json"
        )
        self.assertEqual(response.status_code, 403)

        response = self.api(self.buyer).get("/api/me/chats/quote:999999/typing/")
        self.assertEqual(response.status_code, 404)

        response = self.api(self.buyer).get("/api/me/chats/nonsense/typing/")
        self.assertEqual(response.status_code, 404)

    def test_signed_out_is_refused(self):
        from rest_framework.test import APIClient

        key = f"quote:{self.quote_request.id}"
        self.assertIn(
            APIClient().get(f"/api/me/chats/{key}/typing/").status_code, (401, 403)
        )


class NotifyPublishTests(TransactionTestCase):
    """notify() publishes after commit — TransactionTestCase so the
    on_commit callback actually runs (it never fires inside TestCase)."""

    def test_created_notification_publishes_to_recipient_channel(self):
        from accounts.models import User
        from notifications.models import Notification
        from notifications.services import notify

        fake = FakeRedis()
        user = User.objects.create_user(
            email="notify-publish@example.com", password="pass",
            role=User.Role.CLIENT, name="Notify Me",
        )
        with mock.patch.object(events, "_get_client", lambda: fake):
            notify(
                recipient=user,
                notification_type=Notification.JOB_MESSAGE_RECEIVED,
                message="New message on your job.",
                object_type="managed_job",
                object_id=5,
                dedupe=False,
            )
        channels = [channel for channel, _ in fake.published]
        self.assertEqual(channels, [events.user_channel(user.pk)])
        payload = json.loads(fake.published[0][1])
        self.assertEqual(payload["type"], "notification")
        self.assertEqual(payload["payload"]["object_type"], "managed_job")
        self.assertEqual(payload["payload"]["object_id"], 5)
