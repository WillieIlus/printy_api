"""Read-only admin desk resource endpoints.

These endpoints fill the gaps the simplified dashboard left open: listing and
inspecting users, shops, quote requests, quotes, managed jobs and payments with
server-side search, filtering and pagination. They only expose data a platform
super-admin is already allowed to see and never change business rules; writes
continue to go through the existing admin endpoints (verification decisions,
custody release, dispute resolution, payout retry/approve, payment review,
broker active toggle).
"""
from __future__ import annotations

from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.services.capabilities import get_account_capabilities
from accounts.services.roles import build_auth_role_payload
from api.admin_audit import admin_audit_history, last_admin_audit
from api.admin_ops_views import (
    _custody_row,
    _dispute_row,
    _job_amounts,
    _manager_row,
    _manager_status,
    _printer_row,
    _printer_status,
)
from api.admin_pagination import paginate_rows
from api.permissions import IsSuperUser
from api.visibility import OPS_ACTOR
from jobs import auto_payouts
from jobs.auto_payouts import job_money_summary
from jobs.card_projection import build_job_card
from jobs.choices import (
    ManagedJobExceptionStatus,
    ManagedJobStatus,
)
from jobs.file_services import get_visible_job_files_for_actor
from jobs.models import ManagedJob, ManagedJobPayout
from jobs.order_events import order_events_for_quote_request, serialize_order_event
from jobs.serializers import JobFileSerializer, JobStatusEventSerializer
from payments.models import Payment
from quotes.financial_split_actor_serializers import QuoteFinancialSplitAdminSerializer
from quotes.models import Quote, QuoteRequest
from shops.models import Shop

ADMIN_PERMISSIONS = [IsAuthenticated, IsSuperUser]
MANAGER_ROLES = {User.Role.PARTNER, User.Role.BROKER}
DISPUTE_EXCEPTION = str(ManagedJobExceptionStatus.DISPUTE_OPEN)
DISPUTED_STATUS = str(ManagedJobStatus.DISPUTED)


def _iso(value):
    return value.isoformat() if value is not None else None


def _dec(value):
    return str(value) if value is not None else None


def _bool_param(params, key):
    raw = params.get(key)
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return None


def _apply_date_range(qs, params, field="created_at", start_key="date_from", end_key="date_to"):
    start = str(params.get(start_key) or "").strip()
    end = str(params.get(end_key) or "").strip()
    if start:
        if len(start) > 10:
            parsed = parse_datetime(start)
            if parsed is not None:
                qs = qs.filter(**{f"{field}__gte": parsed})
        else:
            parsed_date = parse_date(start)
            if parsed_date is not None:
                qs = qs.filter(**{f"{field}__date__gte": parsed_date})
    if end:
        if len(end) > 10:
            parsed = parse_datetime(end)
            if parsed is not None:
                qs = qs.filter(**{f"{field}__lte": parsed})
        else:
            parsed_date = parse_date(end)
            if parsed_date is not None:
                qs = qs.filter(**{f"{field}__date__lte": parsed_date})
    return qs


def _user_display(user):
    if user is None:
        return ""
    return getattr(user, "name", "") or getattr(user, "email", "") or ""


def _user_contact(user):
    if user is None:
        return {"id": None, "name": "", "email": "", "phone": ""}
    profile = getattr(user, "profile", None)
    return {
        "id": user.id,
        "name": _user_display(user),
        "email": user.email or "",
        "phone": getattr(profile, "phone", "") or "",
    }


def _job_brief(job: ManagedJob) -> dict:
    shop = getattr(job, "assigned_shop", None)
    return {
        "id": job.id,
        "managed_reference": job.managed_reference or f"MJ-{job.id}",
        "title": job.title,
        "status": job.status,
        "status_label": job.get_status_display(),
        "payment_status": job.payment_status,
        "payment_status_label": job.get_payment_status_display(),
        "dispute_open": bool(job.dispute_open),
        "payout_hold": bool(job.payout_hold),
        "client_id": job.client_id,
        "client_name": _user_display(getattr(job, "client", None)),
        "manager_id": job.broker_id,
        "manager_name": _user_display(getattr(job, "broker", None)),
        "shop_id": job.assigned_shop_id,
        "shop_name": getattr(shop, "name", "") if shop else "",
        "client_total": _dec(job.client_total),
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
    }


def _quote_request_brief(qr: QuoteRequest) -> dict:
    return {
        "id": qr.id,
        "reference": getattr(qr, "ticket_reference", "") or qr.request_reference or f"JT-{qr.id}",
        "status": qr.status,
        "status_label": qr.get_status_display(),
        "customer_name": qr.customer_name,
        "customer_email": qr.customer_email or "",
        "customer_phone": qr.customer_phone or "",
        "created_by_id": qr.created_by_id,
        "created_by_name": _user_display(getattr(qr, "created_by", None)),
        "assigned_manager_id": qr.assigned_manager_id,
        "assigned_manager_name": _user_display(getattr(qr, "assigned_manager", None)),
        "shop_id": qr.shop_id,
        "shop_name": getattr(getattr(qr, "shop", None), "name", "") or "",
        "created_at": _iso(qr.created_at),
        "updated_at": _iso(qr.updated_at),
    }


def _quote_brief(quote: Quote) -> dict:
    split = getattr(quote, "financial_split", None)
    request = getattr(quote, "quote_request", None)
    shop = getattr(quote, "shop", None)
    return {
        "id": quote.id,
        "reference": quote.quote_reference or f"Q-{quote.id}",
        "status": quote.status,
        "status_label": quote.get_status_display(),
        "total": _dec(quote.total),
        "client_total": _dec(getattr(split, "client_total", None)),
        "currency": getattr(split, "currency", None) or "KES",
        "quote_request_id": quote.quote_request_id,
        "quote_request_reference": getattr(request, "request_reference", "") or "",
        "customer_name": getattr(request, "customer_name", "") or "",
        "customer_email": getattr(request, "customer_email", "") or "",
        "shop_id": quote.shop_id,
        "shop_name": getattr(shop, "name", "") or "",
        "created_by_id": quote.created_by_id,
        "created_by_name": _user_display(getattr(quote, "created_by", None)),
        "revision_number": quote.revision_number,
        "created_at": _iso(quote.created_at),
        "sent_at": _iso(quote.sent_at),
        "accepted_at": _iso(quote.accepted_at),
        "expires_at": _iso(quote.expires_at),
        "estimated_ready_at": _iso(quote.estimated_ready_at),
        "is_expired": bool(quote.is_expired),
    }


