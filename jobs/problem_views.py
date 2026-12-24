"""POST /api/managed-jobs/{id}/problem/  body: {"action": "...", "note": "..."}"""

from __future__ import annotations

from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.permissions import manager_verification_block
from jobs.models import ManagedJob
from jobs.printer_workflow import PrinterWorkflowError
from jobs.problems import EVENTS, handle_problem, open_problem
from jobs.views import _is_managed_job_broker


class ProblemActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=sorted(EVENTS))
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, trim_whitespace=True)


class ManagedJobProblemView(APIView):
    """Only the job's own manager, or Printy staff, decides how a job goes on."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        job = get_object_or_404(ManagedJob, pk=pk)
        if not request.user.is_staff:
            if not _is_managed_job_broker(user=request.user, managed_job=job):
                return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        serializer = ProblemActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            job = handle_problem(
                job_id=job.id,
                action=serializer.validated_data["action"],
                actor=request.user,
                note=serializer.validated_data.get("note", ""),
            )
        except (ValueError, PrinterWorkflowError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {"job_id": job.id, "status": job.status, "problem": open_problem(job, viewer_role="manager")}
        )
