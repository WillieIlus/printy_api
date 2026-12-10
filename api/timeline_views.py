"""Read/mark-seen endpoints for the append-only order handoff timeline."""
from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.visibility import resolve_actor
from jobs.models import ManagedJob
from jobs.order_events import (
    mark_delivered_for_viewer,
    mark_seen_for_viewer,
    order_events_for_job,
    order_events_for_quote_request,
    serialize_order_event,
)
from jobs.views import _can_access_managed_job
from quotes.models import QuoteRequest


def can_view_quote_request(*, user, quote_request: QuoteRequest) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.is_staff:
        return True
    if quote_request.created_by_id == user.id or quote_request.on_behalf_of_id == user.id:
        return True
    if quote_request.assigned_manager_id == user.id or quote_request.created_by_manager_id == user.id:
        return True
    if quote_request.shop_id and quote_request.shop.owner_id == user.id:
        return True
    if quote_request.managed_jobs.filter(broker=user).exists():
        return True
    if quote_request.quotes.filter(created_by=user).exists():
        return True
    if quote_request.quotes.filter(shop__owner=user).exists():
        return True
    try:
        calculator_quote = quote_request.manager_calculator_quote
    except ObjectDoesNotExist:
        calculator_quote = None
    if calculator_quote is not None and calculator_quote.manager_id == user.id:
        return True
    return False


def _timeline_payload(events, viewer) -> dict:
    event_list = list(events)
    event_ids = [event.id for event in event_list]
    mark_delivered_for_viewer(event_ids, viewer)
    return {"events": [serialize_order_event(event, viewer) for event in event_list]}


class ManagedJobTimelineView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related(
                "assigned_shop__owner", "client", "broker", "created_by", "source_quote_request"
            ),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        return Response(_timeline_payload(order_events_for_job(managed_job), request.user))


class ManagedJobTimelineMarkSeenView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        managed_job = get_object_or_404(ManagedJob, pk=pk)
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        event_ids = list(order_events_for_job(managed_job).values_list("id", flat=True))
        updated = mark_seen_for_viewer(event_ids, request.user)
        return Response({"updated": updated})


class QuoteRequestTimelineView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, quote_request_pk):
        quote_request = get_object_or_404(
            QuoteRequest.objects.select_related("shop__owner", "created_by", "on_behalf_of", "assigned_manager"),
            pk=quote_request_pk,
        )
        if not can_view_quote_request(user=request.user, quote_request=quote_request):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        return Response(_timeline_payload(order_events_for_quote_request(quote_request), request.user))


class QuoteRequestTimelineMarkSeenView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, quote_request_pk):
        quote_request = get_object_or_404(QuoteRequest, pk=quote_request_pk)
        if not can_view_quote_request(user=request.user, quote_request=quote_request):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        event_ids = list(order_events_for_quote_request(quote_request).values_list("id", flat=True))
        updated = mark_seen_for_viewer(event_ids, request.user)
        return Response({"updated": updated})
