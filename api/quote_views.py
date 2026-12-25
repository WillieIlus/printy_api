"""
Quote marketplace API views — customer vs shop separation.

A. Customer: /quote-requests/ — create, list, retrieve, submit, accept, cancel
B. Shop: /shops/<slug>/incoming-requests/ — list, retrieve, send-quote, mark-viewed, decline
C. Shop: /sent-quotes/<id>/ — retrieve, partial_update (revise), create-job
"""
import logging

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.services.roles import has_role
from .permissions import (
    IsBuyerActor,
    IsQuoteRequestBuyer,
    IsQuoteRequestSeller,
    IsQuoteOwner,
    is_verified_active_manager,
    manager_verification_block,
)
from rest_framework.response import Response

from api.services.actor_serializer import select_actor_serializer
from common.renderers import ForceJSONNegotiationForActionsMixin, ForceJSONNegotiationMixin
from notifications.models import Notification
from notifications.services import notify_quote_event
from jobs.managed_services import (
    attach_production_order_to_assignment,
    attach_production_order_to_managed_job,
    create_assignment_for_managed_job,
    create_managed_job_from_accepted_quote,
)
from quotes.choices import QuoteStatus, QuoteOfferStatus
from quotes.guardrails import expire_quote
from quotes.messaging import create_quote_message, mark_message_read, mark_messages_read
from quotes.models import QuoteRequest, QuoteRequestAttachment, QuoteRequestMessage, Quote, QuoteAttachment
from quotes.acceptance import accept_quote_for_payment
from quotes.draft_pdf import pdf_unavailable_payload, render_calculator_draft_pdf, render_quotation_pdf
from quotes.request_brief import build_quote_request_brief, build_quote_request_whatsapp_handoff
from shops.models import Shop

from .visibility import CLIENT_ACTOR, project_identity
from .quote_serializers import (
    QuoteInboxMessageSerializer,
    QuoteRequestAttachmentSerializer,
    QuoteRequestAttachmentUploadSerializer,
    QuoteRequestCustomerCreateSerializer,
    QuoteRequestCustomerDetailSerializer,
    QuoteRequestCustomerListSerializer,
    QuoteRequestCustomerUpdateSerializer,
    QuoteRequestReplySerializer,
    QuoteRequestRejectSerializer,
    QuoteRequestShopDetailSerializer,
    QuoteRequestShopListSerializer,
    QuoteAttachmentSerializer,
    QuoteAttachmentUploadSerializer,
    QuoteCreateSerializer,
    QuoteDetailSerializer,
    QuoteListSerializer,
    QuoteUpdateSerializer,
)


def _create_request_message(*, quote_request, sender=None, sender_role="system", message_kind="note", body="", quote=None, metadata=None):
    # A managed request has a print manager and usually no shop. The client deals
    # with that manager, so that is who hears about it.
    manager = quote_request.assigned_manager or quote_request.created_by_manager
    if sender_role == "shop":
        recipient, recipient_role = quote_request.created_by, QuoteRequestMessage.RecipientRole.CLIENT
    elif manager is not None:
        recipient, recipient_role = manager, QuoteRequestMessage.RecipientRole.MANAGER
    else:
        recipient = getattr(quote_request.shop, "owner", None)
        recipient_role = QuoteRequestMessage.RecipientRole.SHOP_OWNER
    message_type = QuoteRequestMessage.MessageType.SYSTEM_NOTICE
    cancelled = (metadata or {}).get("status") == QuoteStatus.CANCELLED
    if sender_role == "client" and message_kind == "status" and not quote and not cancelled:
        message_type = QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED
    elif sender_role == "shop" and message_kind == "question":
        message_type = QuoteRequestMessage.MessageType.QUOTE_QUESTION
    elif sender_role == "client" and message_kind == "reply":
        message_type = QuoteRequestMessage.MessageType.QUOTE_QUESTION
    elif sender_role == "shop" and message_kind == "quote":
        message_type = QuoteRequestMessage.MessageType.QUOTE_RESPONSE_SENT
    elif sender_role == "shop" and message_kind == "rejection":
        message_type = QuoteRequestMessage.MessageType.QUOTE_REJECTED
    elif sender_role == "client" and message_kind == "status" and quote:
        message_type = QuoteRequestMessage.MessageType.QUOTE_ACCEPTED
    return create_quote_message(
        quote_request=quote_request,
        sender=sender,
        recipient=recipient,
        recipient_email=getattr(recipient, "email", "") if recipient else "",
        sender_role=sender_role,
        recipient_role=recipient_role,
        message_kind=message_kind,
        message_type=message_type,
        direction=QuoteRequestMessage.Direction.INBOUND,
        body=body or "",
        quote=quote,
        metadata=metadata or {},
        send_email_copy=bool(getattr(recipient, "email", "") if recipient else ""),
        create_failure_notice=True,
    )


def _quote_request_brief_response(*, quote_request, viewer_role: str, include_buyer_contact: bool, request=None):
    return Response(
        build_quote_request_brief(
            quote_request,
            include_buyer_contact=include_buyer_contact,
            viewer_role=viewer_role,
            request=request,
        )
    )


def _quote_request_whatsapp_response(*, quote_request, viewer_role: str):
    return Response(build_quote_request_whatsapp_handoff(quote_request, viewer_role=viewer_role))