def _payment_brief(payment: Payment) -> dict:
    quote = getattr(payment, "quote", None)
    request = getattr(quote, "quote_request", None) if quote else None
    job = getattr(payment, "managed_job", None)
    payer = getattr(payment, "payer", None)
    return {
        "id": payment.id,
        "reference": payment.account_reference or payment.mpesa_receipt_number or f"PAY-{payment.id}",
        "status": payment.status,
        "status_label": payment.get_status_display(),
        "state": payment.state,
        "state_label": payment.state_label,
        "method": payment.method,
        "method_label": payment.get_method_display(),
        "provider": payment.provider,
        "amount": _dec(payment.amount),
        "currency": payment.currency,
        "expected_amount": _dec(payment.expected_amount),
        "received_amount": _dec(payment.received_amount),
        "account_reference": payment.account_reference,
        "mpesa_receipt_number": payment.mpesa_receipt_number or "",
        "checkout_request_id": payment.checkout_request_id or "",
        "merchant_request_id": payment.merchant_request_id or "",
        "payer_phone": payment.payer_phone or "",
        "payer_id": payment.payer_id,
        "payer_name": _user_display(payer),
        "payer_email": getattr(payer, "email", "") or "",
        "quote_id": payment.quote_id,
        "quote_reference": getattr(quote, "quote_reference", "") or "",
        "quote_request_id": getattr(quote, "quote_request_id", None),
        "quote_request_reference": getattr(request, "request_reference", "") or "",
        "managed_job_id": payment.managed_job_id,
        "managed_job_reference": getattr(job, "managed_reference", "") or "",
        "created_at": _iso(payment.created_at),
        "updated_at": _iso(payment.updated_at),
        "confirmed_at": _iso(payment.confirmed_at),
        "can_review": payment.status == Payment.STATUS_NEEDS_REVIEW,
        "can_recover": payment.status in {
            Payment.STATUS_PENDING,
            Payment.STATUS_PROCESSING,
            Payment.STATUS_NEEDS_REVIEW,
        },
        "last_decision": last_admin_audit(obj=payment),
    }


def _payout_brief(payout: ManagedJobPayout) -> dict:
    row = auto_payouts.payout_row(payout)
    recipient = getattr(payout, "recipient", None)
    profile = getattr(recipient, "profile", None) if recipient else None
    run = getattr(payout, "payout_run", None)
    name = _user_display(recipient)
    receipt = (
        payout.b2c_transaction_id
        or (getattr(run, "receipt", "") if run is not None else "")
        or ""
    )
    row.update(
        {
            "role": payout.recipient_role,
            "name": name,
            "recipient_name": name,
            "recipient_email": getattr(recipient, "email", "") or "",
            "recipient_phone": getattr(profile, "phone", "") or "",
            "created_at": _iso(payout.created_at),
            "failed_at": _iso(payout.failed_at),
            "can_retry": payout.status == ManagedJobPayout.STATUS_FAILED,
            "can_approve": payout.status == ManagedJobPayout.STATUS_NEEDS_REVIEW,
            "run_id": payout.payout_run_id,
            "receipt": receipt,
        }
    )
    return row


def _admin_audit_entries(obj, limit=25):
    return admin_audit_history(obj=obj, limit=limit)


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


def _user_row_factory(email_verified_ids: set[int]):
    def row(user: User) -> dict:
        profile = getattr(user, "profile", None)
        shops = list(user.owned_shops.all())
        shop_rows = [
            {
                "id": shop.id,
                "name": shop.name,
                "slug": shop.slug,
                "is_active": shop.is_active,
                "is_public": shop.is_public,
                "status": _printer_status(shop),
            }
            for shop in shops
        ]
        manager_status = None
        if user.role in MANAGER_ROLES:
            manager_status = _manager_status(profile) if profile is not None else "pending"
        verification_status = manager_status
        if verification_status is None and shop_rows:
            if any(shop["status"] == "verified" for shop in shop_rows):
                verification_status = "verified"
            elif all(shop["status"] == "rejected" for shop in shop_rows):
                verification_status = "rejected"
            else:
                verification_status = "pending"
        return {
            "id": user.id,
            "name": _user_display(user),
            "email": user.email or "",
            "username": user.username or "",
            "phone": getattr(profile, "phone", "") or "",
            "role": user.role,
            "role_label": user.get_role_display(),
            "is_active": bool(user.is_active),
            "is_staff": bool(user.is_staff),
            "is_superuser": bool(user.is_superuser),
            "is_system_account": bool(getattr(profile, "is_system_account", False)),
            "is_email_verified": user.id in email_verified_ids,
            "is_phone_verified": bool(
                getattr(profile, "phone", "") and getattr(profile, "phone_verified_at", None)
            ),
            "manager_verified": bool(getattr(profile, "manager_verified", False)),
            "broker_profile_active": bool(getattr(profile, "broker_profile_active", True)),
            "manager_speciality": getattr(profile, "manager_speciality", "") or "",
            "city": getattr(profile, "city", "") or "",
            "verification_status": verification_status,
            "shops": shop_rows,
            "date_joined": _iso(user.date_joined),
            "last_login": _iso(user.last_login),
        }

    return row


def _email_verified_ids(user_ids):
    from allauth.account.models import EmailAddress

    if not user_ids:
        return set()
    rows = EmailAddress.objects.filter(
        user_id__in=user_ids, primary=True, verified=True
    ).values_list("user_id", "email")
    users = dict(User.objects.filter(id__in=user_ids).values_list("id", "email"))
    return {
        user_id
        for user_id, email in rows
        if email and users.get(user_id) and email.lower() == users[user_id].lower()
    }


class AdminUserListView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        params = request.query_params
        qs = (
            User.objects.select_related("profile")
            .prefetch_related("owned_shops__rate_card_setup")
            .order_by("-date_joined", "-id")
        )
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(email__icontains=search)
                | Q(username__icontains=search)
                | Q(profile__phone__icontains=search)
                | Q(profile__phone_normalized__icontains=search)
            ).distinct()
        role = str(params.get("role") or "").strip()
        if role:
            qs = qs.filter(role=role)
        is_active = _bool_param(params, "is_active")
        if is_active is not None:
            qs = qs.filter(is_active=is_active)
        qs = _apply_date_range(qs, params, field="date_joined")

        rows = list(qs)
        verification = str(params.get("verification_status") or "").strip().lower()
        email_ids = _email_verified_ids([user.id for user in rows])
        row_fn = _user_row_factory(email_ids)
        if verification:
            rows = [user for user in rows if row_fn(user)["verification_status"] == verification]
        return paginate_rows(request, rows, row_fn, always=True)


class AdminUserDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, pk):
        user = get_object_or_404(
            User.objects.select_related("profile").prefetch_related("owned_shops__rate_card_setup"),
            pk=pk,
        )
        row_fn = _user_row_factory(_email_verified_ids([user.id]))
        base = row_fn(user)
        profile = getattr(user, "profile", None)
        role_payload = build_auth_role_payload(user, None)

        shops = list(user.owned_shops.all())
        quote_requests = list(
            QuoteRequest.objects.filter(
                Q(created_by=user)
                | Q(on_behalf_of=user)
                | Q(assigned_manager=user)
                | Q(created_by_manager=user)
            )
            .select_related("created_by", "assigned_manager", "shop")
            .distinct()
            .order_by("-created_at")[:25]
        )
        quotes = list(
            Quote.objects.filter(
                Q(created_by=user)
                | Q(quote_request__created_by=user)
                | Q(quote_request__on_behalf_of=user)
                | Q(shop__owner=user)
            )
            .select_related("quote_request", "shop", "created_by", "financial_split")
            .distinct()
            .order_by("-created_at")[:25]
        )
        jobs = list(
            ManagedJob.objects.filter(
                Q(client=user)
                | Q(broker=user)
                | Q(created_by=user)
                | Q(assigned_shop__owner=user)
                | Q(assignments__assigned_shop__owner=user)
            )
            .select_related("client", "broker", "assigned_shop")
            .distinct()
            .order_by("-created_at")[:25]
        )
        payments = list(
            Payment.objects.filter(payer=user)
            .select_related("payer", "quote__quote_request", "managed_job")
            .order_by("-created_at")[:25]
        )
        payouts = list(
            ManagedJobPayout.objects.filter(recipient=user)
            .select_related("managed_job", "recipient__profile")
            .order_by("-created_at")[:25]
        )

        return Response(
            {
                **base,
                "first_name": user.first_name or "",
                "last_name": user.last_name or "",
                "partner_profile_enabled": bool(user.partner_profile_enabled),
                "preferred_language": user.preferred_language or "",
                "roles": role_payload.get("roles", []),
                "primary_role": role_payload.get("primary_role", user.role),
                "capabilities": get_account_capabilities(user),
                "capability_overrides": user.capability_overrides or {},
                "profile": {
                    "bio": getattr(profile, "bio", "") or "",
                    "avatar": getattr(profile, "avatar", "") or "",
                    "phone": getattr(profile, "phone", "") or "",
                    "phone_verified_at": _iso(getattr(profile, "phone_verified_at", None)),
                    "address": getattr(profile, "address", "") or "",
                    "city": getattr(profile, "city", "") or "",
                    "state": getattr(profile, "state", "") or "",
                    "country": getattr(profile, "country", "") or "",
                    "postal_code": getattr(profile, "postal_code", "") or "",
                    "is_system_account": bool(getattr(profile, "is_system_account", False)),
                    "manager_verified": bool(getattr(profile, "manager_verified", False)),
                    "manager_verified_at": _iso(getattr(profile, "manager_verified_at", None)),
                    "broker_profile_active": bool(getattr(profile, "broker_profile_active", True)),
                    "manager_speciality": getattr(profile, "manager_speciality", "") or "",
                    "manager_business_name": getattr(profile, "manager_business_name", "") or "",
                    "manager_public_opt_in": bool(getattr(profile, "manager_public_opt_in", False)),
                    "origin_manager_id": getattr(profile, "origin_manager_id", None),
                    "accepts_new_jobs": bool(getattr(profile, "accepts_new_jobs", True)),
                    "max_concurrent_jobs": getattr(profile, "max_concurrent_jobs", None),
                },
                "shops": [
                    {
                        **_printer_row(shop),
                        "created_at": _iso(shop.created_at),
                        "phone_number": shop.phone_number or "",
                        "address_line": shop.address_line or "",
                    }
                    for shop in shops
                ],
                "quote_requests": [_quote_request_brief(qr) for qr in quote_requests],
                "quotes": [_quote_brief(quote) for quote in quotes],
                "managed_jobs": [_job_brief(job) for job in jobs],
                "payments": [_payment_brief(payment) for payment in payments],
                "payouts": [_payout_brief(payout) for payout in payouts],
                "can_toggle_broker_active": user.role in MANAGER_ROLES,
                "audit_history": _admin_audit_entries(profile) if profile is not None else [],
            }
        )


# ---------------------------------------------------------------------------
# Shops
# ---------------------------------------------------------------------------


def _shop_row(shop: Shop) -> dict:
    row = _printer_row(shop)
    row.update(
        {
            "owner_name": _user_display(getattr(shop, "owner", None)),
            "owner_email": getattr(getattr(shop, "owner", None), "email", "") or "",
            "phone_number": shop.phone_number or "",
            "business_email": shop.business_email or "",
            "public_email": shop.public_email or "",
            "public_whatsapp_number": shop.public_whatsapp_number or "",
            "address_line": shop.address_line or "",
            "service_area": shop.service_area or "",
            "verification_status": row.get("status"),
            "created_at": _iso(shop.created_at),
            "updated_at": _iso(shop.updated_at),
        }
    )
    return row


class AdminShopListView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        params = request.query_params
        qs = Shop.objects.select_related("owner", "owner__profile").order_by("name", "id")
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(slug__icontains=search)
                | Q(city__icontains=search)
                | Q(address_line__icontains=search)
                | Q(phone_number__icontains=search)
                | Q(owner__name__icontains=search)
                | Q(owner__email__icontains=search)
            ).distinct()
        status = str(params.get("status") or "").strip().lower()
        if status == "verified":
            qs = qs.filter(is_active=True, is_public=True, rate_card_setup__is_confirmed=True)
        elif status == "rejected":
            qs = qs.filter(is_active=False)
        elif status == "pending":
            qs = qs.filter(is_active=True).filter(
                Q(is_public=False)
                | Q(rate_card_setup__isnull=True)
                | Q(rate_card_setup__is_confirmed=False)
            )
        is_active = _bool_param(params, "is_active")
        if is_active is not None:
            qs = qs.filter(is_active=is_active)
        is_public = _bool_param(params, "is_public")
        if is_public is not None:
            qs = qs.filter(is_public=is_public)
        qs = _apply_date_range(qs, params, field="created_at")
        return paginate_rows(request, qs, _shop_row, always=True)


class AdminShopDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, pk):
        shop = get_object_or_404(
            Shop.objects.select_related("owner", "owner__profile", "rate_card_setup"),
            pk=pk,
        )
        base = _shop_row(shop)
        owner = shop.owner
        jobs = list(
            ManagedJob.objects.filter(
                Q(assigned_shop=shop) | Q(assignments__assigned_shop=shop)
            )
            .select_related("client", "broker", "assigned_shop")
            .distinct()
            .order_by("-created_at")[:25]
        )
        quotes = list(
            Quote.objects.filter(shop=shop)
            .select_related("quote_request", "shop", "created_by", "financial_split")
            .order_by("-created_at")[:25]
        )
        quote_requests = list(
            QuoteRequest.objects.filter(shop=shop)
            .select_related("created_by", "assigned_manager", "shop")
            .order_by("-created_at")[:25]
        )
        return Response(
            {
                **base,
                "description": shop.description or "",
                "turnaround_statement": shop.turnaround_statement or "",
                "standard_turnaround_hours": shop.standard_turnaround_hours,
                "opening_hours_text": shop.opening_hours_text or "",
                "state": shop.state or "",
                "country": shop.country or "",
                "zip_code": shop.zip_code or "",
                "latitude": _dec(shop.latitude),
                "longitude": _dec(shop.longitude),
                "currency": shop.currency,
                "is_vat_enabled": bool(shop.is_vat_enabled),
                "vat_rate": _dec(shop.vat_rate),
                "vat_mode": shop.vat_mode,
                "owner": _user_contact(owner),
                "owner_detail": {
                    "id": owner.id,
                    "name": _user_display(owner),
                    "email": owner.email or "",
                    "role": owner.role,
                    "role_label": owner.get_role_display(),
                    "is_active": bool(owner.is_active),
                    "date_joined": _iso(owner.date_joined),
                },
                "managers": [
                    {
                        "id": broker.id,
                        "name": _user_display(broker),
                        "email": getattr(broker, "email", "") or "",
                    }
                    for broker in {
                        job.broker for job in jobs if job.broker_id is not None
                    }
                ],
                "managed_jobs": [_job_brief(job) for job in jobs],
                "quotes": [_quote_brief(quote) for quote in quotes],
                "quote_requests": [_quote_request_brief(qr) for qr in quote_requests],
                "audit_history": _admin_audit_entries(shop),
                "can_decide": True,
            }
        )


# ---------------------------------------------------------------------------
# Quote requests
# ---------------------------------------------------------------------------


def _quote_request_row(qr: QuoteRequest) -> dict:
    items = list(qr.items.all()) if hasattr(qr, "_prefetched_objects_cache") and "items" in qr._prefetched_objects_cache else list(qr.items.all())
    first = items[0] if items else None
    product_name = getattr(getattr(first, "product", None), "name", "") if first else ""
    label = ""
    if first is not None:
        label = first.title or product_name or (first.spec_text or "")[:80] or "Print item"
    jobs = list(qr.managed_jobs.all()) if hasattr(qr, "_prefetched_objects_cache") and "managed_jobs" in qr._prefetched_objects_cache else []
    job = jobs[0] if jobs else None
    attachments = list(qr.attachments.all()) if hasattr(qr, "_prefetched_objects_cache") and "attachments" in qr._prefetched_objects_cache else []
    quotes = list(qr.quotes.all()) if hasattr(qr, "_prefetched_objects_cache") and "quotes" in qr._prefetched_objects_cache else []
    return {
        **_quote_request_brief(qr),
        "on_behalf_of_id": qr.on_behalf_of_id,
        "on_behalf_of_name": _user_display(getattr(qr, "on_behalf_of", None)),
        "created_by_manager_id": qr.created_by_manager_id,
        "created_by_email": getattr(getattr(qr, "created_by", None), "email", "") or "",
        "assigned_manager_email": getattr(getattr(qr, "assigned_manager", None), "email", "") or "",
        "item_count": getattr(qr, "item_count", len(items)),
        "attachment_count": getattr(qr, "attachment_count", len(attachments)),
        "quote_count": len(quotes),
        "product_name": product_name,
        "item_label": label,
        "quantity": getattr(first, "quantity", None),
        "managed_job_id": job.id if job else None,
        "managed_job_reference": job.managed_reference if job else "",
        "managed_job_status": job.status if job else "",
        "request_snapshot": qr.request_snapshot,
    }


class AdminQuoteRequestListView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        params = request.query_params
        qs = (
            QuoteRequest.objects.select_related(
                "created_by", "assigned_manager", "on_behalf_of", "created_by_manager", "shop"
            )
            .prefetch_related("items__product", "attachments", "quotes", "managed_jobs")
            .annotate(
                item_count=Count("items", distinct=True),
                attachment_count=Count("attachments", distinct=True),
            )
            .order_by("-created_at", "-id")
        )
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(request_reference__icontains=search)
                | Q(customer_name__icontains=search)
                | Q(customer_email__icontains=search)
                | Q(customer_phone__icontains=search)
                | Q(created_by__name__icontains=search)
                | Q(created_by__email__icontains=search)
                | Q(assigned_manager__name__icontains=search)
                | Q(assigned_manager__email__icontains=search)
                | Q(shop__name__icontains=search)
                | Q(items__title__icontains=search)
                | Q(items__product__name__icontains=search)
            ).distinct()
        status = str(params.get("status") or "").strip()
        if status:
            qs = qs.filter(status=status)
        assigned_manager = str(params.get("assigned_manager") or "").strip()
        if assigned_manager:
            qs = qs.filter(assigned_manager_id=assigned_manager)
        shop = str(params.get("shop") or "").strip()
        if shop:
            qs = qs.filter(shop_id=shop)
        created_by = str(params.get("created_by") or "").strip()
        if created_by:
            qs = qs.filter(created_by_id=created_by)
        qs = _apply_date_range(qs, params, field="created_at")
        return paginate_rows(request, qs, _quote_request_row, always=True)


class AdminQuoteRequestDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, pk):
        qr = get_object_or_404(
            QuoteRequest.objects.select_related(
                "created_by", "assigned_manager", "on_behalf_of", "created_by_manager",
                "shop", "source_draft",
            ).prefetch_related(
                "items__product", "items__paper", "items__machine", "attachments",
                "quotes__shop", "quotes__financial_split", "managed_jobs",
            ),
            pk=pk,
        )
        base = _quote_request_row(qr)
        items = [
            {
                "id": item.id,
                "item_type": item.item_type,
                "title": item.title,
                "product_id": item.product_id,
                "product_name": getattr(item.product, "name", "") if item.product_id else "",
                "quantity": item.quantity,
                "spec_text": item.spec_text,
                "sides": item.sides,
                "color_mode": item.color_mode,
                "pricing_mode": item.pricing_mode,
                "paper_name": getattr(item.paper, "name", "") if item.paper_id else "",
                "machine_name": getattr(item.machine, "name", "") if item.machine_id else "",
                "chosen_width_mm": item.chosen_width_mm,
                "chosen_height_mm": item.chosen_height_mm,
                "special_instructions": item.special_instructions,
                "unit_price": _dec(item.unit_price),
                "line_total": _dec(item.line_total),
                "pricing_snapshot": item.pricing_snapshot,
                "pricing_locked_at": _iso(item.pricing_locked_at),
                "quote_id": item.quote_id,
            }
            for item in qr.items.all()
        ]
        attachments = []
        for attachment in qr.attachments.all():
            try:
                file_url = attachment.file.url if attachment.file else ""
            except Exception:
                file_url = ""
            attachments.append(
                {
                    "id": attachment.id,
                    "name": attachment.name or getattr(attachment.file, "name", ""),
                    "file_url": file_url,
                    "created_at": _iso(attachment.created_at),
                }
            )
        timeline = [
            serialize_order_event(event, request.user)
            for event in order_events_for_quote_request(qr)
        ]
        return Response(
            {
                **base,
                "notes": qr.notes or "",
                "delivery_address": qr.delivery_address or "",
                "delivery_preference": qr.delivery_preference or "",
                "request_snapshot": qr.request_snapshot,
                "expected_manager_response_by": _iso(qr.expected_manager_response_by),
                "manager_responded_at": _iso(qr.manager_responded_at),
                "manager_response_note": qr.manager_response_note or "",
                "manager_response_state": qr.manager_response_state or "",
                "sent_to_manager_at": _iso(qr.sent_to_manager_at),
                "source_draft_id": qr.source_draft_id,
                "items": items,
                "attachments": attachments,
                "quotes": [_quote_brief(quote) for quote in qr.quotes.all()],
                "managed_jobs": [_job_brief(job) for job in qr.managed_jobs.all()],
                "timeline": timeline,
            }
        )


# ---------------------------------------------------------------------------
# Quotes
# ---------------------------------------------------------------------------


def _quote_row(quote: Quote) -> dict:
    row = _quote_brief(quote)
    jobs = list(quote.managed_jobs.all()) if hasattr(quote, "_prefetched_objects_cache") and "managed_jobs" in quote._prefetched_objects_cache else []
    job = jobs[0] if jobs else None
    row.update(
        {
            "managed_job_id": job.id if job else None,
            "managed_job_reference": job.managed_reference if job else "",
            "managed_job_status": job.status if job else "",
            "turnaround_days": quote.turnaround_days,
            "turnaround_hours": quote.turnaround_hours,
            "rejection_reason": quote.rejection_reason or "",
        }
    )
    return row


class AdminQuoteListView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        params = request.query_params
        qs = (
            Quote.objects.select_related(
                "quote_request", "quote_request__created_by", "shop", "created_by", "financial_split"
            )
            .prefetch_related("managed_jobs")
            .order_by("-created_at", "-id")
        )
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(quote_reference__icontains=search)
                | Q(quote_request__request_reference__icontains=search)
                | Q(quote_request__customer_name__icontains=search)
                | Q(quote_request__customer_email__icontains=search)
                | Q(shop__name__icontains=search)
                | Q(created_by__name__icontains=search)
                | Q(created_by__email__icontains=search)
            ).distinct()
        status = str(params.get("status") or "").strip()
        if status:
            qs = qs.filter(status=status)
        shop = str(params.get("shop") or "").strip()
        if shop:
            qs = qs.filter(shop_id=shop)
        quote_request = str(params.get("quote_request") or "").strip()
        if quote_request:
            qs = qs.filter(quote_request_id=quote_request)
        created_by = str(params.get("created_by") or "").strip()
        if created_by:
            qs = qs.filter(created_by_id=created_by)
        qs = _apply_date_range(qs, params, field="created_at")
        return paginate_rows(request, qs, _quote_row, always=True)


class AdminQuoteDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, pk):
        quote = get_object_or_404(
            Quote.objects.select_related(
                "quote_request", "quote_request__created_by", "quote_request__created_by_manager",
                "quote_request__assigned_manager", "quote_request__on_behalf_of",
                "shop", "created_by", "financial_split",
            ).prefetch_related(
                "items__product", "items__paper", "items__machine", "managed_jobs",
                "payments__payer", "payments__quote__quote_request", "payments__managed_job",
            ),
            pk=pk,
        )
        base = _quote_row(quote)
        split = getattr(quote, "financial_split", None)
        items = []
        for item in quote.items.all():
            items.append(
                {
                    "id": item.id,
                    "item_type": item.item_type,
                    "title": item.title,
                    "product_name": getattr(item.product, "name", "") if item.product_id else "",
                    "quantity": item.quantity,
                    "spec_text": item.spec_text,
                    "sides": item.sides,
                    "color_mode": item.color_mode,
                    "pricing_mode": item.pricing_mode,
                    "paper_name": getattr(item.paper, "name", "") if item.paper_id else "",
                    "machine_name": getattr(item.machine, "name", "") if item.machine_id else "",
                    "chosen_width_mm": item.chosen_width_mm,
                    "chosen_height_mm": item.chosen_height_mm,
                    "special_instructions": item.special_instructions,
                    "unit_price": _dec(item.unit_price),
                    "line_total": _dec(item.line_total),
                    "pricing_snapshot": item.pricing_snapshot,
                }
            )
        timeline = [
            serialize_order_event(event, request.user)
            for event in order_events_for_quote_request(quote.quote_request)
        ]
        return Response(
            {
                **base,
                "note": quote.note or "",
                "whatsapp_message": quote.whatsapp_message or "",
                "client_quote_status": quote.client_quote_status or "",
                "pricing_locked_at": _iso(quote.pricing_locked_at),
                "sent_to_client_at": _iso(quote.sent_to_client_at),
                "rejected_at": _iso(quote.rejected_at),
                "rejection_message": quote.rejection_message or "",
                "human_ready_text": quote.human_ready_text or "",
                "turnaround_label": quote.turnaround_label or "",
                "response_snapshot": quote.response_snapshot,
                "revised_pricing_snapshot": quote.revised_pricing_snapshot,
                "financial_split": QuoteFinancialSplitAdminSerializer(split).data if split else None,
                "items": items,
                "quote_request": _quote_request_brief(quote.quote_request),
                "quote_request_detail": {
                    "id": quote.quote_request_id,
                    "request_snapshot": quote.quote_request.request_snapshot,
                    "notes": quote.quote_request.notes or "",
                    "delivery_address": quote.quote_request.delivery_address or "",
                    "customer_phone": quote.quote_request.customer_phone or "",
                },
                "payments": [_payment_brief(payment) for payment in quote.payments.all()],
                "managed_jobs": [_job_brief(job) for job in quote.managed_jobs.all()],
                "timeline": timeline,
            }
        )


