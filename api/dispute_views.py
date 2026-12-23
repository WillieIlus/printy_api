"""Participants open a dispute; admins list and resolve them (admin_ops_views)."""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from jobs.audit_services import record_job_status_event
from jobs.choices import ManagedJobExceptionStatus, ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import ManagedJob

# Nothing to dispute before money has moved, or after the job was cancelled.
DISPUTABLE_STATUSES = {
    ManagedJobStatus.PAYMENT_CONFIRMED,
    ManagedJobStatus.ASSIGNED,
    ManagedJobStatus.IN_PRODUCTION,
    ManagedJobStatus.FINISHING,
    ManagedJobStatus.READY,
    ManagedJobStatus.DELIVERED,
    ManagedJobStatus.COMPLETED,
}


class OpenDisputeSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=1000, trim_whitespace=True)


def _is_participant(job: ManagedJob, user) -> bool:
    """Buyer, the job's manager, the assigned printer's owner, or staff."""
    request = job.source_quote_request
    ids = {job.client_id, job.broker_id}
    if request is not None:
        ids |= {request.on_behalf_of_id, request.assigned_manager_id}
        # On a manager-recorded request the creator is the manager, already covered.
        ids.add(request.created_by_id)
    if job.assigned_shop_id:
        ids.add(job.assigned_shop.owner_id)
    return user.is_staff or user.id in ids


class ManagedJobDisputeView(APIView):
    """POST /api/managed-jobs/{id}/dispute/  body: {"reason": "..."}"""

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        job = ManagedJob.objects.select_for_update().filter(pk=pk).first()
        if job is None or not _is_participant(job, request.user):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if job.dispute_open or job.status == ManagedJobStatus.DISPUTED:
            return Response({"detail": "A dispute is already open.", "code": "already_open"}, status=status.HTTP_400_BAD_REQUEST)
        if job.payment_status in {ManagedJobPaymentStatus.RELEASED, ManagedJobPaymentStatus.REFUNDED}:
            return Response(
                {"detail": "Payment has already been settled. Contact support.", "code": "already_settled"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if job.status not in DISPUTABLE_STATUSES:
            return Response({"detail": "This job cannot be disputed at this stage.", "code": "not_disputable"}, status=status.HTTP_400_BAD_REQUEST)
        serializer = OpenDisputeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        previous_status = job.status
        job.status = ManagedJobStatus.DISPUTED
        job.dispute_open = True
        job.disputed_at = timezone.now()
        job.exception_status = ManagedJobExceptionStatus.DISPUTE_OPEN
        job.payout_hold = True
        job.save(update_fields=["status", "dispute_open", "disputed_at", "exception_status", "payout_hold", "updated_at"])
        # ``issue_raised`` + ``note`` is what the admin dispute list reads.
        record_job_status_event(
            managed_job=job,
            event_type="issue_raised",
            actor=request.user,
            summary="A dispute was opened.",
            metadata={"note": serializer.validated_data["reason"], "previous_status": previous_status},
        )
        from notifications.fanout import emit_event

        emit_event("disputed", managed_job=job, actor=request.user, extra={"cycle": f"disputed:{job.id}:{job.disputed_at.isoformat()}"})
        return Response(
            {"job_id": job.id, "status": job.status, "dispute_open": True, "disputed_at": job.disputed_at},
            status=status.HTTP_201_CREATED,
        )
