"""HTTP surface for the managed-client flow (law 10.4-10.6).

Manager endpoints (active role ``partner``):

* create a quote request on behalf of a client,
* create/replace a signed single-job client link and deliver it,
* revoke a link.

Public endpoints (rate-limited, ``AllowAny``):

* open a link (buyer projection only),
* request and verify an OTP,
* perform the three OTP-gated actions: artwork upload, price/date
  acknowledgement and payment initiation.
"""
from __future__ import annotations

from django.conf import settings
from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.services.phone import normalize_phone
from api.permissions import manager_verification_block
from accounts.services.roles import (
    CANONICAL_PARTNER_ROLE,
    ActiveRoleNotHeld,
    get_request_active_role_raw,
    validate_active_role,
)
from clients.models import ClientLink, MessageDelivery
from clients.serializers import (
    CreateRequestForClientSerializer,
    OtpRequestSerializer,
    OtpVerifySerializer,
    build_link_offer,
    build_link_payload,
)
from clients.services import links as link_service
from clients.services.managed_clients import (
    ManagedClientError,
    create_request_for_client,
    log_client_event,
)
from clients.services.messaging import send_client_message
from clients.services.otp import (
    OtpError,
    OtpLocked,
    OtpThrottled,
    request_otp,
    validate_action_token,
    verify_otp,
)
from clients.throttling import (
    ClientLinkViewThrottle,
    ClientOtpRequestThrottle,
    ClientOtpVerifyThrottle,
)
from quotes.choices import QuoteStatus
from quotes.models import QuoteRequest
from quotes.traffic_source import traffic_source_from_request


def _client_ip(request) -> str | None:
    # Audit #10b: X-Forwarded-For only from our own proxies.
    from common.client_ip import resolve_client_ip

    return resolve_client_ip(request)


class IsManagerActor(BasePermission):
    """Only an account acting as a manager (active role ``partner``)."""

    message = "Only a manager can do this."

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        try:
            active_role = validate_active_role(user, get_request_active_role_raw(request))
        except ActiveRoleNotHeld as exc:
            self.message = str(exc)
            return False
        if active_role != CANONICAL_PARTNER_ROLE:
            self.message = "Only a manager can do this."
            return False
        return True


def _manager_requests(user):
    return QuoteRequest.objects.filter(
        Q(created_by_manager=user) | Q(created_by=user) | Q(assigned_manager=user)
    )


def _link_client_phone(link: ClientLink) -> str:
    try:
        return normalize_phone(link.quote_request.customer_phone)
    except Exception:
        return ""


def _delivery_payload(delivery) -> dict | None:
    if delivery is None:
        return None
    return {
        "id": delivery.id,
        "status": delivery.status,
        "channel": delivery.channel,
        "provider": delivery.provider,
    }


def _otp_token_from_request(request) -> str:
    return str(
        request.data.get("otp_token")
        or request.query_params.get("otp_token")
        or request.headers.get("X-Printy-Otp")
        or ""
    ).strip()


class ManagerCreateClientRequestView(APIView):
    """Law 10.5: create a quote request on behalf of a client."""

    permission_classes = [IsAuthenticated, IsManagerActor]

    def post(self, request):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        serializer = CreateRequestForClientSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            quote_request, client_user, invite = create_request_for_client(
                manager=request.user,
                name=data["name"],
                phone=data["phone"],
                contact_permitted=data["contact_permitted"],
                email=data.get("email", ""),
                company=data.get("company", ""),
                details=data.get("details", {}),
                notes=data.get("notes", ""),
                delivery_preference=data.get("delivery_preference", ""),
                traffic_source=traffic_source_from_request(request),
            )
        except ManagedClientError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        invite_payload = None
        if invite is not None:
            from accounts.services.client_invites import build_invite_claim_url

            invite_payload = {
                "id": invite.id,
                "claim_token": invite.token,
                "claim_url": build_invite_claim_url(invite),
                "expires_at": invite.expires_at.isoformat() if invite.expires_at else None,
            }

        from jobs.job_codes import quote_request_code

        return Response(
            {
                "quote_request_id": quote_request.id,
                "request_reference": quote_request.request_reference,
                "code": quote_request_code(quote_request),
                "client_id": getattr(client_user, "id", None),
                "on_behalf_of": quote_request.on_behalf_of_id,
                "created_by_manager": quote_request.created_by_manager_id,
                "client_contact_permitted": True,
                "client_name": quote_request.customer_name,
                "client_phone": quote_request.customer_phone,
                "status": quote_request.status,
                "invite": invite_payload,
            },
            status=status.HTTP_201_CREATED,
        )


