"""Computed attention counts for the signed-in viewer's active role.

GET /api/me/attention/ -> ``{total, jobs, quotes}``. Uses the same
``resolve_*_next_step`` + ``build_attention`` pair as every card/list row so
the badge can never disagree with the dots. No model fields or migrations.
"""
from __future__ import annotations

from django.db.models import Q
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.services.roles import (
    ActiveRoleNotHeld,
    CANONICAL_CLIENT_ROLE,
    CANONICAL_PARTNER_ROLE,
    CANONICAL_PRODUCTION_ROLE,
    CANONICAL_SUPER_ADMIN_ROLE,
    get_request_active_role_raw,
    validate_active_role,
)
from jobs.action_resolver import resolve_next_step
from jobs.attention import build_attention
from jobs.models import JobAssignment, ManagedJob
from jobs.quote_next_step import resolve_quote_next_step
from jobs.visibility import partner_managed_job_filter
from quotes.models import CalculatorDraft, ManagerCalculatorQuote, QuoteRequest

_ACTIVE_TO_VIEWER = {
    CANONICAL_CLIENT_ROLE: "buyer",
    CANONICAL_PARTNER_ROLE: "manager",
    CANONICAL_PRODUCTION_ROLE: "printer",
}


def _job_queryset(queryset):
    return (
        queryset.select_related(
            "client",
            "broker",
            "assigned_shop",
            "source_quote",
            "source_quote_request",
        )
        .prefetch_related("assignments", "job_files")
        .distinct()
    )


def _request_queryset(queryset):
    return (
        queryset.select_related(
            "shop",
            "assigned_manager",
            "on_behalf_of",
            "created_by",
            "source_draft",
        )
        .prefetch_related("quotes", "managed_jobs", "attachments")
        .distinct()
    )


def _count_jobs(queryset, viewer_role: str) -> int:
    count = 0
    for job in _job_queryset(queryset):
        step = resolve_next_step(job, viewer_role)
        if build_attention(job, viewer_role, step)["needs_you"]:
            count += 1
    return count


def _count_requests(queryset, viewer_role: str) -> int:
    count = 0
    for request_row in _request_queryset(queryset):
        step = resolve_quote_next_step(
            quote_request=request_row, viewer_role=viewer_role
        )
        if build_attention(request_row, viewer_role, step)["needs_you"]:
            count += 1
    return count


def attention_counts_for_user(user, active_role: str) -> dict[str, int] | None:
    """Return {total, jobs, quotes} for one user's validated active role.

    Returns None for an unsupported role; the endpoints decide the response.
    """
    viewer_role = _ACTIVE_TO_VIEWER.get(active_role)
    if viewer_role is None:
        return {"total": 0, "jobs": 0, "quotes": 0} if active_role == CANONICAL_SUPER_ADMIN_ROLE else None

    if viewer_role == "buyer":
        jobs_qs = ManagedJob.objects.filter(
            Q(client=user) | Q(created_by=user)
        ).distinct()
        requests_qs = QuoteRequest.objects.filter(
            Q(created_by=user) | Q(on_behalf_of=user)
        ).distinct()
        drafts_qs = (
            CalculatorDraft.objects.filter(user=user)
            .exclude(generated_requests__isnull=False)
            .distinct()
        )
        jobs_count = _count_jobs(jobs_qs, viewer_role)
        quotes_count = _count_requests(requests_qs, viewer_role)
        for draft in drafts_qs:
            step = resolve_quote_next_step(
                calculator_draft=draft, viewer_role=viewer_role
            )
            if build_attention(draft, viewer_role, step)["needs_you"]:
                quotes_count += 1

    elif viewer_role == "manager":
        jobs_qs = ManagedJob.objects.filter(
            partner_managed_job_filter(user)
        ).distinct()
        requests_qs = QuoteRequest.objects.filter(
            Q(created_by=user)
            | Q(assigned_manager=user)
            | Q(managed_jobs__broker=user)
        ).distinct()
        calculator_qs = (
            ManagerCalculatorQuote.objects.filter(manager=user)
            .select_related("quote_request", "quote")
            .prefetch_related(
                "quote_request__managed_jobs",
                "quote_request__quotes",
                "quote_request__attachments",
            )
            .distinct()
        )
        jobs_count = _count_jobs(jobs_qs, viewer_role)
        quotes_count = _count_requests(requests_qs, viewer_role)
        for record in calculator_qs:
            step = resolve_quote_next_step(
                calculator_quote=record, viewer_role=viewer_role
            )
            if build_attention(record, viewer_role, step)["needs_you"]:
                quotes_count += 1

    else:  # printer
        assignments_qs = (
            JobAssignment.objects.filter(
                assigned_shop__owner=user,
                reassigned_from__isnull=True,
            )
            .select_related(
                "assigned_shop",
                "managed_job",
                "managed_job__assigned_shop",
                "managed_job__source_quote_request",
                "managed_job__source_quote",
            )
            .prefetch_related(
                "managed_job__assignments",
                "managed_job__job_files",
                "managed_job__job_events",
            )
        )
        jobs_count = 0
        for assignment in assignments_qs:
            job = assignment.managed_job
            step = resolve_next_step(job, viewer_role)
            if build_attention(assignment, viewer_role, step)["needs_you"]:
                jobs_count += 1
        quotes_count = 0

    return {
        "total": int(jobs_count) + int(quotes_count),
        "jobs": int(jobs_count),
        "quotes": int(quotes_count),
    }


class AttentionCountsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            active_role = validate_active_role(
                request.user, get_request_active_role_raw(request)
            )
        except ActiveRoleNotHeld as exc:
            return Response({"detail": str(exc)}, status=403)

        counts = attention_counts_for_user(request.user, active_role)
        if counts is None:
            return Response({"detail": "Unsupported role."}, status=403)
        return Response(counts)


__all__ = ["AttentionCountsView", "attention_counts_for_user"]
