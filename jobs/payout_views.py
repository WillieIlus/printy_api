"""Automatic payout endpoints -- Prompt 7 PART 2.

- B2C ResultURL / QueueTimeOutURL callbacks (authenticated like STK).
- Super-admin payout API: list, retry failed, approve needs_review, per-job
  money summary (read-only).
- ``GET /api/payouts/mine/``: a shop owner sees its own payouts, a manager
  theirs; clients (no ``can_receive_payouts``) get 403.

No endpoint here lets a client or manager trigger, create or alter a payout.
"""

from __future__ import annotations

import logging

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.admin_audit import admin_audit_history, record_admin_audit
from api.admin_pagination import paginate_rows
from api.permissions import IsSuperUser
from jobs import auto_payouts, payout_run_services
from jobs.models import ManagedJob, ManagedJobPayout, PayoutRun
from payments.callback_security import reject_unverified_callback

logger = logging.getLogger("payments")

ADMIN_PERMISSIONS = [IsAuthenticated, IsSuperUser]
ACCEPTED = {"ResultCode": 0, "ResultDesc": "Accepted"}


class _B2CCallbackBase(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []
    kind = "result"

    def post(self, request, callback_token: str | None = None):
        rejection = reject_unverified_callback(request, callback_token, route=f"mpesa-b2c-{self.kind}")
        if rejection is not None:
            return rejection
        payload = request.data if isinstance(request.data, dict) else {}
        try:
            outcome = auto_payouts.process_b2c_callback(payload, kind=self.kind)
        except Exception:  # noqa: BLE001 - never 500 to Daraja; the timeout sweep is the backstop
            logger.exception("B2C %s callback processing failed", self.kind)
            outcome = "error"
        logger.info("B2C %s callback outcome=%s", self.kind, outcome)
        return Response(ACCEPTED)


class B2CResultCallbackView(_B2CCallbackBase):
    """POST /api/payments/mpesa/b2c/result/<secret>/ -- Daraja B2C ResultURL."""

    kind = "result"


class B2CTimeoutCallbackView(_B2CCallbackBase):
    """POST /api/payments/mpesa/b2c/timeout/<secret>/ -- Daraja B2C QueueTimeOutURL."""

    kind = "timeout"


def _admin_payout_row(payout: ManagedJobPayout) -> dict:
    row = auto_payouts.payout_row(payout)
    recipient = getattr(payout, "recipient", None)
    profile = getattr(recipient, "profile", None) if recipient else None
    run = getattr(payout, "payout_run", None)
    row.update(
        {
            "role": payout.recipient_role,
            "name": (
                (getattr(recipient, "name", "") or getattr(recipient, "email", ""))
                if recipient
                else ""
            ),
            "recipient_name": (
                (getattr(recipient, "name", "") or getattr(recipient, "email", ""))
                if recipient
                else ""
            ),
            "recipient_email": getattr(recipient, "email", "") or "",
            "recipient_phone": getattr(profile, "phone", "") or "",
            "created_at": payout.created_at.isoformat() if payout.created_at else None,
            "failed_at": payout.failed_at.isoformat() if payout.failed_at else None,
            "can_retry": payout.status == ManagedJobPayout.STATUS_FAILED,
            "can_approve": payout.status == ManagedJobPayout.STATUS_NEEDS_REVIEW,
            "run_id": payout.payout_run_id,
            "receipt": payout.b2c_transaction_id
            or (getattr(run, "receipt", "") if run is not None else "")
            or "",
        }
    )
    return row


class AdminPayoutListView(APIView):
    """GET /api/admin/payouts/?status=&role=&job=&waiting_reason=&mode=&search=&page=&page_size="""

    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        qs = (
            ManagedJobPayout.objects.select_related(
                "managed_job", "recipient", "recipient__profile"
            )
            .order_by("-updated_at", "-id")
        )
        params = request.query_params
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("role"):
            qs = qs.filter(recipient_role=params["role"])
        if params.get("job"):
            qs = qs.filter(managed_job_id=params["job"])
        if params.get("waiting_reason"):
            qs = qs.filter(waiting_reason=params["waiting_reason"])
        if params.get("mode"):
            qs = qs.filter(disbursement_mode=params["mode"])
        search = str(params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(managed_job__managed_reference__icontains=search)
                | Q(managed_job__title__icontains=search)
                | Q(recipient__name__icontains=search)
                | Q(recipient__email__icontains=search)
                | Q(transfer_reference__icontains=search)
                | Q(failure_reason__icontains=search)
            ).distinct()
        extra = {"auto_payouts_enabled": auto_payouts.auto_payouts_active()}
        from api.admin_pagination import wants_pagination

        if wants_pagination(request):
            return paginate_rows(request, qs, _admin_payout_row, always=True, extra=extra)
        rows = [_admin_payout_row(payout) for payout in qs[:500]]
        return Response({"count": len(rows), "results": rows, **extra})


class AdminPayoutDetailView(APIView):
    """GET /api/admin/payouts/<payout_id>/ — read-only detail for one payout."""

    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, payout_id):
        payout = get_object_or_404(
            ManagedJobPayout.objects.select_related(
                "managed_job__client", "managed_job__broker", "managed_job__assigned_shop",
                "recipient__profile", "released_by", "reviewed_by", "assignment",
                "payout_run",
            ),
            pk=payout_id,
        )
        row = _admin_payout_row(payout)
        job = payout.managed_job
        audit = []
        for entry in admin_audit_history(obj=payout):
            audit.append(entry)
        summary = auto_payouts.job_money_summary(job)
        return Response(
            {
                **row,
                "description": f"Payout for {job.managed_reference or job.id}",
                "release_reference": payout.release_reference or "",
                "provider_response": payout.provider_response or {},
                "metadata": payout.metadata or {},
                "job": {
                    "id": job.id,
                    "managed_reference": job.managed_reference,
                    "title": job.title,
                    "status": job.status,
                    "status_label": job.get_status_display(),
                    "payment_status": job.payment_status,
                    "payment_status_label": job.get_payment_status_display(),
                    "client_total": str(job.client_total) if job.client_total is not None else None,
                    "payout_hold": bool(job.payout_hold),
                    "paid_at": (
                        payout.released_at.isoformat()
                        if payout.released_at
                        else None
                    ),
                },
                "recipient": {
                    "id": payout.recipient_id,
                    "name": row.get("recipient_name", ""),
                    "email": row.get("recipient_email", ""),
                    "phone": row.get("recipient_phone", ""),
                    "role": payout.recipient_role,
                } if payout.recipient_id else None,
                "released_by": (
                    getattr(payout.released_by, "name", "")
                    or getattr(payout.released_by, "email", "")
                ) if payout.released_by_id else "",
                "reviewed_by_name": (
                    getattr(payout.reviewed_by, "name", "")
                    or getattr(payout.reviewed_by, "email", "")
                ) if payout.reviewed_by_id else "",
                "money_summary": summary,
                "audit_history": audit,
                "can_retry": payout.status == ManagedJobPayout.STATUS_FAILED,
                "can_approve": payout.status == ManagedJobPayout.STATUS_NEEDS_REVIEW,
            }
        )


