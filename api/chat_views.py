"""Chat extras: who the viewer is talking to, and read state for quote messages.

``GET me/contacts/`` returns the other person's photo and online state for every
job and quote conversation the viewer has. The messages themselves stay in
``api.job_messaging_views`` (jobs) and the quote responses (quotes).
"""

from __future__ import annotations

from django.db.models import Count, Q
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.presence import is_online, last_seen
from accounts.services.client_visibility import client_first_name, manager_can_see_client_identity
from common.media import absolute_media_url
from jobs.messaging import AUDIENCE_CLIENT, AUDIENCE_PRINTER, manager_for_job, printer_for_job
from jobs.models import ManagedJob
from quotes.messaging import mark_messages_read
from quotes.models import QuoteRequest, QuoteRequestMessage

_LIMIT = 200


def request_manager(quote_request):
    return quote_request.assigned_manager or quote_request.created_by_manager


def request_client(quote_request):
    """A request a manager typed in is "created by" the manager; the client is ``on_behalf_of``."""
    client = quote_request.on_behalf_of or quote_request.created_by
    manager = request_manager(quote_request)
    return None if client is not None and manager is not None and client.pk == manager.pk else client


def quote_messages_to(user, request_ids):
    """What people wrote to ``user`` about these requests. Status notes and job messages are not included."""
    return QuoteRequestMessage.objects.filter(
        quote_request_id__in=request_ids,
        recipient=user,
        managed_job__isnull=True,
        message_type=QuoteRequestMessage.MessageType.QUOTE_CONVERSATION,
    ).exclude(sender=user)


class MeContactsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        people = {}

        jobs = (
            ManagedJob.objects.filter(Q(client=user) | Q(broker=user) | Q(assigned_shop__owner=user))
            .select_related("client__profile", "broker__profile", "created_by__profile", "assigned_shop__owner__profile")
            .distinct()
            .order_by("-updated_at")[:_LIMIT]
        )
        for job in jobs:
            if user.pk == job.broker_id:
                people[f"job:{job.pk}:{AUDIENCE_CLIENT}"] = (job.client, manager_can_see_client_identity(user, job=job))
                people[f"job:{job.pk}:{AUDIENCE_PRINTER}"] = (printer_for_job(job), True)
            elif user.pk == job.client_id:
                people[f"job:{job.pk}:{AUDIENCE_CLIENT}"] = (manager_for_job(job), True)
            else:
                people[f"job:{job.pk}:{AUDIENCE_PRINTER}"] = (manager_for_job(job), True)

        requests = list(
            QuoteRequest.objects.filter(
                Q(created_by=user) | Q(on_behalf_of=user) | Q(assigned_manager=user) | Q(created_by_manager=user)
            )
            .select_related(
                "created_by__profile", "on_behalf_of__profile", "assigned_manager__profile", "created_by_manager__profile"
            )
            .distinct()
            .order_by("-updated_at")[:_LIMIT]
        )
        for quote_request in requests:
            manager = request_manager(quote_request)
            if manager is not None and manager.pk == user.pk:
                known = manager_can_see_client_identity(user, quote_request=quote_request)
                people[f"quote:{quote_request.pk}"] = (request_client(quote_request), known)
            else:
                people[f"quote:{quote_request.pk}"] = (manager, True)

        unread = dict(
            quote_messages_to(user, [quote_request.pk for quote_request in requests])
            .filter(read_at__isnull=True)
            .values_list("quote_request_id")
            .annotate(Count("id"))
        )
        seen = last_seen(person.pk for person, _ in people.values() if person is not None)
        contacts = {}
        for key, (person, known) in people.items():
            if person is None:
                continue
            seen_at = seen.get(person.pk)
            profile = getattr(person, "profile", None)
            contacts[key] = {
                # A manager sees the first name only, and no photo, until the client has paid.
                "name": (getattr(person, "name", "") or "") if known else client_first_name(person),
                "avatar_url": (absolute_media_url(request, getattr(profile, "avatar", "")) or "") if known else "",
                "online": is_online(seen_at),
                "last_seen_at": seen_at,
                # Job conversations carry their own count in managed-jobs/<id>/messages/.
                "unread": unread.get(int(key.split(":")[1]), 0) if key.startswith("quote:") else None,
            }
        return Response({"contacts": contacts})


class QuoteMessagesReadView(APIView):
    """Mark everything sent to the viewer about one request as read."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        return Response({"marked_read": mark_messages_read(quote_messages_to(request.user, [pk]))})
