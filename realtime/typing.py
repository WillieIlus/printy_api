"""Typing indicators: ephemeral Redis hashes, zero database writes.

One hash per conversation (``printy:typing:<conversation>``) mapping
``user_id -> epoch seconds``. Each keystroke heartbeat refreshes the field
and the hash TTL (``PRINTY_TYPING_TTL_SECONDS``, default 5s); readers drop
entries older than the read window, so a closed tab stops showing "typing"
within seconds. The same heartbeat also publishes a ``typing`` event to the
other participants so open chats update instantly without polling.
"""

from __future__ import annotations

import logging
import time

from django.conf import settings

from realtime import events

logger = logging.getLogger(__name__)

KEY_PREFIX = "printy:typing:"


def _ttl_seconds() -> int:
    return int(getattr(settings, "PRINTY_TYPING_TTL_SECONDS", 5))


def _key(conversation: str) -> str:
    return f"{KEY_PREFIX}{conversation}"


def set_typing(conversation: str, user_id, is_typing: bool) -> None:
    client = events._get_client()
    if client is None or user_id is None:
        return
    try:
        if is_typing:
            client.hset(_key(conversation), str(int(user_id)), int(time.time()))
            client.expire(_key(conversation), _ttl_seconds())
        else:
            client.hdelete(_key(conversation), str(int(user_id)))
    except Exception:  # noqa: BLE001 - indicators are best-effort
        logger.warning("Typing state write failed conversation=%s", conversation, exc_info=True)


def typing_user_ids(conversation: str, *, exclude_user_id=None) -> list[int]:
    """Who is typing in this conversation right now (freshest last)."""
    client = events._get_client()
    if client is None:
        return []
    try:
        raw = client.hgetall(_key(conversation)) or {}
    except Exception:  # noqa: BLE001
        logger.warning("Typing state read failed conversation=%s", conversation, exc_info=True)
        return []
    # Entries live for the hash TTL; the read window is a second tighter so
    # a stale field never flashes after its sender stopped heartbeating.
    window = max(1, _ttl_seconds() - 1)
    now = time.time()
    fresh = []
    for user_id, stamp in raw.items():
        try:
            user_id_int = int(user_id)
            age = now - float(stamp)
        except (TypeError, ValueError):
            continue
        if exclude_user_id is not None and user_id_int == int(exclude_user_id):
            continue
        if age <= window:
            fresh.append((float(stamp), user_id_int))
    fresh.sort()
    return [user_id for _, user_id in fresh]


def notify_typing(conversation: str, sender_id, recipient_ids, is_typing: bool) -> None:
    """Record the heartbeat and fan a ``typing`` event out to the others."""
    set_typing(conversation, sender_id, is_typing)
    others = [uid for uid in (recipient_ids or []) if uid is not None and uid != sender_id]
    events.publish_many(
        others,
        "typing",
        {
            "conversation": conversation,
            "user_id": sender_id,
            "typing": bool(is_typing),
        },
    )