def _admin_error(exc: auto_payouts.PayoutAdminError) -> Response:
    return Response({"detail": "; ".join(exc.messages), "code": exc.code_name}, status=status.HTTP_400_BAD_REQUEST)


class AdminPayoutRetryView(APIView):
    """POST /api/admin/payouts/<id>/retry/  {"reason": "..."}"""

    permission_classes = ADMIN_PERMISSIONS

    def post(self, request, payout_id):
        payout = get_object_or_404(ManagedJobPayout, pk=payout_id)
        reason = str(request.data.get("reason") or "").strip()
        try:
            payout = auto_payouts.retry_payout(payout, actor=request.user, reason=reason)
        except auto_payouts.PayoutAdminError as exc:
            return _admin_error(exc)
        record_admin_audit(user=request.user, obj=payout, action="payout_retry", reason=reason,
                           metadata={"payout_id": payout.id})
        return Response(auto_payouts.payout_row(payout))


class AdminPayoutApproveView(APIView):
    """POST /api/admin/payouts/<id>/approve/

    Body: {"confirm_amount": "800.00", "reason": "...", "confirm_not_paid": false}
    """

    permission_classes = ADMIN_PERMISSIONS

    def post(self, request, payout_id):
        payout = get_object_or_404(ManagedJobPayout, pk=payout_id)
        reason = str(request.data.get("reason") or "").strip()
        reviewed_reason = payout.waiting_reason
        try:
            payout = auto_payouts.approve_payout(
                payout,
                actor=request.user,
                confirm_amount=request.data.get("confirm_amount"),
                reason=reason,
                confirm_not_paid=str(request.data.get("confirm_not_paid") or "").lower() in {"1", "true", "yes"},
            )
        except auto_payouts.PayoutAdminError as exc:
            return _admin_error(exc)
        record_admin_audit(
            user=request.user,
            obj=payout,
            action="payout_approve_review",
            reason=reason,
            metadata={"payout_id": payout.id, "approved_reason": reviewed_reason, "amount": str(payout.amount)},
        )
        return Response(auto_payouts.payout_row(payout))


class AdminJobMoneySummaryView(APIView):
    """GET /api/admin/jobs/<job_id>/money-summary/ (read-only)."""

    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, job_id):
        job = get_object_or_404(ManagedJob, pk=job_id)
        return Response(auto_payouts.job_money_summary(job))


class AdminPayoutRunPreviewView(APIView):
    """GET /api/admin/payout-run/ — eligible payout rows grouped by recipient."""

    permission_classes = ADMIN_PERMISSIONS

    def get(self, request):
        return Response(payout_run_services.build_payout_run_preview())


