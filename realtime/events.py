"""Redis pub/sub event bus, one channel per user.

``publish(user_id, type, payload)`` is fire-and-forget and never raises into
the caller: a chat send or a payment must not fail because the realtime bus
is down. ``iter_user_events`` feeds the SSE stream (``GET /api/me/events/``);
when Redis is unavailable it yields heartbeats only and the frontend's
polling fallback carries the data.

Channels: ``printy:events:<user_id>``. Event envelope::

    {"type": "notification"|"message"|"read"|"typing"|"changed",
     "payload": {...}, "sent_at": "<iso>"}
"""

from __future__ import annotations

import json
import logging
import time

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

CHANNEL_PREFIX = "printy:events:"

_client = None
_client_url = None


def _get_client():
    """The shared redis-py client, or ``None`` when REDIS_URL is not set."""
    global _client, _client_url
    url = getattr(settings, "REDIS_URL", "") or ""
    if not url:
        return None
    if _client is None or _client_url != url:
        import redis

        _client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=30,
            health_check_interval=15,
        )
        _client_url = url
    return _client


def user_channel(user_id) -> str:
    return f"{CHANNEL_PREFIX}{int(user_id)}"


def publish(user_id, event_type: str, payload: dict | None = None) -> bool:
    """Publish one event to one user's channel. Returns True when sent."""
    if user_id is None:
        return False
    client = _get_client()
    if client is None:
        return False
    event = {
        "type": event_type,
        "payload": payload or {},
        "sent_at": timezone.now().isoformat(),
    }
    try:
        client.publish(user_channel(user_id), json.dumps(event))
        return True
    except Exception:  # noqa: BLE001 - realtime must never break the caller
        logger.warning(
            "Realtime publish failed user=%s type=%s", user_id, event_type, exc_info=True
        )
        return False


def publish_many(user_ids, event_type: str, payload: dict | None = None) -> int:
    """Publish to several users; returns how many publishes succeeded."""
    sent = 0
    for user_id in dict.fromkeys(user_ids or []):  # de-dupe, keep order
        if user_id is not None and publish(user_id, event_type, payload):
            sent += 1
    return sent


def _subscribe(client, user_id):
    pubsub = client.pubsub(ignore_subscribe_messages=True)
    pubsub.subscribe(user_channel(user_id))
    return pubsub


def iter_user_events(user_id, *, heartbeat_seconds: int = 15, deadline: float | None = None):
    """Yield SSE frames for one user: ``:ok``, events, ``: heartbeat``.

    ``deadline`` (a ``time.monotonic()`` value) exists for tests; production
    streams run until the client disconnects (GeneratorExit closes the
    pubsub) or Redis answering stops, in which case heartbeats continue so
    the browser holds the connection and the polling fallback can take over
    cleanly on reconnect.
    """
    yield ":ok\n\n"
    client = _get_client()
    pubsub = None
    logged_failure = False
    try:
        if client is not None:
            try:
                pubsub = _subscribe(client, user_id)
            except Exception:  # noqa: BLE001
                logger.warning("Realtime subscribe failed user=%s", user_id, exc_info=True)
                pubsub = None
        last_heartbeat = time.monotonic()
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return
            message = None
            if pubsub is not None:
                try:
                    message = pubsub.get_message(timeout=1.0)
                except Exception:  # noqa: BLE001 - degrade to heartbeats
                    if not logged_failure:
                        logger.warning(
                            "Realtime stream interrupted user=%s; heartbeats only",
                            user_id,
                            exc_info=True,
                        )
                        logged_failure = True
                    try:
                        pubsub.close()
                    except Exception:  # noqa: BLE001
                        pass
                    pubsub = None
            if message and message.get("type") == "message":
                try:
                    event = json.loads(message["data"])
                except (TypeError, ValueError):
                    continue
                last_heartbeat = time.monotonic()
                yield f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n"
                continue
            if time.monotonic() - last_heartbeat >= max(1, heartbeat_seconds):
                last_heartbeat = time.monotonic()
                yield ": heartbeat\n\n"
    finally:
        if pubsub is not None:
            try:
                pubsub.close()
            except Exception:  # noqa: BLE001
                pass
