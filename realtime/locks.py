"""Cross-worker idempotency locks on the shared cache.

``cache.add`` only sets when the key is absent, which makes it a mutex that
every gunicorn worker (and the task worker) honours at once — as long as the
cache is the shared Redis backend. On the per-process LocMemCache fallback
the lock still serialises inside one process, which is the best a single-
process dev setup can do; database guards (``select_for_update``,
idempotency keys) underneath remain the real safety net for money.

Locks are leases: they expire after ``timeout`` seconds so a crashed holder
can never wedge the feature, and release only deletes the key when the
caller's token still owns it.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager

from django.core.cache import cache


def acquire_lock(key: str, timeout: int = 30) -> str | None:
    """Take the lock; return its ownership token, or None when already held."""
    token = uuid.uuid4().hex
    try:
        if cache.add(key, token, timeout):
            return token
    except Exception:  # noqa: BLE001 - a cache outage must not block business flows
        return None
    return None


def release_lock(key: str, token: str | None) -> None:
    if not token:
        return
    try:
        if cache.get(key) == token:
            cache.delete(key)
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def distributed_lock(key: str, timeout: int = 30):
    """Yield True when the lock was acquired; always release on exit."""
    token = acquire_lock(key, timeout)
    try:
        yield token is not None
    finally:
        release_lock(key, token)
