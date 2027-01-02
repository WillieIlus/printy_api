"""HTTP surface for the realtime layer.

``GET /api/me/events/`` — Server-Sent Events stream of the signed-in user's
notifications, chat messages, read receipts and typing signals. One open
connection per tab replaces the 8-second ``me/changes/`` poll; the poll
stays as the fallback when the stream cannot connect.

``POST|GET /api/me/chats/<conversation>/typing/`` — typing heartbeats.
Conversation keys are the ones ``me/contacts/`` already uses:
``quote:<id>``, ``job:<id>:client``, ``job:<id>:printer``.
"""

from __future__ import annotations

import logging
import time

from django.conf import settings
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import presence
from jobs.messaging import AUDIENCE_CLIENT, AUDIENCE_PRINTER, manager_for_job, printer_for_job
from jobs.models import ManagedJob
from quotes.models import QuoteRequest
from realtime import events, typing

logger = logging.getLogger(__name__)


class EventStreamRenderer(JSONRenderer):
    """Negotiation-only renderer with the SSE media type.

    The success path returns a plain ``StreamingHttpResponse`` whose
    ``Content-Type`` is set explicitly, so this renderer only backs
    negotiated error/serialized bodies (e.g. a 401 rendered for an
    ``Accept: text/event-stream`` client). Subclassing JSONRenderer keeps
    that error rendering valid.
    """

    media_type = "text/event-stream"
    format = "sse"


class EventStreamView(APIView):
    """The signed-in user's live event stream (SSE).

    Opening the stream counts as presence, exactly like a poll did, and a
    heartbeat touch every ``PRINTY_SSE_HEARTBEAT_SECONDS`` keeps it true
    for as long as the tab stays open.

    Both native ``EventSource`` (``Accept: text/event-stream``) and the
    fetch-based client (``Accept: application/json``) must pass content
    negotiation; otherwise DRF rejects the stream request with 406 before
    the permission check runs.
    """

    permission_classes = [IsAuthenticated]
    renderer_classes = [EventStreamRenderer, JSONRenderer]

    def get(self, request):
        user = request.user
        presence.touch(user)
        heartbeat = int(getattr(settings, "PRINTY_SSE_HEARTBEAT_SECONDS", 15))

        def stream():
            last_touch = 0.0
            for frame in events.iter_user_events(user.pk, heartbeat_seconds=heartbeat):
                now = time.monotonic()
                if now - last_touch >= heartbeat:
                    last_touch = now
                    presence.touch(user)
                yield frame

        response = StreamingHttpResponse(stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


def _try_pk(raw: str):
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise Http404("Unknown conversation.")


def conversation_recipients(request, conversation: str) -> list[int]:
    """The OTHER participant ids for a conversation the viewer belongs to.

    Raises Http404 for unknown conversations and PermissionDenied (403) when
    the viewer is not one of the two people in it. Admins may read job
    bundles but do not take part in chats, so they are not recipients here.
    """
    from rest_framework.exceptions import PermissionDenied

    user = request.user
    parts = (conversation or "").split(":")
    people = []

    if len(parts) == 2 and parts[0] == "quote":
        quote_request = get_object_or_404(QuoteRequest, pk=_try_pk(parts[1]))
        from api.chat_views import request_client, request_manager

        people = [request_client(quote_request), request_manager(quote_request)]
    elif len(parts) == 3 and parts[0] == "job" and parts[2] in (AUDIENCE_CLIENT, AUDIENCE_PRINTER):
        job = get_object_or_404(ManagedJob, pk=_try_pk(parts[1]))
        if parts[2] == AUDIENCE_CLIENT:
            people = [job.client, manager_for_job(job)]
        else:
            people = [printer_for_job(job), manager_for_job(job)]
    else:
        raise Http404("Unknown conversation.")

    member_ids = {person.pk for person in people if person is not None}
    if user.pk not in member_ids and not user.is_superuser:
        raise PermissionDenied("You are not part of this conversation.")
    return [pk for pk in member_ids if pk != user.pk]


class ChatTypingView(APIView):
    """POST a typing heartbeat; GET who is typing right now."""

    permission_classes = [IsAuthenticated]

    def post(self, request, conversation):
        recipients = conversation_recipients(request, conversation)
        is_typing = bool(request.data.get("typing"))
        typing.notify_typing(conversation, request.user.pk, recipients, is_typing)
        return Response({"conversation": conversation, "typing": is_typing})

    def get(self, request, conversation):
        conversation_recipients(request, conversation)
        return Response(
            {
                "conversation": conversation,
                "typing_user_ids": typing.typing_user_ids(
                    conversation, exclude_user_id=request.user.pk
                ),
            }
        )