def _quote_request_pdf_response(*, quote_request):
    try:
        pdf_bytes = render_calculator_draft_pdf(quote_request)
    except Exception:
        logging.getLogger(__name__).warning(
            "Quote PDF generation is unavailable for request %s",
            getattr(quote_request, "id", None),
            exc_info=True,
        )
        return JsonResponse(pdf_unavailable_payload(), status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if not pdf_bytes:
        return JsonResponse(pdf_unavailable_payload(), status=status.HTTP_503_SERVICE_UNAVAILABLE)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="quote-request-{quote_request.id}.pdf"'
    return response


class QuoteQuotationPdfView(APIView):
    """GET /api/quotes/<id>/quotation.pdf/ — one-tap quotation PDF.

    Specification, total, validity and date for one manager quote. Parties
    to the quote only (buyer, assigned manager, quoting manager, shop
    owner, staff); anyone else gets the generic 404. A quotation, never
    dressed up as a tax/eTIMS invoice.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, quote_id):
        user = request.user
        qs = Quote.objects.select_related("quote_request", "shop").filter(pk=quote_id)
        if not (user.is_staff or user.is_superuser):
            qs = qs.filter(
                Q(created_by=user)
                | Q(quote_request__created_by=user)
                | Q(quote_request__on_behalf_of=user)
                | Q(quote_request__assigned_manager=user)
                | Q(shop__owner=user)
            )
        quote = get_object_or_404(qs)
        try:
            pdf_bytes = render_quotation_pdf(quote)
        except Exception:
            logging.getLogger(__name__).warning(
                "Quotation PDF generation failed for quote %s", quote_id, exc_info=True
            )
            return JsonResponse(
                {"code": "pdf_unavailable", "detail": "Quotation PDF is not available right now. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not pdf_bytes:
            return JsonResponse(
                {"code": "pdf_unavailable", "detail": "Quotation PDF is not available right now. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        filename = quote.quote_reference or f"quote-{quote.id}"
        response["Content-Disposition"] = f'attachment; filename="quotation-{filename}.pdf"'
        return response


# ---------------------------------------------------------------------------
# A. Customer: /quote-requests/
# ---------------------------------------------------------------------------


class CustomerQuoteRequestViewSet(ForceJSONNegotiationForActionsMixin, viewsets.ModelViewSet):
    json_only_actions = frozenset({"download_pdf"})

    """
    Customer quote request flow.
    POST /quote-requests/ — create
    GET /quote-requests/ — list my requests
    GET /quote-requests/{id}/ — view one
    PATCH /quote-requests/{id}/ — update draft
    POST /quote-requests/{id}/submit/ — submit draft
    POST /quote-requests/{id}/accept/ — accept shop quote
    POST /quote-requests/{id}/cancel/ — cancel request
    """

    permission_classes = [IsAuthenticated, IsBuyerActor, IsQuoteRequestBuyer]

    def get_permissions(self):
        # PDF access also allows the assigned verified manager (checked in the
        # action) so the response is never a 500 or a generic role rejection.
        if getattr(self, "action", None) == "download_pdf":
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_queryset(self):
        user = self.request.user
        qs = QuoteRequest.objects.filter(created_by=user)
        if user.is_staff:
            qs = QuoteRequest.objects.all()
        return qs.select_related(
            "shop"
        ).prefetch_related(
            "items__product", "items__paper", "items__finishings__finishing_rate",
            "services", "attachments", "messages__sender",
        ).order_by("-created_at")

    def get_serializer_class(self):
        if self.action == "create":
            return QuoteRequestCustomerCreateSerializer
        if self.action in ("update", "partial_update"):
            return QuoteRequestCustomerUpdateSerializer
        return select_actor_serializer("quote_request", self.request.user, default=QuoteRequestCustomerDetailSerializer)

    def perform_create(self, serializer):
        instance = serializer.save()
        # Traffic source: body fields arrived via the serializer; fill any
        # blanks from query params / Referer (first-visit attribution).
        from quotes.traffic_source import apply_traffic_source, traffic_source_from_request

        changed = apply_traffic_source(instance, traffic_source_from_request(self.request))
        if changed:
            instance.save(update_fields=[*changed, "updated_at"])
        return instance

    def perform_update(self, serializer):
        instance = serializer.save()
        from quotes.traffic_source import apply_traffic_source, traffic_source_from_request

        changed = apply_traffic_source(instance, traffic_source_from_request(self.request))
        if changed:
            instance.save(update_fields=[*changed, "updated_at"])
        return instance

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        read_serializer_class = select_actor_serializer(
            "quote_request",
            request.user,
            default=QuoteRequestCustomerDetailSerializer,
        )
        read_serializer = read_serializer_class(
            serializer.instance,
            context=self.get_serializer_context(),
        )
        return Response(read_serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        qr = self.get_object()
        if qr.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Only draft quote requests can be updated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().update(request, *args, **kwargs)

    @action(detail=True, methods=["get"], url_path="brief")
    def brief(self, request, pk=None):
        qr = self.get_object()
        return _quote_request_brief_response(
            quote_request=qr,
            viewer_role="buyer",
            include_buyer_contact=True,
            request=request,
        )

    @action(detail=True, methods=["get"], url_path="whatsapp-handoff")
    def whatsapp_handoff(self, request, pk=None):
        qr = self.get_object()
        return _quote_request_whatsapp_response(quote_request=qr, viewer_role="buyer")

    @action(detail=True, methods=["get"], url_path="download-pdf")
    def download_pdf(self, request, pk=None):
        qr = QuoteRequest.objects.select_related("shop", "created_by", "assigned_manager").filter(pk=pk).first()
        if qr is None:
            return Response({"detail": "Quote request not found."}, status=status.HTTP_404_NOT_FOUND)
        user = request.user
        is_staff = bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))
        if not is_staff and qr.assigned_manager_id == getattr(user, "id", None) and has_role(user, "partner"):
            blocked = manager_verification_block(user)
            if blocked is not None:
                return blocked
            if not is_verified_active_manager(user):
                return Response(
                    {"detail": "Only the assigned verified manager can download this quote PDF."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            is_buyer_owner = has_role(user, "client") and getattr(user, "id", None) in {
                qr.created_by_id,
                qr.on_behalf_of_id,
            }
            if not is_staff and not is_buyer_owner:
                return Response(
                    {"detail": "You do not have access to this quote request."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        return _quote_request_pdf_response(quote_request=qr)

    @action(detail=True, methods=["post"], url_path="submit")
    def submit(self, request, pk=None):
        """Submit draft (status -> submitted)."""

        qr = self.get_object()
        if qr.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Only draft quote requests can be submitted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        qr.status = QuoteStatus.SUBMITTED
        qr.save(update_fields=["status", "updated_at"])
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="client",
            message_kind="status",
            body="Request submitted to the shop.",
            metadata={"status": QuoteStatus.SUBMITTED},
        )
        create_quote_message(
            quote_request=qr,
            sender=request.user,
            recipient=request.user,
            sender_role=QuoteRequestMessage.SenderRole.CLIENT,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            message_kind=QuoteRequestMessage.MessageKind.STATUS,
            message_type=QuoteRequestMessage.MessageType.QUOTE_REQUEST_CREATED,
            direction=QuoteRequestMessage.Direction.OUTBOUND,
            subject=f"Quote request sent to {project_identity(qr.shop.name, actor=CLIENT_ACTOR)}",
            body="Your quote request was sent successfully.",
            metadata={"status": QuoteStatus.SUBMITTED},
            send_email_copy=bool(getattr(request.user, "email", "")),
            create_failure_notice=True,
        )
        from notifications.fanout import emit_event

        emit_event(
            "quote_request_submitted",
            quote_request=qr,
            actor=request.user,
            extra={"cycle": f"submitted:{qr.id}"},
        )
        # Legacy shop-queue notice for quote requests that have no assigned
        # manager yet (existing marketplace submit flow). The structured 1.3
        # manager event above is the authoritative role-scoped notice.
        if (
            qr.assigned_manager_id is None
            and qr.shop_id
            and qr.shop.owner_id != request.user.id
        ):
            notify_quote_event(
                recipient=qr.shop.owner,
                notification_type=Notification.QUOTE_REQUEST_SUBMITTED,
                message=f"New quote request #{qr.id} from a client.",
                object_type="quote_request",
                object_id=qr.id,
                actor=request.user,
            )
        notify_quote_event(
            recipient=request.user,
            notification_type=Notification.QUOTE_REQUEST_SENT,
            message=f"Your quote request #{qr.id} was sent to {project_identity(qr.shop.name, actor=CLIENT_ACTOR)}.",
            object_type="quote_request",
            object_id=qr.id,
            actor=request.user,
        )
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestCustomerDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="accept")
    @transaction.atomic
    def accept(self, request, pk=None):
        """Accept a sent quote. Body: { "sent_quote_id": <id> } (or "quote_id" for backwards compat)."""
        qr = self.get_object()
        quote_id = request.data.get("sent_quote_id") or request.data.get("quote_id")
        if not quote_id:
            return Response(
                {"detail": "sent_quote_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        quote = get_object_or_404(
            Quote.objects.filter(quote_request=qr),
            pk=quote_id,
        )
        if quote.is_expired:
            expire_quote(quote=quote)
            return Response(
                {"detail": "This quote has expired. Please request a new quote from your print manager."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if quote.status not in (QuoteOfferStatus.SENT, QuoteOfferStatus.REVISED):
            return Response(
                {"detail": "Only sent or revised quotes can be accepted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        quote.status = QuoteOfferStatus.ACCEPTED
        quote.accepted_at = timezone.now()
        quote.rejected_at = None
        quote.rejection_reason = ""
        quote.rejection_message = ""
        quote.save(
            update_fields=[
                "status",
                "accepted_at",
                "rejected_at",
                "rejection_reason",
                "rejection_message",
                "updated_at",
            ]
        )
        if qr.status in (QuoteStatus.REJECTED, QuoteStatus.CANCELLED, QuoteStatus.EXPIRED):
            return Response({"detail": "This request can no longer be accepted."}, status=status.HTTP_400_BAD_REQUEST)
        if qr.status != QuoteStatus.CLOSED:
            qr.status = QuoteStatus.CLOSED
            qr.save(update_fields=["status", "updated_at"])
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="client",
            message_kind="status",
            body="Client accepted the quote.",
            quote=quote,
            metadata={"quote_status": QuoteOfferStatus.ACCEPTED},
        )
        create_quote_message(
            quote_request=qr,
            sender=request.user,
            recipient=request.user,
            sender_role=QuoteRequestMessage.SenderRole.CLIENT,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            message_kind=QuoteRequestMessage.MessageKind.STATUS,
            message_type=QuoteRequestMessage.MessageType.QUOTE_ACCEPTED,
            direction=QuoteRequestMessage.Direction.OUTBOUND,
            subject=f"Accepted quote from {project_identity(qr.shop.name, actor=CLIENT_ACTOR)}",
            body="You accepted this quote in Printy.",
            quote=quote,
            metadata={"quote_status": QuoteOfferStatus.ACCEPTED},
        )
        try:
            quote, payment = accept_quote_for_payment(quote=quote, accepted_by=request.user)
        except DjangoValidationError as exc:
            transaction.set_rollback(True)
            return Response({"detail": exc.messages[0]}, status=status.HTTP_400_BAD_REQUEST)
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestCustomerDetailSerializer)
        payload = serializer_class(qr, context={"request": request}).data
        payload["payment_id"] = payment.id
        payload["payment_status"] = payment.status
        return Response(payload)

    @action(detail=True, methods=["post"], url_path="reply")
    def reply(self, request, pk=None):
        qr = self.get_object()
        serializer = QuoteRequestReplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if qr.status != QuoteStatus.AWAITING_CLIENT_REPLY:
            return Response(
                {"detail": "This request is not waiting for a client reply."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="client",
            message_kind="reply",
            body=serializer.validated_data["body"],
            metadata={"status": QuoteStatus.AWAITING_SHOP_ACTION},
        )
        qr.status = QuoteStatus.AWAITING_SHOP_ACTION
        qr.save(update_fields=["status", "updated_at"])
        if qr.shop.owner_id and qr.shop.owner_id != request.user.id:
            notify_quote_event(
                recipient=qr.shop.owner,
                notification_type=Notification.BUYER_CLARIFICATION_SENT,
                message=f"The client replied to request #{qr.id}.",
                object_type="quote_request",
                object_id=qr.id,
                actor=request.user,
            )
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestCustomerDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request, pk=None):
        """Cancel quote request (draft or submitted)."""
        qr = self.get_object()
        if qr.status in (QuoteStatus.CLOSED, QuoteStatus.CANCELLED):
            return Response(
                {"detail": "Cannot cancel a closed or already cancelled request."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if qr.quotes.filter(status=QuoteOfferStatus.ACCEPTED).exists():
            return Response(
                {"detail": "Cannot cancel a request after accepting a quote."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        qr.status = QuoteStatus.CANCELLED
        qr.save(update_fields=["status", "updated_at"])
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="client",
            message_kind="status",
            body="Request cancelled by the client.",
            metadata={"status": QuoteStatus.CANCELLED},
        )
        from notifications.fanout import emit_event

        emit_event(
            "quote_request_cancelled",
            quote_request=qr,
            actor=request.user,
            extra={"cycle": f"cancelled:{qr.id}:{qr.updated_at.isoformat() if qr.updated_at else ''}"},
        )
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestCustomerDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)


# ---------------------------------------------------------------------------
# B. Shop: /shops/<slug>/incoming-requests/
# ---------------------------------------------------------------------------


class IncomingRequestViewSet(ForceJSONNegotiationForActionsMixin, viewsets.ReadOnlyModelViewSet):
    json_only_actions = frozenset({"download_pdf"})

    """
    Shop incoming quote requests.
    GET /shops/<slug>/incoming-requests/ — list
    GET /shops/<slug>/incoming-requests/{id}/ — view detail
    POST /shops/<slug>/incoming-requests/{id}/accept-request/ — accept and begin work
    POST /shops/<slug>/incoming-requests/{id}/ask-question/ — request clarification
    POST /shops/<slug>/incoming-requests/{id}/reject-request/ — reject request with reason
    POST /shops/<slug>/incoming-requests/{id}/send-quote/ — send shop quote
    """

    permission_classes = [IsAuthenticated, IsQuoteRequestSeller]
    lookup_url_kwarg = "request_id"

    def get_shop(self):
        return get_object_or_404(Shop, slug=self.kwargs["shop_slug"], is_active=True)

    def get_queryset(self):
        shop = self.get_shop()
        if not self.check_shop_owner():
            return QuoteRequest.objects.none()
        return QuoteRequest.objects.filter(shop=shop).select_related(
            "shop"
        ).prefetch_related(
            "items__product", "items__paper", "items__finishings__finishing_rate",
            "services", "quotes", "attachments", "messages__sender",
        ).order_by("-created_at")

    def get_serializer_class(self):
        return select_actor_serializer("quote_request", self.request.user, default=QuoteRequestShopDetailSerializer)

    def check_shop_owner(self):
        shop = self.get_shop()
        if self.request.user.is_staff:
            return True
        if shop.owner_id == self.request.user.id:
            return True
        return False

    def list(self, request, *args, **kwargs):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        return super().retrieve(request, *args, **kwargs)

    @action(detail=True, methods=["get"], url_path="brief")
    def brief(self, request, shop_slug=None, request_id=None):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        # Audit #3b: printers never see the client's identity or contact.
        return _quote_request_brief_response(
            quote_request=qr,
            viewer_role="shop",
            include_buyer_contact=False,
            request=request,
        )

    @action(detail=True, methods=["get"], url_path="whatsapp-handoff")
    def whatsapp_handoff(self, request, shop_slug=None, request_id=None):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        return _quote_request_whatsapp_response(quote_request=qr, viewer_role="shop")

    @action(detail=True, methods=["get"], url_path="download-pdf")
    def download_pdf(self, request, shop_slug=None, request_id=None):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        return _quote_request_pdf_response(quote_request=qr)

    @action(detail=True, methods=["post"], url_path="accept-request")
    def accept_request(self, request, shop_slug=None, request_id=None):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        if qr.status in (QuoteStatus.QUOTED, QuoteStatus.REJECTED, QuoteStatus.CANCELLED, QuoteStatus.EXPIRED):
            return Response({"detail": "This request cannot be accepted in its current state."}, status=status.HTTP_400_BAD_REQUEST)
        qr.status = QuoteStatus.ACCEPTED
        qr.save(update_fields=["status", "updated_at"])
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="shop",
            message_kind="status",
            body="The shop accepted this request and is preparing a quote.",
            metadata={"status": QuoteStatus.ACCEPTED},
        )
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestShopDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="ask-question")
    def ask_question(self, request, shop_slug=None, request_id=None):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        serializer = QuoteRequestReplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if qr.status in (QuoteStatus.QUOTED, QuoteStatus.REJECTED, QuoteStatus.CANCELLED, QuoteStatus.EXPIRED):
            return Response({"detail": "This request can no longer receive clarification messages."}, status=status.HTTP_400_BAD_REQUEST)
        qr.status = QuoteStatus.AWAITING_CLIENT_REPLY
        qr.save(update_fields=["status", "updated_at"])
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="shop",
            message_kind="question",
            body=serializer.validated_data["body"],
            metadata={"status": QuoteStatus.AWAITING_CLIENT_REPLY},
        )
        if qr.created_by_id and qr.created_by_id != request.user.id:
            notify_quote_event(
                recipient=qr.created_by,
                notification_type=Notification.SHOP_QUESTION_ASKED,
                message=f"{project_identity(qr.shop.name, actor=CLIENT_ACTOR)} asked a question about request #{qr.id}.",
                object_type="quote_request",
                object_id=qr.id,
                actor=request.user,
            )
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestShopDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="reject-request")
    def reject_request(self, request, shop_slug=None, request_id=None):
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        serializer = QuoteRequestRejectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if qr.status in (QuoteStatus.QUOTED, QuoteStatus.REJECTED, QuoteStatus.CANCELLED, QuoteStatus.EXPIRED):
            return Response({"detail": "This request cannot be rejected in its current state."}, status=status.HTTP_400_BAD_REQUEST)
        qr.status = QuoteStatus.REJECTED
        qr.save(update_fields=["status", "updated_at"])
        from quotes.models import QuoteVersionOutcome
        from quotes.snapshots import mark_quote_outcome

        mark_quote_outcome(
            quote_request=qr,
            outcome=QuoteVersionOutcome.LOST,
            quote=qr.get_latest_response(),
            create_if_missing=True,
            user=request.user,
            reason="request rejected by shop",
        )
        _create_request_message(
            quote_request=qr,
            sender=request.user,
            sender_role="shop",
            message_kind="rejection",
            body=serializer.validated_data["reason"],
            metadata={"status": QuoteStatus.REJECTED},
        )
        from notifications.fanout import emit_event

        emit_event(
            "quote_declined",
            quote_request=qr,
            actor=request.user,
            extra={"cycle": f"declined:{qr.id}:{qr.updated_at.isoformat() if qr.updated_at else ''}"},
        )
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestShopDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="send-quote")
    def send_quote(self, request, shop_slug=None, request_id=None):
        """Send shop quote. Body: { "total", "note", "turnaround_days" }."""
        from django.db import transaction
        from django.utils import timezone
        from quotes.pricing_service import compute_and_store_pricing

        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        already_sent = (
            qr.status == QuoteStatus.QUOTED
            or qr.quotes.exclude(status=QuoteOfferStatus.PENDING)
            .exclude(sent_at=None)
            .exists()
        )
        if already_sent:
            return Response(
                {
                    "detail": "This quote was already sent. "
                    "Editing a sent quote creates a new version."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if qr.status not in (
            QuoteStatus.SUBMITTED,
            QuoteStatus.VIEWED,
            QuoteStatus.ACCEPTED,
            QuoteStatus.AWAITING_SHOP_ACTION,
        ):
            return Response(
                {"detail": "This request is not ready for a quote yet."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = QuoteCreateSerializer(
            data=request.data,
            context={"quote_request": qr, "request": request},
        )
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            for item in qr.items.all():
                compute_and_store_pricing(item)
            total = serializer.validated_data.get("total")
            if total is None:
                total = sum((i.line_total or 0) for i in qr.items.all())
            quote_status = serializer.validated_data.get("status", QuoteOfferStatus.SENT)
            now = timezone.now()
            pending_quote = qr.quotes.filter(status=QuoteOfferStatus.PENDING).order_by("-created_at").first()
            if pending_quote:
                update_serializer = QuoteUpdateSerializer(
                    pending_quote,
                    data={**request.data, "total": total},
                    partial=True,
                )
                update_serializer.is_valid(raise_exception=True)
                quote = update_serializer.save(status=quote_status)
            else:
                quote = serializer.save()
            from quotes.summary_service import get_quote_summary_text

            quote.total = total
            if quote_status != QuoteOfferStatus.PENDING:
                quote.sent_at = now
                quote.pricing_locked_at = now
            quote.whatsapp_message = get_quote_summary_text(quote)
            update_fields = ["total", "whatsapp_message", "updated_at"]
            if quote_status != QuoteOfferStatus.PENDING:
                update_fields.extend(["sent_at", "pricing_locked_at"])
            quote.save(update_fields=update_fields)
            if quote_status != QuoteOfferStatus.PENDING:
                qr.items.update(quote=quote)
                qr.status = QuoteStatus.QUOTED
                qr.save(update_fields=["status", "updated_at"])
                from quotes.snapshots import record_quote_version

                record_quote_version(
                    quote_request=qr,
                    quote=quote,
                    user=request.user,
                    reason="quote sent",
                )
                from jobs.order_events import record_order_event

                record_order_event(
                    event_type="quote_sent",
                    actor=request.user,
                    actor_role="printer",
                    quote_request=qr,
                    quote=quote,
                    recipient_roles=("buyer",),
                    payload={
                        "quote_id": quote.id,
                        "total": str(total),
                        "expires_at": quote.expires_at.isoformat() if getattr(quote, "expires_at", None) else None,
                    },
                )
                _create_request_message(
                    quote_request=qr,
                    sender=request.user,
                    sender_role="shop",
                    message_kind="quote",
                    body=serializer.validated_data.get("note", "") or "The shop sent a quote.",
                    quote=quote,
                    metadata={
                        "status": QuoteStatus.QUOTED,
                        "quote_status": quote.status,
                        "total": str(total),
                        "turnaround_days": quote.turnaround_days,
                        "turnaround_hours": quote.turnaround_hours,
                        "estimated_ready_at": quote.estimated_ready_at.isoformat() if quote.estimated_ready_at else None,
                        "human_ready_text": quote.human_ready_text,
                    },
                )
                create_quote_message(
                    quote_request=qr,
                    quote=quote,
                    sender=request.user,
                    recipient=request.user,
                    sender_role=QuoteRequestMessage.SenderRole.SHOP,
                    recipient_role=QuoteRequestMessage.RecipientRole.SHOP_OWNER,
                    message_kind=QuoteRequestMessage.MessageKind.QUOTE,
                    message_type=QuoteRequestMessage.MessageType.QUOTE_RESPONSE_SENT,
                    direction=QuoteRequestMessage.Direction.OUTBOUND,
                    subject="Quote sent to your client",
                    body=serializer.validated_data.get("note", "") or "The shop sent a quote.",
                    metadata={
                        "status": QuoteStatus.QUOTED,
                        "quote_status": quote.status,
                        "total": str(total),
                        "turnaround_days": quote.turnaround_days,
                    },
                )
            else:
                qr.status = QuoteStatus.AWAITING_SHOP_ACTION
                qr.save(update_fields=["status", "updated_at"])
        if quote_status != QuoteOfferStatus.PENDING:
            from notifications.fanout import emit_event

            emit_event(
                "quote_sent",
                quote_request=qr,
                actor=request.user,
                extra={"quote_id": quote.id, "cycle": f"quote:{quote.id}:{quote_status}:{quote.updated_at.isoformat() if quote.updated_at else ''}"},
            )
        return Response(
            select_actor_serializer("quote_request", request.user, default=QuoteRequestShopDetailSerializer)(qr, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="mark-viewed")
    def mark_viewed(self, request, shop_slug=None, request_id=None):
        """Mark request as viewed by shop."""
        if not self.check_shop_owner():
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        qr = self.get_object()
        if qr.status == QuoteStatus.SUBMITTED:
            qr.status = QuoteStatus.VIEWED
            qr.save(update_fields=["status", "updated_at"])
        serializer_class = select_actor_serializer("quote_request", request.user, default=QuoteRequestShopDetailSerializer)
        return Response(serializer_class(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="decline")
    def decline(self, request, shop_slug=None, request_id=None):
        """Backward-compatible alias for reject-request."""
        return self.reject_request(request, shop_slug=shop_slug, request_id=request_id)


# ---------------------------------------------------------------------------
# C. Shop: /sent-quotes/
# ---------------------------------------------------------------------------


class QuoteViewSet(viewsets.ModelViewSet):
    """
    Sent quotes — shop's quotes sent to customers.
    GET /sent-quotes/ — list shop's sent quotes
    GET /sent-quotes/{id}/ — view detail
    PATCH /sent-quotes/{id}/ — revise (note, turnaround_days, total)
    POST /sent-quotes/{id}/create-job/ — create job from accepted quote
    """

    permission_classes = [IsAuthenticated, IsQuoteOwner]
    http_method_names = ["get", "head", "options", "patch", "post"]

    def get_queryset(self):
        user = self.request.user
        qs = Quote.objects.filter(shop__owner=user)
        if user.is_staff:
            qs = Quote.objects.all()
        return qs.select_related(
            "quote_request", "shop"
        ).prefetch_related(
            "items__product", "items__paper", "items__finishings__finishing_rate",
            "attachments",
        ).order_by("-sent_at", "-created_at")

    def get_serializer_class(self):
        if self.action in ("update", "partial_update"):
            return QuoteUpdateSerializer
        return select_actor_serializer("quote", self.request.user, default=QuoteDetailSerializer)

    def partial_update(self, request, *args, **kwargs):
        quote = self.get_object()
        if quote.shop.owner_id != request.user.id:
            return Response({"detail": "Not your shop quote."}, status=status.HTTP_403_FORBIDDEN)
        response = super().partial_update(request, *args, **kwargs)
        quote.refresh_from_db()
        requested_status = request.data.get("status")
        is_pending = quote.status == QuoteOfferStatus.PENDING or requested_status == QuoteOfferStatus.PENDING
        if is_pending:
            quote.quote_request.status = QuoteStatus.AWAITING_SHOP_ACTION
            quote.quote_request.save(update_fields=["status", "updated_at"])
            return response
        if quote.status != QuoteOfferStatus.REVISED:
            quote.status = QuoteOfferStatus.REVISED
        from quotes.summary_service import get_quote_summary_text

        quote.whatsapp_message = get_quote_summary_text(quote)
        quote.save(update_fields=["status", "whatsapp_message", "updated_at"])
        from quotes.snapshots import record_quote_version

        record_quote_version(
            quote_request=quote.quote_request,
            quote=quote,
            user=request.user,
            reason="quote revised",
        )
        _create_request_message(
            quote_request=quote.quote_request,
            sender=request.user,
            sender_role="shop",
            message_kind="quote",
            body=quote.note or "The shop revised the quote.",
            quote=quote,
            metadata={
                "status": QuoteStatus.QUOTED,
                "quote_status": quote.status,
                "total": str(quote.total or ""),
                "turnaround_days": quote.turnaround_days,
                "turnaround_hours": quote.turnaround_hours,
                "estimated_ready_at": quote.estimated_ready_at.isoformat() if quote.estimated_ready_at else None,
                "human_ready_text": quote.human_ready_text,
            },
        )
        create_quote_message(
            quote_request=quote.quote_request,
            quote=quote,
            sender=request.user,
            recipient=request.user,
            sender_role=QuoteRequestMessage.SenderRole.SHOP,
            recipient_role=QuoteRequestMessage.RecipientRole.SHOP_OWNER,
            message_kind=QuoteRequestMessage.MessageKind.QUOTE,
            message_type=QuoteRequestMessage.MessageType.QUOTE_RESPONSE_SENT,
            direction=QuoteRequestMessage.Direction.OUTBOUND,
            subject="Quote sent to your client",
            body=quote.note or "The shop revised the quote.",
            metadata={
                "status": QuoteStatus.QUOTED,
                "quote_status": quote.status,
                "total": str(quote.total or ""),
                "turnaround_days": quote.turnaround_days,
            },
        )
        qr = quote.quote_request
        qr.status = QuoteStatus.QUOTED
        qr.save(update_fields=["status", "updated_at"])
        from notifications.fanout import emit_event

        emit_event(
            "quote_revised",
            quote_request=qr,
            actor=request.user,
            extra={"quote_id": quote.id, "cycle": f"quote:{quote.id}:{quote.status}:{quote.updated_at.isoformat() if quote.updated_at else ''}"},
        )
        return response

    @action(detail=True, methods=["post"], url_path="create-job")
    def create_job(self, request, pk=None):
        """Create production job from accepted shop quote."""
        from production.serializers import ProductionOrderSerializer, ProductionOrderWriteSerializer

        quote = self.get_object()
        if quote.shop.owner_id != request.user.id:
            return Response({"detail": "Not your shop quote."}, status=status.HTTP_403_FORBIDDEN)
        if quote.status != QuoteOfferStatus.ACCEPTED:
            return Response(
                {"detail": "Only accepted quotes can be turned into jobs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if quote.production_orders.exists():
            return Response(
                {"detail": "Job already created from this quote."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = request.data.copy() if request.data else {}
        data["quote"] = quote.id
        serializer = ProductionOrderWriteSerializer(
            data=data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        job = serializer.save()
        managed_job = create_managed_job_from_accepted_quote(
            quote_request=quote.quote_request,
            quote=quote,
            accepted_by=request.user,
        )
        assignment = create_assignment_for_managed_job(
            managed_job=managed_job,
            quote=quote,
        )
        attach_production_order_to_managed_job(
            managed_job=managed_job,
            production_order=job,
        )
        attach_production_order_to_assignment(
            assignment=assignment,
            production_order=job,
        )
        return Response(
            ProductionOrderSerializer(job).data,
            status=status.HTTP_201_CREATED,
        )


# ---------------------------------------------------------------------------
# D. Attachments — nested under quote-requests and sent-quotes
# ---------------------------------------------------------------------------


class QuoteRequestAttachmentViewSet(viewsets.ModelViewSet):
    """
    GET/POST /quote-requests/{id}/attachments/
    DELETE /quote-requests/{id}/attachments/{pk}/

    Customer: add/delete when draft; list always.
    Shop: list only (via quote_request id from incoming-requests).
    """

    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "delete"]

    def get_quote_request(self):
        return get_object_or_404(QuoteRequest, pk=self.kwargs["quote_request_pk"])

    # Artwork is part of the brief, so the buyer can add or replace it until a
    # quote is accepted. After acceptance the job's own artwork workflow owns
    # the files and this request-level path closes.
    _BUYER_ARTWORK_CLOSED_STATUSES = {
        QuoteStatus.ACCEPTED,
        QuoteStatus.REJECTED,
        QuoteStatus.EXPIRED,
        QuoteStatus.CLOSED,
        QuoteStatus.CANCELLED,
    }

    @staticmethod
    def _still_needs_artwork(qr):
        """An accepted quote whose payment is still blocked on artwork stays open to the buyer."""
        from quotes.artwork_review import payment_block_reason

        if qr.status not in {QuoteStatus.ACCEPTED, QuoteStatus.CLOSED}:
            return False
        if not qr.quotes.filter(status=QuoteOfferStatus.ACCEPTED).exists():
            return False
        return payment_block_reason(qr) is not None

    def _check_access(self):
        qr = self.get_quote_request()
        user = self.request.user
        is_buyer = qr.created_by_id == user.id or qr.on_behalf_of_id == user.id
        is_seller = qr.shop_id and qr.shop.owner_id == user.id
        if user.is_staff:
            return qr, True, True  # qr, can_write, can_read
        if is_buyer:
            can_write = qr.status not in self._BUYER_ARTWORK_CLOSED_STATUSES or self._still_needs_artwork(qr)
            return qr, can_write, True
        if is_seller:
            return qr, False, True
        return qr, False, False

    def get_queryset(self):
        qr, _, can_read = self._check_access()
        if not can_read:
            return QuoteRequestAttachment.objects.none()
        return QuoteRequestAttachment.objects.filter(quote_request=qr)

    def get_serializer_class(self):
        if self.action == "create":
            return QuoteRequestAttachmentUploadSerializer
        return QuoteRequestAttachmentSerializer

    def list(self, request, *args, **kwargs):
        _, _, can_read = self._check_access()
        if not can_read:
            return Response({"detail": "Not authorized."}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        qr, can_write, _ = self._check_access()
        if not can_write:
            return Response(
                {"detail": "Only the customer can add artwork, and only before a quote is accepted."},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        att = serializer.save(quote_request=qr)
        from quotes.artwork_review import mark_pending

        mark_pending(qr, att)
        from jobs.order_events import record_order_event

        record_order_event(
            event_type="artwork_uploaded",
            actor=request.user,
            actor_role="buyer",
            quote_request=qr,
            recipient_roles=("manager",),
            payload={"file_id": att.id, "file_name": att.name},
        )
        return Response(
            QuoteRequestAttachmentSerializer(att, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    def destroy(self, request, *args, **kwargs):
        qr, can_write, _ = self._check_access()
        if not can_write:
            return Response(
                {"detail": "Only the customer can remove attachments, and only when the request is in draft."},
                status=status.HTTP_403_FORBIDDEN,
            )
        response = super().destroy(request, *args, **kwargs)
        from quotes.artwork_review import clear_review, latest_attachment, mark_pending

        remaining = latest_attachment(qr)
        if remaining is None:
            clear_review(qr)
        else:
            mark_pending(qr, remaining)
        return response


def _can_access_quote_request_attachment(*, user, quote_request: QuoteRequest) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    if quote_request.created_by_id == user.id or quote_request.on_behalf_of_id == user.id:
        return True
    if quote_request.assigned_manager_id == user.id:
        return True
    if quote_request.shop_id and quote_request.shop.owner_id == user.id:
        return True
    if quote_request.managed_jobs.filter(broker=user).exists():
        return True
    return False


class QuoteRequestAttachmentDownloadView(ForceJSONNegotiationMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        attachment = get_object_or_404(
            QuoteRequestAttachment.objects.select_related(
                "quote_request",
                "quote_request__shop",
                "quote_request__assigned_manager",
                "quote_request__on_behalf_of",
            ),
            pk=pk,
        )
        if not _can_access_quote_request_attachment(user=request.user, quote_request=attachment.quote_request):
            return Response({"detail": "Not authorized."}, status=status.HTTP_403_FORBIDDEN)
        if not attachment.file:
            return Response({"detail": "File is not available for download."}, status=status.HTTP_404_NOT_FOUND)
        return FileResponse(
            attachment.file.open("rb"),
            as_attachment=True,
            filename=attachment.name or attachment.file.name.rsplit("/", 1)[-1],
        )


class QuoteAttachmentViewSet(viewsets.ModelViewSet):
    """
    GET/POST /sent-quotes/{id}/attachments/
    DELETE /sent-quotes/{id}/attachments/{pk}/

    Shop owner only. Ownership enforced via get_queryset and perform_create.
    """

    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "delete"]

    def get_queryset(self):
        quote_pk = self.kwargs["quote_pk"]
        user = self.request.user
        qs = QuoteAttachment.objects.filter(quote_id=quote_pk)
        if not user.is_staff:
            qs = qs.filter(quote__shop__owner=user)
        return qs

    def get_serializer_class(self):
        if self.action == "create":
            return QuoteAttachmentUploadSerializer
        return QuoteAttachmentSerializer

    def perform_create(self, serializer):
        quote = get_object_or_404(
            Quote.objects.filter(shop__owner=self.request.user)
            if not self.request.user.is_staff
            else Quote.objects.all(),
            pk=self.kwargs["quote_pk"],
        )
        serializer.save(quote=quote)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            QuoteAttachmentSerializer(serializer.instance).data,
            status=status.HTTP_201_CREATED,
        )


class ClientMessageInboxViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def _base_queryset(self, request):
        return QuoteRequestMessage.objects.filter(
            quote_request__created_by=request.user,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
        ).select_related("quote_request", "shop", "quote")

    def list(self, request):
        queryset = self._base_queryset(request).filter(
            direction=QuoteRequestMessage.Direction.INBOUND,
        ).order_by("-sent_at", "-created_at", "-id")
        return Response(QuoteInboxMessageSerializer(queryset, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="outbox")
    def outbox(self, request):
        queryset = self._base_queryset(request).filter(
            direction=QuoteRequestMessage.Direction.OUTBOUND,
        ).order_by("-sent_at", "-created_at", "-id")
        return Response(QuoteInboxMessageSerializer(queryset, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        count = self._base_queryset(request).filter(
            direction=QuoteRequestMessage.Direction.INBOUND,
            read_at__isnull=True,
        ).count()
        return Response({"unread_count": count})

    @action(detail=True, methods=["post"], url_path="read")
    def read(self, request, pk=None):
        message = get_object_or_404(self._base_queryset(request), pk=pk)
        mark_message_read(message)
        return Response(QuoteInboxMessageSerializer(message, context={"request": request}).data)

    @action(detail=False, methods=["post"], url_path="mark-all-read")
    def mark_all_read(self, request):
        updated = mark_messages_read(
            self._base_queryset(request).filter(direction=QuoteRequestMessage.Direction.INBOUND)
        )
        return Response({"marked_read": updated})


class ShopMessageInboxViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def _accessible_shop_ids(self, request):
        return list(
            Shop.objects.filter(
                Q(owner=request.user)
            ).values_list("id", flat=True).distinct()
        )

    def _base_queryset(self, request):
        return QuoteRequestMessage.objects.filter(
            shop_id__in=self._accessible_shop_ids(request),
            recipient_role=QuoteRequestMessage.RecipientRole.SHOP_OWNER,
        ).select_related("quote_request", "shop", "quote")

    def list(self, request):
        queryset = self._base_queryset(request).filter(
            direction=QuoteRequestMessage.Direction.INBOUND,
        ).order_by("-sent_at", "-created_at", "-id")
        return Response(QuoteInboxMessageSerializer(queryset, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="outbox")
    def outbox(self, request):
        queryset = self._base_queryset(request).filter(
            direction=QuoteRequestMessage.Direction.OUTBOUND,
        ).order_by("-sent_at", "-created_at", "-id")
        return Response(QuoteInboxMessageSerializer(queryset, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        count = self._base_queryset(request).filter(
            direction=QuoteRequestMessage.Direction.INBOUND,
            read_at__isnull=True,
        ).count()
        return Response({"unread_count": count})

    @action(detail=True, methods=["post"], url_path="read")
    def read(self, request, pk=None):
        message = get_object_or_404(self._base_queryset(request), pk=pk)
        mark_message_read(message)
        return Response(QuoteInboxMessageSerializer(message, context={"request": request}).data)

    @action(detail=False, methods=["post"], url_path="mark-all-read")
    def mark_all_read(self, request):
        updated = mark_messages_read(
            self._base_queryset(request).filter(direction=QuoteRequestMessage.Direction.INBOUND)
        )
        return Response({"marked_read": updated})