class ManagerCreateClientLinkView(APIView):
    """Law 10.6: create (and replace) a signed single-job link and deliver it.

    ``GET`` reports the current link's status (sent/viewed/expired/revoked) so
    the manager UI can show it without guessing; ``POST`` creates/replaces the
    link and delivers it.
    """

    permission_classes = [IsAuthenticated, IsManagerActor]

    def get(self, request, pk):
        quote_request = _manager_requests(request.user).filter(pk=pk).first()
        if quote_request is None:
            return Response({"detail": "Quote request not found."}, status=status.HTTP_404_NOT_FOUND)

        link = link_service.latest_link_for(quote_request)
        delivery = quote_request.message_deliveries.order_by("-created_at", "-id").first()
        return Response(
            {
                "quote_request_id": quote_request.id,
                "has_link": link is not None,
                "link_id": link.id if link is not None else None,
                "token": link.token if link is not None else None,
                "url": link.url if link is not None else None,
                "status": link_service.link_status(link),
                "sent_at": link.created_at.isoformat() if link is not None else None,
                "viewed_at": link.last_used_at.isoformat() if link is not None and link.last_used_at else None,
                "view_count": link.use_count if link is not None else 0,
                "expires_at": link.expires_at.isoformat() if link is not None else None,
                "is_active": bool(link.is_active_now) if link is not None else False,
                "delivery": _delivery_payload(delivery),
            }
        )

    def post(self, request, pk):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        quote_request = _manager_requests(request.user).filter(pk=pk).first()
        if quote_request is None:
            return Response({"detail": "Quote request not found."}, status=status.HTTP_404_NOT_FOUND)

        link = link_service.create_client_link(quote_request=quote_request, manager=request.user)

        delivery = None
        channel = str(request.data.get("channel") or MessageDelivery.Channel.SMS).strip().lower()
        if channel not in {MessageDelivery.Channel.SMS, MessageDelivery.Channel.WHATSAPP}:
            channel = MessageDelivery.Channel.SMS
        if _link_client_phone(link):
            from jobs.job_codes import quote_request_code

            delivery = send_client_message(
                recipient=quote_request.customer_phone,
                message=f"Track or pay for {quote_request_code(quote_request)}: {link.url}",
                channel=channel,
                manager_name=getattr(request.user, "name", ""),
                quote_request=quote_request,
                client=quote_request.on_behalf_of,
            )

        log_client_event(
            quote_request,
            event="client_link_created",
            actor=request.user,
            link_id=link.id,
            channel=channel,
        )

        return Response(
            {
                "link_id": link.id,
                "token": link.token,
                "url": link.url,
                "expires_at": link.expires_at.isoformat(),
                "delivery": _delivery_payload(delivery),
            },
            status=status.HTTP_201_CREATED,
        )


class ManagerRevokeClientLinkView(APIView):
    """Law 10.6: a manager may revoke a link."""

    permission_classes = [IsAuthenticated, IsManagerActor]

    def post(self, request, pk):
        blocked = manager_verification_block(request.user)
        if blocked is not None:
            return blocked
        link = (
            ClientLink.objects.filter(pk=pk)
            .filter(quote_request__in=_manager_requests(request.user))
            .select_related("quote_request")
            .first()
        )
        if link is None:
            return Response({"detail": "Link not found."}, status=status.HTTP_404_NOT_FOUND)
        link_service.revoke_client_link(link, manager=request.user)
        log_client_event(quote_request=link.quote_request, event="client_link_revoked", actor=request.user, link_id=link.id)
        return Response({"detail": "Link revoked.", "link_id": link.id, "revoked_at": link.revoked_at.isoformat()})