class AdminPayoutRunExecuteView(APIView):
    """POST /api/admin/payout-run/execute/ — one B2C per recipient group."""

    permission_classes = ADMIN_PERMISSIONS

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        payout_ids = body.get("payout_ids") or []
        job_ids = body.get("job_ids")
        if job_ids is None:
            job_ids = body.get("job_ids_to_prepare") or []
        idempotency_token = body.get("idempotency_token") or body.get("token")
        if not payout_ids and not job_ids:
            return Response(
                {"detail": "Select at least one payout or job to pay.",
                 "code": "payout_ids_required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            result = payout_run_services.execute_payout_run(
                payout_ids=payout_ids,
                job_ids_to_prepare=job_ids,
                idempotency_token=idempotency_token,
                admin=request.user,
            )
        except payout_run_services.PayoutRunError as exc:
            return Response(
                {"detail": "; ".join(exc.messages), "code": exc.code_name},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:  # noqa: BLE001
            if hasattr(exc, "messages"):
                detail = "; ".join(exc.messages)
            else:
                detail = str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        result["results"] = result.get("outcomes", [])
        return Response(result)


class AdminPayoutRunMarkPaidExternallyView(APIView):
    """POST /api/admin/payout-run/mark-paid-externally/ — manual external payment."""

    permission_classes = ADMIN_PERMISSIONS

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        try:
            result = payout_run_services.mark_paid_externally(
                body.get("payout_ids") or [],
                body.get("reference") or "",
                request.user,
            )
        except payout_run_services.PayoutRunError as exc:
            return Response(
                {"detail": "; ".join(exc.messages), "code": exc.code_name},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:  # noqa: BLE001
            if hasattr(exc, "messages"):
                detail = "; ".join(exc.messages)
            else:
                detail = str(exc)
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)


class AdminPayoutRunDetailView(APIView):
    """GET /api/admin/payout-run/<run_id>/ — poll one payout run's status."""

    permission_classes = ADMIN_PERMISSIONS

    def get(self, request, run_id):
        run = get_object_or_404(
            PayoutRun.objects.select_related("recipient", "recipient__profile", "initiated_by"),
            pk=run_id,
        )
        return Response(payout_run_services.serialize_payout_run(run))


def _payout_account_notice(user) -> str:
    """Earner-facing account blocker notice ("" when payouts can flow).

    Shown on the earnings page even when the caller has no payout rows yet,
    so a missing/invalid/unconfirmed M-Pesa number is never a silent stall.
    No payout date is promised.
    """
    blocker = auto_payouts.phone_blocker(user)
    if blocker == auto_payouts.WAIT_PHONE_MISSING:
        return "Add your M-Pesa phone number in Settings — payouts are sent there, and we cannot pay you without one."
    if blocker == auto_payouts.WAIT_PHONE_INVALID:
        return "Your saved M-Pesa number is not a usable Safaricom number (2547… or 2541…). Update it in Settings."
    if blocker == auto_payouts.WAIT_PHONE_UNVERIFIED:
        return "Confirm your M-Pesa phone number with the SMS code in Settings."
    if auto_payouts.stored_msisdn(user) and not auto_payouts.phone_is_verified(user):
        # Payable under the current policy, but unconfirmed numbers are the
        # ones that stall later; say so without claiming they block today.
        return "Confirm your M-Pesa phone number with the SMS code in Settings so payouts reach the right person."
    return ""


class MyPayoutsView(APIView):
    """GET /api/payouts/mine/ -- the caller's own payouts, read-only."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not auto_payouts.can_receive_payouts(request.user):
            return Response({"detail": "Payouts are not available for this account."}, status=status.HTTP_403_FORBIDDEN)
        qs = (
            ManagedJobPayout.objects.select_related("managed_job")
            .filter(recipient=request.user)
            .order_by("-created_at", "-id")
        )
        from decimal import Decimal

        P = ManagedJobPayout
        all_rows = list(qs.values("status", "amount"))
        released_total = sum(
            (Decimal(str(r["amount"])) for r in all_rows if r["status"] == P.STATUS_RELEASED), Decimal("0")
        )
        awaiting_total = sum(
            (
                Decimal(str(r["amount"]))
                for r in all_rows
                if r["status"] in (P.STATUS_PENDING, P.STATUS_ON_HOLD, P.STATUS_PROCESSING, P.STATUS_NEEDS_REVIEW, P.STATUS_FAILED)
            ),
            Decimal("0"),
        )
        summary = {
            "released_total": str(released_total.quantize(Decimal("0.01"))),
            "awaiting_total": str(awaiting_total.quantize(Decimal("0.01"))),
            "payout_count": len(all_rows),
        }
        rows = [auto_payouts.payout_row(payout, admin=False) for payout in qs[:200]]
        return Response(
            {
                "count": len(rows),
                "results": rows,
                "summary": summary,
                "account_notice": _payout_account_notice(request.user),
            }
        )
