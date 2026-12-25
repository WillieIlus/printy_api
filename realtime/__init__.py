"""Realtime layer: Redis pub/sub events, typing indicators, task queue, locks.

Everything here sits on the shared cache/Redis that ``REDIS_URL`` already
configures. With no ``REDIS_URL`` (local dev) every helper degrades to a
no-op instead of raising, so the studio runs identically without Redis;
attach Redis in production and the features light up with no code change.
"""