class ClientMyManagersView(APIView):
    """Law 13: the managers this client is related to, derived - never stored.

    Display only. The list is built from the client's origin manager plus every manager
    with a paid job for them, and it is never consulted for a fee decision.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        if getattr(request.user, "role", "") != "client":
            return Response(
                {"detail": "Only client accounts have a manager list."},
                status=status.HTTP_403_FORBIDDEN,
            )

        from accounts.services.manager_relationships import managers_for_client

        results = managers_for_client(request.user, request=request)
        response = Response({"results": results, "count": len(results)})
        # Per-client data: never cache it in a shared proxy.
        response["Cache-Control"] = "private, no-store"
        return response


class ClientLinkView(APIView):
    """Law 10.6: view the one quote/job a link opens (buyer projection only)."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ClientLinkViewThrottle]

    def get(self, request, token):
        link = link_service.resolve_active_link(token)
        if link is None:
            return Response({"detail": "This link is invalid, expired or has been replaced."}, status=status.HTTP_404_NOT_FOUND)

        link_service.record_link_use(
            link,
            ip_address=_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
        return Response(build_link_payload(link.quote_request))


class ClientLinkOtpRequestView(APIView):
    """Law 10.4: send an OTP before any action on the link."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ClientOtpRequestThrottle]

    def post(self, request, token):
        link = link_service.resolve_active_link(token)
        if link is None:
            return Response({"detail": "This link is invalid, expired or has been replaced."}, status=status.HTTP_404_NOT_FOUND)

        serializer = OtpRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        quote_request = link.quote_request
        phone = _link_client_phone(link)
        if not phone:
            return Response({"detail": "This link has no phone number on the job."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            challenge, code = request_otp(phone_normalized=phone, quote_request=quote_request)
        except OtpThrottled as exc:
            return Response(
                {"detail": str(exc), "retry_after_seconds": exc.retry_after_seconds},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        except OtpError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        delivery = send_client_message(
            recipient=phone,
            message=f"Your Printy verification code is {code}.",
            manager_name=getattr(quote_request.created_by_manager, "name", ""),
            quote_request=quote_request,
            client=quote_request.on_behalf_of,
            redact=(code,),
        )
        # Audit #7: never tell the client a code is on its way when it is not.
        if delivery.status == MessageDelivery.Status.FAILED:
            return Response(
                {"detail": "We could not send a verification code right now. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        body = {
            "detail": "We sent a verification code to your phone.",
            "expires_at": challenge.expires_at.isoformat(),
            "resend_cooldown_seconds": int(getattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 60)),
        }
        # Test seam only: the plaintext code is never echoed in production.
        if getattr(settings, "CLIENT_OTP_ECHO", False):
            body["code"] = code
        return Response(body)


class ClientLinkOtpVerifyView(APIView):
    """Law 10.4: verify the OTP and return the action token."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ClientOtpVerifyThrottle]

    def post(self, request, token):
        link = link_service.resolve_active_link(token)
        if link is None:
            return Response({"detail": "This link is invalid, expired or has been replaced."}, status=status.HTTP_404_NOT_FOUND)

        serializer = OtpVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        quote_request = link.quote_request
        phone = _link_client_phone(link)
        if not phone:
            return Response({"detail": "This link has no phone number on the job."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            challenge = verify_otp(
                phone_normalized=phone,
                code=serializer.validated_data["code"],
                quote_request=quote_request,
            )
        except OtpLocked as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        except OtpError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "detail": "Phone verified.",
                "otp_token": challenge.verified_token,
                "expires_at": challenge.expires_at.isoformat(),
                "offer": build_link_offer(quote_request),
            }
        )


class ClientLinkActionView(APIView):
    """Base for the three OTP-gated client actions (law 10.4)."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def _authorized_link(self, request, token):
        link = link_service.resolve_active_link(token)
        if link is None:
            return None, Response(
                {"detail": "This link is invalid, expired or has been replaced."},
                status=status.HTTP_404_NOT_FOUND,
            )
        phone = _link_client_phone(link)
        if not validate_action_token(_otp_token_from_request(request), quote_request=link.quote_request, phone_normalized=phone):
            return None, Response(
                {"detail": "Verify your phone with the code we sent before continuing."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return link, None


class ClientLinkArtworkView(ClientLinkActionView):
    """OTP-gated artwork upload (law 10.4).

    Audit #7: the file used to be dropped - the view logged a filename and
    returned 202 without saving anything. It is now validated (common.uploads:
    type allowlist, 50MB cap, magic bytes) and stored as the request's current
    artwork, which goes to the manager for review exactly like a signed-in
    buyer upload (QuoteRequestAttachmentViewSet.create). 202 is returned only
    after the file is saved.
    """

    _CLOSED_STATUSES = {
        QuoteStatus.ACCEPTED,
        QuoteStatus.REJECTED,
        QuoteStatus.EXPIRED,
        QuoteStatus.CLOSED,
        QuoteStatus.CANCELLED,
    }

    def post(self, request, token):
        link, error = self._authorized_link(request, token)
        if error is not None:
            return error

        import logging

        from django.db import transaction

        from common.uploads import ARTWORK, validate_upload
        from quotes.artwork_review import mark_pending
        from quotes.models import QuoteRequestAttachment

        quote_request = link.quote_request
        if quote_request.status in self._CLOSED_STATUSES:
            return Response(
                {"detail": "Artwork for this request can no longer be changed here. Contact your manager."},
                status=status.HTTP_409_CONFLICT,
            )

        upload = request.FILES.get("file")
        if upload is None:
            return Response({"detail": "Choose an artwork file to upload."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            checked = validate_upload(upload, ARTWORK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                attachment = QuoteRequestAttachment.objects.create(
                    quote_request=quote_request,
                    file=upload,
                    name=checked.filename,
                )
                mark_pending(quote_request, attachment)
        except Exception:
            logging.getLogger(__name__).exception(
                "client_link_artwork_save_failed quote_request_id=%s", quote_request.id
            )
            return Response(
                {"detail": "We could not save your artwork. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        log_client_event(
            quote_request,
            event="client_artwork_uploaded",
            filename=checked.filename,
            size=checked.size,
            attachment_id=attachment.id,
            via="client_link",
        )
        return Response(
            {
                "detail": "Artwork received.",
                "attachment_id": attachment.id,
                "filename": checked.filename,
                "size": checked.size,
            },
            status=status.HTTP_202_ACCEPTED,
        )


class ClientLinkAcknowledgeView(ClientLinkActionView):
    """OTP-gated price/date acknowledgement (law 10.4).

    Audit #7: this used to write ``price_acknowledged_at``/``date_acknowledged_at``
    keys into ``request_snapshot`` JSON, which nothing reads, so
    ``price_updated``/``date_updated`` stayed set and payment stayed blocked.
    It now calls the canonical services (quotes.overrides.acknowledge_price_update
    and jobs.timing_services.acknowledge_date_update), which clear the flags,
    stamp the model fields and, for a date, apply the new due date.
    """

    def post(self, request, token):
        link, error = self._authorized_link(request, token)
        if error is not None:
            return error
        kind = str(request.data.get("acknowledge") or "both").strip().lower()
        if kind not in {"price", "date", "both"}:
            return Response({"detail": "acknowledge must be price, date or both."}, status=status.HTTP_400_BAD_REQUEST)

        from jobs.timing_services import acknowledge_date_update
        from quotes.overrides import acknowledge_price_update

        quote_request = link.quote_request
        # The client usually has no account; the acknowledgement is attributed
        # to the on_behalf_of account when there is one, never to the manager.
        actor = quote_request.on_behalf_of
        acknowledged = []
        # Only a pending change is acknowledged: re-running the date service
        # without one would re-apply a stale date_updated_new as the due date.
        if kind in {"price", "both"} and quote_request.price_updated:
            acknowledge_price_update(quote_request=quote_request, user=actor)
            acknowledged.append("price")
        if kind in {"date", "both"} and quote_request.date_updated:
            acknowledge_date_update(quote_request=quote_request, user=actor)
            acknowledged.append("date")
        quote_request.refresh_from_db()
        log_client_event(
            quote_request, event="client_acknowledged", kind=kind, acknowledged=acknowledged, via="client_link"
        )

        def _iso(value):
            return value.isoformat() if value else None

        return Response(
            {
                "detail": "Thank you — your acknowledgement is recorded.",
                "acknowledged": kind,
                "acknowledged_changes": acknowledged,
                "price_updated": bool(quote_request.price_updated),
                "date_updated": bool(quote_request.date_updated),
                "price_acknowledged_at": _iso(quote_request.price_acknowledged_at),
                "date_acknowledged_at": _iso(quote_request.date_acknowledged_at),
                "due_date": _iso(quote_request.due_date),
            }
        )


def _link_artwork_block(quote_request) -> str | None:
    """The artwork payment block for a link's request (same rules as api.payment_views)."""
    from api.payment_views import _managed_job_artwork_block, _request_artwork_block

    managed_job = quote_request.managed_jobs.order_by("-id").first()
    if managed_job is not None:
        return _managed_job_artwork_block(managed_job)
    return _request_artwork_block(quote_request)


class ClientLinkPaymentView(ClientLinkActionView):
    """OTP-gated payment initiation (law 10.4).

    Creates the single Printy custody payment for the accepted quote. The
    Daraja STK request itself is unchanged and remains the caller's existing
    flow (law 10.7 is out of scope for this batch); this endpoint only enforces
    the OTP gate and records the initiation.
    """

    def post(self, request, token):
        link, error = self._authorized_link(request, token)
        if error is not None:
            return error

        from django.core.exceptions import ValidationError as DjangoValidationError

        from payments.services import (
            create_payment_for_quote,
            initiate_stk_push,
            normalize_mpesa_phone,
        )
        from quotes.acceptance import accept_quote_for_payment
        from quotes.choices import QuoteOfferStatus, QuoteStatus
        from quotes.models import Quote

        quote_request = link.quote_request
        phone = _link_client_phone(link)

        # Audit #7: the artwork gate applies to the link exactly as to the
        # signed-in STK view, and it is checked BEFORE anything is accepted or
        # a payment row is created.
        artwork_block = _link_artwork_block(quote_request)
        if artwork_block:
            return Response(
                {"detail": artwork_block, "artwork_payment_block_reason": artwork_block},
                status=status.HTTP_400_BAD_REQUEST,
            )

        quote = (
            Quote.objects.filter(quote_request=quote_request, status=QuoteStatus.ACCEPTED)
            .order_by("-id")
            .first()
        )
        accepted_now = False

        if quote is None:
            # LAW 10: a sent quote can be paid without an account. The signed single-job
            # link plus the verified OTP on the phone on the job are the capability, so
            # the acceptance is recorded with no acting account.
            quote = (
                Quote.objects.filter(
                    quote_request=quote_request,
                    status__in=[
                        QuoteOfferStatus.SENT,
                        QuoteOfferStatus.REVISED,
                        QuoteOfferStatus.MODIFIED,
                    ],
                )
                .order_by("-created_at", "-id")
                .first()
            )
            if quote is None:
                return Response(
                    {"detail": "This request has no sent quote to pay yet."},
                    status=status.HTTP_409_CONFLICT,
                )
            try:
                quote, payment = accept_quote_for_payment(
                    quote=quote,
                    accepted_by=None,
                    payer_phone=phone,
                    authorized=True,
                )
            except DjangoValidationError as exc:
                return Response({"detail": "; ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
            accepted_now = True
        else:
            # The client usually has no account: the payer is the on_behalf_of account
            # when one exists, never the manager who prepared the quote.
            try:
                payment = create_payment_for_quote(
                    quote=quote,
                    payer=quote_request.on_behalf_of,
                    payer_phone=phone or quote_request.customer_phone or "",
                )
            except Exception as exc:  # surfaces service validation messages as a 400
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Push the STK to the phone on the job (LAW 10: M-Pesa, no account needed).
        stk_request = None
        payment_phone = phone or ""
        if payment_phone:
            try:
                payment_phone = normalize_mpesa_phone(payment_phone)
            except DjangoValidationError:
                payment_phone = ""
        stk_error = None
        if payment_phone:
            try:
                stk_request = initiate_stk_push(payment=payment, phone_number=payment_phone)
            except NotImplementedError as exc:
                stk_error = str(exc)
            except (DjangoValidationError, ValueError) as exc:
                stk_error = "; ".join(getattr(exc, "messages", [str(exc)]))
        payment.refresh_from_db()

        log_client_event(
            quote_request,
            event="client_payment_initiated",
            payment_id=payment.id,
            accepted_now=accepted_now,
            via="client_link",
        )
        return Response(
            {
                "detail": "Payment initiated.",
                "payment_id": payment.id,
                "status": payment.status,
                "amount": str(payment.amount),
                "quote_id": quote.id,
                "quote_status": quote.status,
                "accepted_now": accepted_now,
                # No Daraja identifiers on this signed-out response (audit #1):
                # nothing on the link flow consumes them, and they are what a
                # forged callback would need.
                "stk_status": stk_request.status if stk_request else None,
                "stk_error": stk_error,
            },
            status=status.HTTP_201_CREATED,
        )
