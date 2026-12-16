"""Job-scoped manager options, choose-for-me, assign-manager and switch (law 52-58).

Authorization: signed-in job client owner, or a signed-out guest matching the
same phone-on-the-job mechanism JobTrackView uses. Managers, printers and
other clients always get 403. Responses never contain client contact details,
shop identity or production costs.
"""
from __future__ import annotations

import uuid

from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.services.client_visibility import client_user_for_quote_request
from accounts.services.roles import is_client
from api.throttling import ChooseForMeThrottle, ManagerSwitchThrottle
from jobs.job_codes import job_code
from jobs.manager_assignments import (
    ManagerAssignmentError,
    assignment_payload,
    assign_manager,
    choose_for_me,
    resolve_manager,
    stateless_current_assignment,
    switch_manager,
    voided_manager_ids_for_job,
)
from jobs.manager_response_stats import (
    manager_response_stats,
    record_manager_response,
    refresh_overdue_assignments,
)
from jobs.models import JobManagerAssignment, ManagedJob
from accounts.services.manager_recommendation import rank_managers_for_job


def _significant_phone(value) -> str:
    digits = "".join(character for character in str(value or "") if character.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


def _phone_matches(provided: str, candidates) -> bool:
    significant = _significant_phone(provided)
    if not significant:
        return False
    return any(_significant_phone(candidate) == significant for candidate in candidates)


def _resolve_job(job_key: str) -> ManagedJob:
    queryset = ManagedJob.objects.select_related(
        "client",
        "client__profile",
        "broker",
        "broker__profile",
        "source_quote_request",
        "source_quote_request__created_by",
        "source_quote_request__on_behalf_of",
        "source_quote",
        "source_quote__quote_request",
    )
    raw = str(job_key or "").strip()
    if raw.isdigit():
        job = queryset.filter(pk=int(raw)).first()
        if job is not None:
            return job
    if raw:
        from jobs.views import _resolve_managed_job_by_code

        job = _resolve_managed_job_by_code(queryset, raw)
        if job is not None:
            return job
        try:
            uuid.UUID(raw)
        except (ValueError, AttributeError):
            pass
        else:
            job = queryset.filter(tracking_token=raw).first()
            if job is not None:
                return job
    raise Http404


def _job_phone_candidates(job: ManagedJob) -> list[str]:
    candidates: list[str] = []
    quote_request = job.source_quote_request
    if quote_request is not None and quote_request.customer_phone:
        candidates.append(str(quote_request.customer_phone))
    client = job.client
    profile = getattr(client, "profile", None) if client is not None else None
    if profile is not None and getattr(profile, "phone", None):
        candidates.append(str(profile.phone))
    if profile is not None and getattr(profile, "phone_normalized", None):
        candidates.append(str(profile.phone_normalized))
    return candidates


def _request_phone(request) -> str:
    data = getattr(request, "data", None)
    if isinstance(data, dict) and data.get("phone"):
        return str(data.get("phone") or "").strip()
    return str(request.query_params.get("phone") or "").strip()


def _is_owner_client(user, job: ManagedJob) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not is_client(user):
        return False
    if job.client_id == user.pk:
        return True
    quote_request = job.source_quote_request
    if quote_request is not None and user.pk in {
        quote_request.created_by_id,
        quote_request.on_behalf_of_id,
    }:
        # A manager-created request's created_by is the manager, already
        # excluded by is_client(); only the client side matches here.
        return True
    return False


def _authorize_job_client(request, job: ManagedJob, *, job_key: str = "") -> Response | None:
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        if _is_owner_client(user, job):
            return None
        return Response(
            {"code": "not_job_client", "detail": "Only this job's client can do that."},
            status=status.HTTP_403_FORBIDDEN,
        )
    # Unguessable tracking token itself is a capability (same as the public
    # tracking token endpoint).
    raw_key = str(job_key or "").strip()
    if raw_key and raw_key == str(job.tracking_token):
        return None
    # Signed single-job client link (existing guest mechanism).
    for token_param in ("client_token", "token"):
        token = str(request.query_params.get(token_param) or "").strip()
        if not token:
            continue
        try:
            from clients.models import ClientLink

            link = ClientLink.resolve(token)
        except Exception:
            link = None
        if link is not None and link.is_active_now and link.quote_request_id == job.source_quote_request_id:
            return None
    provided_phone = _request_phone(request)
    if provided_phone and _phone_matches(provided_phone, _job_phone_candidates(job)):
        return None
    return Response(
        {"code": "not_job_client", "detail": "Only this job's client can do that."},
        status=status.HTTP_403_FORBIDDEN,
    )


def _error_response(exc: ManagerAssignmentError) -> Response:
    return Response(
        {"code": exc.code, "detail": exc.detail},
        status=exc.http_status,
    )


def _assignment_body(assignment, *, created: bool, extra=None) -> dict:
    payload = assignment_payload(assignment)
    body = {"created": created, "assignment": payload, **payload}
    if extra:
        body.update(extra)
    return body


class JobManagerOptionsView(APIView):
    """GET .../jobs/<job>/manager-options/ — verified ranked managers."""

    permission_classes = [AllowAny]

    def get(self, request, job):
        managed_job = _resolve_job(job)
        denied = _authorize_job_client(request, managed_job, job_key=job)
        if denied is not None:
            return denied
        refresh_overdue_assignments(job=managed_job)
        excluded = voided_manager_ids_for_job(managed_job)
        rows = rank_managers_for_job(
            job=managed_job,
            request=request,
            exclude_manager_ids=excluded,
        )
        current = stateless_current_assignment(managed_job)
        return Response(
            {
                "job_id": managed_job.pk,
                "job_code": job_code(managed_job),
                "results": rows,
                "managers": rows,
                "count": len(rows),
                "current_assignment": assignment_payload(current) if current else None,
            }
        )


class JobChooseForMeView(APIView):
    """POST .../jobs/<job>/choose-for-me/ — top-ranked manager, printy_auto."""

    permission_classes = [AllowAny]
    throttle_classes = [ChooseForMeThrottle]

    def post(self, request, job):
        managed_job = _resolve_job(job)
        denied = _authorize_job_client(request, managed_job, job_key=job)
        if denied is not None:
            return denied
        try:
            assignment, created = choose_for_me(job=managed_job)
        except ManagerAssignmentError as exc:
            return _error_response(exc)
        return Response(
            _assignment_body(assignment, created=created),
            status=status.HTTP_200_OK,
        )


class JobAssignManagerView(APIView):
    """POST .../jobs/<job>/assign-manager/ — client picks one manager."""

    permission_classes = [AllowAny]

    def post(self, request, job):
        managed_job = _resolve_job(job)
        denied = _authorize_job_client(request, managed_job, job_key=job)
        if denied is not None:
            return denied
        data = request.data if isinstance(request.data, dict) else {}
        target = data.get("manager_id") or data.get("manager") or data.get("public_id")
        if target in (None, ""):
            return Response(
                {
                    "code": "manager_id_required",
                    "detail": "manager_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        manager = resolve_manager(target)
        if manager is None:
            return Response(
                {"code": "manager_not_found", "detail": "Manager not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            assignment, created = assign_manager(
                job=managed_job,
                manager=manager,
                assigned_by=JobManagerAssignment.AssignedBy.CLIENT,
            )
        except ManagerAssignmentError as exc:
            return _error_response(exc)
        return Response(
            _assignment_body(assignment, created=created),
            status=status.HTTP_200_OK,
        )


class JobSwitchManagerView(APIView):
    """POST .../jobs/<job>/switch-manager/ — body { manager_id | "auto" }."""

    permission_classes = [AllowAny]
    throttle_classes = [ManagerSwitchThrottle]

    def post(self, request, job):
        managed_job = _resolve_job(job)
        denied = _authorize_job_client(request, managed_job, job_key=job)
        if denied is not None:
            return denied
        data = request.data if isinstance(request.data, dict) else {}
        target = data.get("manager_id")
        if target is None:
            target = data.get("target")
        if target is None and data.get("auto") in (True, "true", "auto", "1", 1):
            target = "auto"
        if target in (None, ""):
            # Idempotent read-like behavior is not assumed: require a target.
            return Response(
                {
                    "code": "manager_id_required",
                    "detail": 'Send {"manager_id": <id>} or {"manager_id": "auto"}.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            assignment, idempotent = switch_manager(
                job=managed_job,
                target=target,
            )
        except ManagerAssignmentError as exc:
            return _error_response(exc)
        return Response(
            _assignment_body(assignment, created=not idempotent, extra={"idempotent": idempotent}),
            status=status.HTTP_200_OK,
        )


class ManagerAssignmentAcceptView(APIView):
    """Manager-side accept for an active assignment (records responded_at)."""

    permission_classes = [IsAuthenticated]

    def post(self, request, job):
        managed_job = _resolve_job(job)
        assignment = (
            JobManagerAssignment.objects.filter(
                job=managed_job,
                manager=request.user,
                status__in=JobManagerAssignment.ACTIVE_STATUSES,
            )
            .order_by("-assigned_at", "-id")
            .first()
        )
        if assignment is None:
            return Response(
                {"code": "not_assigned_manager", "detail": "No active assignment for you on this job."},
                status=status.HTTP_403_FORBIDDEN,
            )
        assignment = record_manager_response(
            assignment, status=JobManagerAssignment.Status.ACCEPTED
        )
        return Response(_assignment_body(assignment, created=False))


class ManagerAssignmentDeclineView(APIView):
    """Manager-side decline for an active assignment (makes switch eligible now)."""

    permission_classes = [IsAuthenticated]

    def post(self, request, job):
        managed_job = _resolve_job(job)
        assignment = (
            JobManagerAssignment.objects.filter(
                job=managed_job,
                manager=request.user,
                status__in=JobManagerAssignment.ACTIVE_STATUSES,
            )
            .order_by("-assigned_at", "-id")
            .first()
        )
        if assignment is None:
            return Response(
                {"code": "not_assigned_manager", "detail": "No active assignment for you on this job."},
                status=status.HTTP_403_FORBIDDEN,
            )
        assignment = record_manager_response(
            assignment, status=JobManagerAssignment.Status.DECLINED
        )
        return Response(_assignment_body(assignment, created=False))


class ManagerResponseStatsView(APIView):
    """Internal manager stat: median response time and on-time %."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
            manager_id = request.query_params.get("manager_id")
            if manager_id:
                from accounts.models import User

                target = User.objects.filter(pk=manager_id).first()
            else:
                target = user
        else:
            target = user
        if target is None:
            return Response(
                {"detail": "Manager not found."}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(manager_response_stats(target))
