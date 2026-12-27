"""Gunicorn config for the Printy API (see docs/REALTIME.md).

Why threaded workers: the SSE stream ``GET /api/me/events/`` holds its
connection open indefinitely (one per browser tab). With the old default
(``--workers 2``, sync class, one thread each) a single open stream pins
a whole worker, so two tabs could starve the entire API. The ``gthread``
class gives each worker a thread pool: a stream occupies one thread
while the rest keep serving requests.

Sizing: 2 workers x 32 threads = up to 64 concurrent long-lived streams
plus normal API traffic. Raise ``PRINTY_GUNICORN_THREADS`` if tab counts
grow; threads are cheap next to the alternative (a process per stream).

``timeout = 0`` disables gunicorn's worker-kill timer on purpose: SSE
threads legitimately run for hours (client reconnects itself; nginx is
configured with ``proxy_read_timeout 3600`` and buffering off). Hung
*request* threads are still bounded by Django/DB timeouts, and a wedged
worker process is recycled by systemd restart on deploy.
"""

import os


def _int_env(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


bind = os.environ.get("PRINTY_GUNICORN_BIND", "127.0.0.1:8000")
workers = _int_env("PRINTY_GUNICORN_WORKERS", 2)
worker_class = "gthread"
threads = _int_env("PRINTY_GUNICORN_THREADS", 32)
timeout = _int_env("PRINTY_GUNICORN_TIMEOUT", 0)
graceful_timeout = 30
keepalive = 2
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("PRINTY_GUNICORN_LOGLEVEL", "info")
