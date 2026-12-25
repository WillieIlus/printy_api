"""Who is on Printy right now.

Kept in the shared cache only: no table, no migration, nothing to clean up. An
open Printy tab holds the ``/api/me/events/`` stream (or, when that cannot
connect, polls ``/api/me/changes/`` every few seconds), and either request
marks the person as here. Losing the cache just means everyone looks away until
their next request.
"""

from __future__ import annotations

from datetime import datetime

from django.core.cache import cache
from django.utils import timezone

ONLINE_SECONDS = 45
_KEEP_SECONDS = 7 * 24 * 60 * 60


def _key(user_id) -> str:
    return f"presence:{user_id}"


def touch(user) -> None:
    if getattr(user, "pk", None):
        cache.set(_key(user.pk), timezone.now().isoformat(), _KEEP_SECONDS)


def last_seen(user_ids) -> dict[int, datetime]:
    """Last request time per user id; people not seen this week are left out."""
    ids = {int(user_id) for user_id in user_ids if user_id}
    found = cache.get_many([_key(user_id) for user_id in ids])
    return {
        user_id: datetime.fromisoformat(found[_key(user_id)])
        for user_id in ids
        if _key(user_id) in found
    }


def is_online(seen_at) -> bool:
    return seen_at is not None and (timezone.now() - seen_at).total_seconds() <= ONLINE_SECONDS
