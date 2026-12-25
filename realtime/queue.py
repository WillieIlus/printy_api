"""A small Redis-backed task queue (the async worker's broker).

Lists for immediate work, a sorted set for delayed retries/schedules, and a
dead-letter list for tasks that exhausted their attempts. ``enqueue`` never
raises into the caller and returns ``None`` when Redis is unavailable, so
callers can fall back to doing the work inline (or on a thread) exactly as
they did before the queue existed.

Handlers register by name (see ``realtime/handlers.py``) and receive the
payload dict. A handler that raises gets exponential-backoff retries
(60s, 120s, 240s, capped at 10 minutes) up to
``settings.PRINTY_TASK_MAX_ATTEMPTS`` attempts, then the task lands in the
dead-letter list with its error for an operator to inspect.
"""

from __future__ import annotations

import json
import logging
import time
import uuid

from django.conf import settings

from realtime import events

logger = logging.getLogger(__name__)

QUEUE_KEY = "printy:tasks"
DELAYED_KEY = "printy:tasks:delayed"
DEAD_KEY = "printy:tasks:dead"

HANDLERS: dict[str, object] = {}
_handlers_loaded = False


def register(name: str):
    """Decorator: register ``func(payload)`` as the handler for ``name``."""

    def decorator(func):
        HANDLERS[name] = func
        return func

    return decorator


def _ensure_handlers() -> None:
    global _handlers_loaded
    if not _handlers_loaded:
        _handlers_loaded = True
        from realtime import handlers  # noqa: F401 - importing registers them


def enabled() -> bool:
    """Queue usable right now: opted in via settings and Redis reachable."""
    return bool(getattr(settings, "REALTIME_QUEUE_ENABLED", False)) and events._get_client() is not None


def _max_attempts() -> int:
    return int(getattr(settings, "PRINTY_TASK_MAX_ATTEMPTS", 3))


def _backoff_seconds(attempts: int) -> int:
    return min(60 * (2 ** max(0, attempts - 1)), 600)


def enqueue(name: str, payload: dict | None = None, *, delay_seconds: int = 0) -> str | None:
    """Queue ``name`` with ``payload``; returns the task id, or None if Redis is down."""
    client = events._get_client()
    if client is None:
        return None
    task = {
        "id": uuid.uuid4().hex,
        "name": name,
        "payload": payload or {},
        "attempts": 0,
        "enqueued_at": time.time(),
    }
    try:
        raw = json.dumps(task)
        if delay_seconds and delay_seconds > 0:
            client.zadd(DELAYED_KEY, {raw: time.time() + delay_seconds})
        else:
            client.rpush(QUEUE_KEY, raw)
    except Exception:  # noqa: BLE001 - callers fall back to inline behaviour
        logger.warning("Task enqueue failed name=%s", name, exc_info=True)
        return None
    return task["id"]


def promote_due() -> int:
    """Move every delayed task whose time has come onto the main list."""
    client = events._get_client()
    if client is None:
        return 0
    try:
        due = client.zrangebyscore(DELAYED_KEY, 0, time.time()) or []
        if not due:
            return 0
        pipe = client.pipeline()
        for raw in due:
            pipe.rpush(QUEUE_KEY, raw)
            pipe.zrem(DELAYED_KEY, raw)
        pipe.execute()
        return len(due)
    except Exception:  # noqa: BLE001
        logger.warning("Task promotion failed", exc_info=True)
        return 0


def _dead_letter(task: dict, error: str) -> None:
    client = events._get_client()
    if client is None:
        return
    task = {**task, "dead_at": time.time(), "error": error[:500]}
    try:
        client.rpush(DEAD_KEY, json.dumps(task))
    except Exception:  # noqa: BLE001
        logger.warning("Dead-letter write failed task=%s", task.get("id"), exc_info=True)


def process_one(*, block_timeout: int = 5) -> bool:
    """Run one task. Returns False when no task was available in time."""
    _ensure_handlers()
    client = events._get_client()
    if client is None:
        return False
    promote_due()
    try:
        item = client.blpop(QUEUE_KEY, timeout=block_timeout)
    except Exception:  # noqa: BLE001
        logger.warning("Task pop failed", exc_info=True)
        return False
    if not item:
        return False
    try:
        task = json.loads(item[1])
    except (TypeError, ValueError):
        logger.warning("Dropping malformed task payload")
        return True
    handler = HANDLERS.get(task.get("name", ""))
    if handler is None:
        _dead_letter(task, f"unknown task {task.get('name')!r}")
        return True
    try:
        handler(task.get("payload") or {})
    except Exception as exc:  # noqa: BLE001 - retry bookkeeping below
        task["attempts"] = int(task.get("attempts") or 0) + 1
        if task["attempts"] > _max_attempts():
            logger.error(
                "Task %s (%s) dead-lettered after %s attempts: %s",
                task.get("id"), task.get("name"), task["attempts"], exc,
            )
            _dead_letter(task, str(exc))
        else:
            delay = _backoff_seconds(task["attempts"])
            logger.warning(
                "Task %s (%s) failed attempt %s; retrying in %ss: %s",
                task.get("id"), task.get("name"), task["attempts"], delay, exc,
            )
            try:
                client.zadd(DELAYED_KEY, {json.dumps(task): time.time() + delay})
            except Exception:  # noqa: BLE001
                _dead_letter(task, str(exc))
    return True


def process_available(*, limit: int = 1000) -> int:
    """Drain currently-queued work (used by ``--once``); returns tasks run."""
    ran = 0
    while ran < limit and process_one(block_timeout=1):
        ran += 1
    return ran
