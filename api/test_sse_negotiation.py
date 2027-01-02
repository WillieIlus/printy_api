"""Content-negotiation regression for the SSE stream.

Native EventSource sends ``Accept: text/event-stream``. DRF content
negotiation runs before permission checks, so without a matching renderer the
stream endpoint answered 406 even to unauthenticated callers. The view must
accept both ``text/event-stream`` and the fetch client's
``application/json`` and let auth/streaming handle the rest.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

EVENTS_URL = "/api/me/events/"

pytestmark = pytest.mark.django_db


def test_event_stream_accept_is_not_406_when_anonymous():
    client = APIClient()
    response = client.get(EVENTS_URL, HTTP_ACCEPT="text/event-stream")

    # Negotiation succeeds; auth then rejects (401/403), never 406.
    assert response.status_code in (401, 403)
    assert response.status_code != 406


def test_json_accept_still_negotiates_for_the_fetch_client():
    client = APIClient()
    response = client.get(EVENTS_URL, HTTP_ACCEPT="application/json")
    assert response.status_code in (401, 403)
    assert response.status_code != 406


def test_authenticated_stream_responds_with_event_stream_content_type():
    user = get_user_model().objects.create_user(
        email="sse-negotiation@example.com",
        password="Correct-Horse-1",
    )
    client = APIClient()
    client.force_authenticate(user=user)

    # Do NOT consume response.streaming_content: the Redis-backed generator
    # is long-lived. Status + headers are available immediately.
    response = client.get(EVENTS_URL, HTTP_ACCEPT="text/event-stream")

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/event-stream")
    assert response["Cache-Control"] == "no-cache"
    assert response["X-Accel-Buffering"] == "no"