# ---------------------------------------------------------------------------
# Managed jobs
# ---------------------------------------------------------------------------


def _job_row(job: ManagedJob) -> dict:
    amounts = _job_amounts(job)
    shop = getattr(job, "assigned_shop", None)
    request = getattr(job, "source_quote_request", None)
    quote = getattr(job, "source_quote", None)
    return {
        "id": job.id,
        "reference": job.managed_reference or f"MJ-{job.id}",
        "managed_reference": job.managed_reference or f"MJ-{job.id}",
        "title": job.title,
        "status": job.status,
        "status_label": job.get_status_display(),
        "payment_status": job.payment_status,
        "payment_status_label": job.get_payment_status_display(),
        "assignment_status": job.assignment_status,
        "exception_status": job.exception_status,
        "dispute_open": bool(job.dispute_open),
        "payout_hold": bool(job.payout_hold),
        "ops_review_required": bool(job.ops_review_required),
        "client_id": job.client_id,
        "client_name": _user_display(getattr(job, "client", None)),
        "client_email": getattr(getattr(job, "client", None), "email", "") or "",
        "manager_id": job.broker_id,
        "manager_name": _user_display(getattr(job, "broker", None)),
        "manager_email": getattr(getattr(job, "broker", None), "email", "") or "",
        "shop_id": job.assigned_shop_id,
        "shop_name": getattr(shop, "name", "") if shop else "",
        "created_by_id": job.created_by_id,
        "created_by_name": _user_display(getattr(job, "created_by", None)),
        "source_quote_request_id": job.source_quote_request_id,
        "source_quote_request_reference": getattr(request, "request_reference", "") or "",
        "source_quote_id": job.source_quote_id,
        "source_quote_reference": getattr(quote, "quote_reference", "") or "",
        "amounts": amounts,
        "client_total": amounts.get("client_total"),
        "manager_payout": amounts.get("manager_payout"),
        "shop_payout": amounts.get("shop_payout"),
        "printy_fee": amounts.get("printy_fee"),
        "current_stage": job.current_stage or "",
        "stage_owner": job.stage_owner or "",
        "requested_deadline": _iso(job.requested_deadline),
        "due_date": _iso(job.due_date),
        "is_late": bool(job.is_late),
        "lateness_minutes": job.lateness_minutes,
        "accepted_at": _iso(job.accepted_at),
        "payment_confirmed_at": _iso(job.payment_confirmed_at),
        "dispatched_at": _iso(job.dispatched_at),
        "production_started_at": _iso(job.production_started_at),
        "ready_at": _iso(job.ready_at),
        "delivered_at": _iso(job.delivered_at),
        "completed_at": _iso(job.completed_at),
        "disputed_at": _iso(job.disputed_at),
        "cancelled_at": _iso(job.cancelled_at),
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
    }


class AdminJobListView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        params = request.query_params
        qs = (
            ManagedJob.objects.select_related(
                "client", "broker", "assigned_shop", "created_by",
                "source_quote_request", "source_quote",
            )
            .prefetch_related("assignments", "payouts")
            .order_by("-created_at", "-id")
        )
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(managed_reference__icontains=search)
                | Q(title__icontains=search)
                | Q(client__name__icontains=search)
                | Q(client__email__icontains=search)
                | Q(broker__name__icontains=search)
                | Q(broker__email__icontains=search)
                | Q(assigned_shop__name__icontains=search)
                | Q(source_quote_request__request_reference__icontains=search)
                | Q(source_quote__quote_reference__icontains=search)
            ).distinct()
        status = str(params.get("status") or "").strip()
        if status == "active":
            qs = qs.exclude(status__in=[ManagedJobStatus.COMPLETED, ManagedJobStatus.CANCELLED])
        elif status:
            qs = qs.filter(status=status)
        payment_status = str(params.get("payment_status") or "").strip()
        if payment_status:
            qs = qs.filter(payment_status=payment_status)
        assignment_status = str(params.get("assignment_status") or "").strip()
        if assignment_status:
            qs = qs.filter(assignment_status=assignment_status)
        manager = str(params.get("manager") or "").strip()
        if manager:
            qs = qs.filter(broker_id=manager)
        shop = str(params.get("shop") or "").strip()
        if shop:
            qs = qs.filter(assigned_shop_id=shop)
        client = str(params.get("client") or "").strip()
        if client:
            qs = qs.filter(client_id=client)
        disputed = _bool_param(params, "disputed")
        if disputed is True:
            qs = qs.filter(
                Q(dispute_open=True)
                | Q(exception_status=DISPUTE_EXCEPTION)
                | Q(status=DISPUTED_STATUS)
            ).distinct()
        elif disputed is False:
            qs = qs.exclude(
                Q(dispute_open=True)
                | Q(exception_status=DISPUTE_EXCEPTION)
                | Q(status=DISPUTED_STATUS)
            ).distinct()
        qs = _apply_date_range(qs, params, field="created_at")
        return paginate_rows(request, qs, _job_row, always=True)


class AdminJobDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, pk):
        job = get_object_or_404(
            ManagedJob.objects.select_related(
                "client", "client__profile", "broker", "broker__profile",
                "assigned_shop", "assigned_shop__owner", "created_by",
                "source_quote_request", "source_quote", "source_production_order",
            ).prefetch_related(
                "assignments__assigned_shop", "payouts__recipient__profile",
                "payouts__payout_run",
                "canonical_payments__payer", "canonical_payments__quote__quote_request",
                "canonical_payments__managed_job", "events__actor",
                "job_events__actor", "job_files__uploaded_by",
            ),
            pk=pk,
        )
        base = _job_row(job)
        is_dispute = (
            bool(job.dispute_open)
            or job.exception_status == DISPUTE_EXCEPTION
            or job.status == DISPUTED_STATUS
        )
        files = [
            JobFileSerializer(job_file, context={"request": request}).data
            for job_file in get_visible_job_files_for_actor(managed_job=job, actor=OPS_ACTOR)
        ]
        events = JobStatusEventSerializer(
            job.events.select_related("actor").order_by("-created_at", "-id")[:100],
            many=True,
        ).data
        payouts = [_payout_brief(payout) for payout in job.payouts.all()]
        return Response(
            {
                **base,
                "description": job.title,
                "retained_by_printy": _job_amounts(job).get("printy_fee"),
                "fulfillment_mode": job.fulfillment_mode,
                "topology_type": job.topology_type,
                "urgency_type": job.urgency_type,
                "urgency_multiplier": _dec(job.urgency_multiplier),
                "urgency_fee": _dec(job.urgency_fee),
                "after_hours_fee": _dec(job.after_hours_fee),
                "fee_waived": bool(job.fee_waived),
                "artwork_required": bool(job.artwork_required),
                "operational_priority_level": job.operational_priority_level,
                "operational_snapshot": job.operational_snapshot,
                "workflow_metadata": job.workflow_metadata,
                "relationship_snapshot": job.relationship_snapshot,
                "delivery_address": job.delivery_address or "",
                "delivery_issue_flag": bool(job.delivery_issue_flag),
                "production_issue_flag": bool(job.production_issue_flag),
                "dispute_open": bool(job.dispute_open),
                "completion_method": job.completion_method or "",
                "handover_code": job.handover_code or "",
                "handover_confirmed_at": _iso(job.handover_confirmed_at),
                "is_dispute": is_dispute,
                "client": _user_contact(job.client),
                "manager": _user_contact(job.broker),
                "shop": {
                    "id": job.assigned_shop_id,
                    "name": getattr(job.assigned_shop, "name", "") if job.assigned_shop_id else "",
                    "slug": getattr(job.assigned_shop, "slug", "") if job.assigned_shop_id else "",
                    "city": getattr(job.assigned_shop, "city", "") if job.assigned_shop_id else "",
                } if job.assigned_shop_id else None,
                "source_quote_request": _quote_request_brief(job.source_quote_request) if job.source_quote_request_id else None,
                "source_quote": _quote_brief(job.source_quote) if job.source_quote_id else None,
                "card": build_job_card(job, viewer_role="admin", user=request.user),
                "money_summary": job_money_summary(job),
                "custody": _custody_row(job),
                "dispute": _dispute_row(job) if is_dispute else None,
                "files": files,
                "events": events,
                "payments": [_payment_brief(payment) for payment in job.canonical_payments.all()],
                "payouts": payouts,
                "audit_history": _admin_audit_entries(job),
            }
        )


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


class AdminPaymentListView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        params = request.query_params
        qs = Payment.objects.select_related(
            "payer", "payer__profile", "quote__quote_request", "managed_job"
        ).order_by("-created_at", "-id")
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(account_reference__icontains=search)
                | Q(mpesa_receipt_number__icontains=search)
                | Q(checkout_request_id__icontains=search)
                | Q(merchant_request_id__icontains=search)
                | Q(payer_phone__icontains=search)
                | Q(payer__name__icontains=search)
                | Q(payer__email__icontains=search)
                | Q(quote__quote_reference__icontains=search)
                | Q(quote__quote_request__request_reference__icontains=search)
                | Q(managed_job__managed_reference__icontains=search)
            ).distinct()
        status_filter = str(params.get("status") or "").strip()
        if status_filter:
            qs = qs.filter(status=status_filter)
        method = str(params.get("method") or "").strip()
        if method:
            qs = qs.filter(method=method)
        managed_job = str(params.get("managed_job") or "").strip()
        if managed_job:
            qs = qs.filter(managed_job_id=managed_job)
        quote = str(params.get("quote") or "").strip()
        if quote:
            qs = qs.filter(quote_id=quote)
        payer = str(params.get("payer") or "").strip()
        if payer:
            qs = qs.filter(payer_id=payer)
        qs = _apply_date_range(qs, params, field="created_at")
        return paginate_rows(request, qs, _payment_brief, always=True)


class AdminPaymentDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, pk):
        payment = get_object_or_404(
            Payment.objects.select_related(
                "payer", "payer__profile", "quote__quote_request", "quote__shop",
                "managed_job__client", "managed_job__broker", "managed_job__assigned_shop",
                "managed_job__source_quote_request", "managed_job__source_quote",
            ).prefetch_related(
                "mpesa_stk_requests", "managed_job__payouts__recipient__profile",
                "managed_job__assignments", "managed_job__canonical_payments__payer",
            ),
            pk=pk,
        )
        base = _payment_brief(payment)
        job = payment.managed_job
        quote = payment.quote
        stk_requests = [
            {
                "id": stk.id,
                "status": stk.status,
                "status_label": stk.get_status_display(),
                "phone_number": stk.phone_number,
                "amount": _dec(stk.amount),
                "account_reference": stk.account_reference,
                "checkout_request_id": stk.checkout_request_id or "",
                "merchant_request_id": stk.merchant_request_id or "",
                "response_code": stk.response_code or "",
                "response_description": stk.response_description or "",
                "customer_message": stk.customer_message or "",
                "requested_at": _iso(stk.requested_at),
                "callback_received_at": _iso(stk.callback_received_at),
                "completed_at": _iso(stk.completed_at),
            }
            for stk in payment.mpesa_stk_requests.all()
        ]
        related_payments = []
        if job is not None:
            related_payments = [
                _payment_brief(other)
                for other in job.canonical_payments.all()
                if other.id != payment.id
            ]
        return Response(
            {
                **base,
                "description": f"Payment for {base['managed_job_reference'] or base['quote_reference'] or base['reference']}",
                "payer": _user_contact(payment.payer),
                "quote": _quote_brief(quote) if quote is not None else None,
                "quote_request": _quote_request_brief(quote.quote_request) if quote is not None and quote.quote_request_id else None,
                "managed_job": _job_brief(job) if job is not None else None,
                "custody": _custody_row(job) if job is not None else None,
                "payouts": [_payout_brief(payout) for payout in job.payouts.all()] if job is not None else [],
                "refund": {
                    "refund_supported": False,
                    "job_payment_status": job.payment_status if job is not None else None,
                    "refunded": bool(job is not None and str(job.payment_status) == "refunded"),
                    "job_status": job.status if job is not None else None,
                    "dispute_open": bool(job is not None and job.dispute_open),
                } if job is not None else {"refund_supported": False, "refunded": False},
                "stk_requests": stk_requests,
                "related_payments": related_payments,
                "audit_history": _admin_audit_entries(payment),
            }
        )


# ---------------------------------------------------------------------------
# Verification details (manager + printer) and dispute detail
# ---------------------------------------------------------------------------


class AdminManagerVerificationDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, user_id):
        from accounts.models import UserProfile

        profile = get_object_or_404(
            UserProfile.objects.select_related("user", "origin_manager").filter(
                user__role__in=MANAGER_ROLES
            ),
            user_id=user_id,
        )
        user = profile.user
        base = _manager_row(profile)
        jobs = list(
            ManagedJob.objects.filter(broker=user)
            .select_related("client", "broker", "assigned_shop")
            .order_by("-created_at")[:20]
        )
        quotes = list(
            Quote.objects.filter(created_by=user)
            .select_related("quote_request", "shop", "created_by", "financial_split")
            .order_by("-created_at")[:20]
        )
        quote_requests = list(
            QuoteRequest.objects.filter(Q(assigned_manager=user) | Q(created_by_manager=user))
            .select_related("created_by", "assigned_manager", "shop")
            .distinct()
            .order_by("-created_at")[:20]
        )
        payouts = list(
            ManagedJobPayout.objects.filter(recipient=user)
            .select_related("managed_job", "recipient__profile")
            .order_by("-created_at")[:20]
        )
        return Response(
            {
                **base,
                "bio": profile.bio or "",
                "avatar": profile.avatar or "",
                "public_id": str(profile.public_id) if profile.public_id else None,
                "public_display_name": profile.public_display_name or "",
                "manager_business_name": profile.manager_business_name or "",
                "manager_public_opt_in": bool(profile.manager_public_opt_in),
                "manager_specialties": profile.manager_specialties or [],
                "manager_areas": profile.manager_areas or [],
                "manager_delivery_options": profile.manager_delivery_options or [],
                "manager_languages": profile.manager_languages or [],
                "manager_years_in_print": profile.manager_years_in_print,
                "manager_turnaround_hours": profile.manager_turnaround_hours,
                "manager_availability": profile.manager_availability or "",
                "manager_whatsapp": profile.manager_whatsapp or "",
                "accepts_new_jobs": bool(profile.accepts_new_jobs),
                "max_concurrent_jobs": profile.max_concurrent_jobs,
                "default_markup_rate": _dec(profile.default_markup_rate),
                "origin_manager": _user_contact(profile.origin_manager),
                "job_count": jobs.__len__(),
                "managed_jobs": [_job_brief(job) for job in jobs],
                "quotes": [_quote_brief(quote) for quote in quotes],
                "quote_requests": [_quote_request_brief(qr) for qr in quote_requests],
                "payouts": [_payout_brief(payout) for payout in payouts],
                "audit_history": _admin_audit_entries(profile),
                "can_decide": True,
            }
        )


class AdminPrinterVerificationDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, shop_id):
        shop = get_object_or_404(
            Shop.objects.select_related("owner", "owner__profile", "rate_card_setup"),
            pk=shop_id,
        )
        return AdminShopDetailView().get(request, pk=shop.id)


class AdminDisputeDetailView(APIView):
    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, job_id):
        job = get_object_or_404(
            ManagedJob.objects.select_related(
                "client", "client__profile", "broker", "broker__profile",
                "assigned_shop", "assigned_shop__owner", "created_by",
                "source_quote_request", "source_quote",
            ).prefetch_related(
                "assignments__assigned_shop", "payouts__recipient__profile",
                "canonical_payments__payer", "canonical_payments__quote__quote_request",
                "canonical_payments__managed_job", "events__actor",
                "job_events__actor", "job_files__uploaded_by",
            ),
            pk=job_id,
        )
        base = _dispute_row(job)
        is_dispute = (
            bool(job.dispute_open)
            or job.exception_status == DISPUTE_EXCEPTION
            or job.status == DISPUTED_STATUS
        )
        files = [
            JobFileSerializer(job_file, context={"request": request}).data
            for job_file in get_visible_job_files_for_actor(managed_job=job, actor=OPS_ACTOR)
        ]
        events = JobStatusEventSerializer(
            job.events.select_related("actor").order_by("-created_at", "-id")[:100],
            many=True,
        ).data
        return Response(
            {
                **base,
                "reference": job.managed_reference or f"MJ-{job.id}",
                "job_id": job.id,
                "is_dispute": is_dispute,
                "job_status": job.status,
                "job_status_label": job.get_status_display(),
                "payment_status_label": job.get_payment_status_display(),
                "exception_status_label": job.get_exception_status_display(),
                "client_id": job.client_id,
                "manager_id": job.broker_id,
                "shop_id": job.assigned_shop_id,
                "client_contact": _user_contact(job.client),
                "manager_contact": _user_contact(job.broker),
                "shop_contact": (
                    {
                        "id": job.assigned_shop.id,
                        "name": job.assigned_shop.name,
                        "city": job.assigned_shop.city or "",
                        "phone": job.assigned_shop.phone_number or "",
                        "email": job.assigned_shop.business_email or "",
                    }
                    if job.assigned_shop_id
                    else None
                ),
                "delivery_address": job.delivery_address or "",
                "card": build_job_card(job, viewer_role="admin", user=request.user),
                "money_summary": job_money_summary(job),
                "custody": _custody_row(job),
                "dispute": base,
                "files": files,
                "events": events,
                "payouts": [_payout_brief(payout) for payout in job.payouts.all()],
                "audit_history": _admin_audit_entries(job),
            }
        )


class AdminManagerTrialMetricsView(APIView):
    """Manager-trial response record: first-response time, acceptance and
    unmatched volumes per manager (see quotes.manager_response)."""

    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        from django.utils.dateparse import parse_datetime
        from django.utils import timezone

        from quotes.manager_response import manager_trial_metrics

        since = None
        raw_since = request.query_params.get("since")
        if raw_since:
            since = parse_datetime(raw_since)
            if since is None:
                return Response({"detail": "Invalid since timestamp."}, status=400)
            if timezone.is_naive(since):
                since = timezone.make_aware(since)
        return Response(manager_trial_metrics(since=since))


__all__ = [
    "AdminManagerTrialMetricsView",
    "AdminUserListView",
    "AdminUserDetailView",
    "AdminShopListView",
    "AdminShopDetailView",
    "AdminQuoteRequestListView",
    "AdminQuoteRequestDetailView",
    "AdminQuoteListView",
    "AdminQuoteDetailView",
    "AdminJobListView",
    "AdminJobDetailView",
    "AdminPaymentListView",
    "AdminPaymentDetailView",
    "AdminManagerVerificationDetailView",
    "AdminPrinterVerificationDetailView",
    "AdminDisputeDetailView",
]
