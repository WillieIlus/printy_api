# Realtime, task queue and Redis-backed UX

Seven features share one foundation: the Redis instance `REDIS_URL` already
points the Django cache at. In production (`DEBUG=False`) that cache is
mandatory, so everything below is shared by every gunicorn worker. In local
dev without `REDIS_URL` every helper degrades to a no-op and the app behaves
exactly as before — attach Redis and the features light up, no code change.

| Feature | Where |
|---|---|
| Live updates (no 8s polling) | `GET /api/me/events/` SSE stream (`realtime/views.py`, `realtime/events.py`); `me/changes/` polling remains as fallback |
| Typing indicators + instant read receipts | `POST|GET /api/me/chats/<conversation>/typing/` (`realtime/typing.py`); `read` events from `mark_message(s)_read` |
| Async workers | Redis list queue (`realtime/queue.py`), handlers in `realtime/handlers.py`, worker `python manage.py run_task_worker` |
| Presence-aware matching | `accounts/services/manager_recommendation.py` (online managers rank first; `meta.online_managers`, per-manager `online`) |
| Hot-page caching | calculator config fingerprint cache (`services/pricing/calculator_config.py`), shop catalog cache (`PublicShopViewSet.catalog`), recommended managers (already cached) |
| Idempotency locks | `realtime/locks.py`; STK initiation, payout runs, auto-payout pass |
| Friendlier throttling | 429s carry `retry_after_seconds` + `Retry-After`; OTP cooldowns carry `retry_after_seconds` |

## Running the worker

Next to gunicorn (systemd/supervisor), one process is enough to start:

```
python manage.py run_task_worker --schedule
```

`--schedule` enqueues the recurring sweeps itself every cycle (payout pass
10 min, overdue flags hourly, email-outbox drain 2 min) as ordinary tasks.
Without `--schedule` it only drains what producers enqueue. `--once` drains
and exits (cron-friendly). Failed tasks retry with exponential backoff
(60s × 2^n, cap 10 min) up to `PRINTY_TASK_MAX_ATTEMPTS`, then land in the
Redis dead-letter list `printy:tasks:dead` with their error.

Enable producers with `PRINTY_REALTIME_QUEUE_ENABLED=true`. With it off,
emails/streams keep today's behaviour (threads, cron commands still work).

## SSE notes for the proxy

One open connection per tab. nginx must not buffer it:

```
location /api/me/events/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_buffering off;
    proxy_read_timeout 3600;
}
```

Gunicorn: each SSE connection holds a worker **thread** for as long as the
tab stays open. With the default sync class (1 thread per worker) a
handful of tabs would starve the whole API, so run threaded workers —
`deploy/gunicorn.conf.py` (2 workers × 32 `gthread` threads, `timeout=0`
because streams are legitimately long-lived) with the unit template in
`deploy/systemd/gunicorn.service`. **Apply this before deploying a
frontend build that opens the stream** (`startRealtime` in the SPA): one
EventSource per tab, auto-reconnecting. Verify after the switch: hold a
stream open (`curl -N` with a signed-in cookie jar) and confirm
`/api/auth/me/` still answers immediately. Heartbeats every
`PRINTY_SSE_HEARTBEAT_SECONDS` (15) also refresh presence, so an open tab
counts as online exactly like the old poll did.

## Settings (all env-driven, see `.env.example`)

- `PRINTY_REALTIME_QUEUE_ENABLED` — task-queue producers on/off.
- `PRINTY_SSE_HEARTBEAT_SECONDS` (15), `PRINTY_TYPING_TTL_SECONDS` (5).
- `PRINTY_TASK_MAX_ATTEMPTS` (3) — retries before dead-lettering.
- `PRINTY_CALC_CONFIG_CACHE_SECONDS` (300), `PRINTY_SHOP_CATALOG_CACHE_SECONDS` (120); `0` disables.

## Invariants worth knowing

- Money truth stays in Postgres. Redis holds only disposable state/events;
  losing it means indicators vanish and locks become per-process until the
  next request re-seeds them — never a wrong payment.
- Publishes are fire-and-forget after commit; a dead Redis cannot fail a
  chat send, a payment or a payout (the inbox/poll APIs stay authoritative).
- SMS retries never resend a redacted body (OTP codes are masked with `*`
  in stored deliveries; masked rows are skipped by design).
- The `me/changes/` poll endpoint is unchanged and remains the frontend's
  fallback whenever the stream cannot connect.
