"""Admin registrations for canonical managed job models."""
from datetime import timedelta
from decimal import Decimal

from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.html import format_html

from core.templatetags.printy_admin import badge_tone
from jobs.audit_services import record_job_status_event
from jobs.models import JobAssignment, JobFile, ManagedJob, ManagedJobPayout, JobStatusEvent
from jobs.payment_services import initialize_settlement_for_managed_job
from jobs.payout_services import release_managed_job_payouts
from jobs.timing_services import record_lateness


def _status_badge(value, label=None):
    if value in (None, ""):
        return "—"
    text = label or value
    return format_html(
        '<span class="pi-badge pi-badge-{}">{}</span>', badge_tone(value), text
    )


class JobAssignmentInline(admin.TabularInline):
    model = JobAssignment
    extra = 0
    fields = [
        "assigned_shop",
        "status",
        "due_at",
        "urgency_type",
        "accepted_at",
        "rejected_at",
        "assignment_notes",
    ]
    show_change_link = True
    verbose_name_plural = "Shop assignments"


class JobFileInline(admin.TabularInline):
    model = JobFile
    extra = 0
    fields = [
        "file",
        "original_filename",
        "file_type",
        "visibility",
        "status",
        "version",
        "assignment",
    ]
    show_change_link = True
    verbose_name_plural = "Job files"


class JobStatusEventInline(admin.TabularInline):
    model = JobStatusEvent
    extra = 0
    can_delete = False
    fields = ["created_at", "event_type", "actor", "assignment", "job_file", "summary"]
    readonly_fields = fields
    show_change_link = True
    verbose_name_plural = "Job status events"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ManagedJobPayoutInline(admin.TabularInline):
    model = ManagedJobPayout
    extra = 0
    fields = [
        "recipient_role",
        "recipient",
        "amount",
        "currency",
        "status",
        "disbursement_mode",
        "transfer_reference",
        "released_at",
    ]
    readonly_fields = ["released_at"]
    show_change_link = True
    verbose_name_plural = "Payouts"


def _active_assignment(managed_job: ManagedJob) -> JobAssignment | None:
    return (
        managed_job.assignments.filter(reassigned_from__isnull=True)
        .select_related("assigned_shop")
        .first()
    )


@admin.register(ManagedJob)
class ManagedJobAdmin(admin.ModelAdmin):
    list_display = [
        "managed_reference",
        "title",
        "assigned_shop",
        "status_badge",
        "payment_status_badge",
        "assignment_status_badge",
        "payout_hold",
        "created_at",
    ]
    list_filter = ["status", "payment_status", "assignment_status", "payout_hold", "assigned_shop"]
    search_fields = [
        "managed_reference",
        "title",
        "client__email",
        "broker__email",
        "assigned_shop__name",
    ]
    list_select_related = ["assigned_shop", "client", "broker"]
    actions = ["release_payouts", "flag_late_sla_hold", "clear_payout_hold"]
    # Prompt 7: status and the delivery/handover trail move only through the
    # workflow services (buyer handover confirmation, dispute resolution), so
    # the admin form must not be a side door to ``completed``. The handover
    # code itself is never shown.
    exclude = ["handover_code"]
    readonly_fields = [
        "status",
        "delivered_at",
        "completed_at",
        "handover_code_set_at",
        "handover_code_set_by",
        "handover_failed_attempts",
        "handover_confirmed_at",
        "handover_confirmed_by",
        "completion_method",
        "created_at",
        "updated_at",
    ]
    inlines = [
        JobAssignmentInline,
        JobFileInline,
        JobStatusEventInline,
        ManagedJobPayoutInline,
    ]
    fieldsets = (
        (
            "Job overview",
            {
                "fields": (
                    ("managed_reference", "title"),
                    ("client", "broker"),
                    "assigned_shop",
                    "delivery_address",
                )
            },
        ),
        (
            "Source records",
            {
                "fields": (
                    ("source_quote_request", "source_quote"),
                    ("source_production_order", "created_by"),
                )
            },
        ),
        (
            "Workflow and status",
            {
                "fields": (
                    ("payment_status", "assignment_status"),
                    ("exception_status", "current_stage"),
                    ("stage_owner", "operational_priority_level"),
                    ("urgency_type", "fulfillment_mode"),
                    ("topology_type", "speed_tier"),
                )
            },
        ),
        (
            "Financials",
            {
                "fields": (
                    ("client_total", "printy_fee"),
                    ("broker_payout", "fee_waived"),
                    "payout_hold",
                    ("urgency_multiplier", "urgency_fee"),
                    ("after_hours_fee", "rush_premium"),
                    "rush_premium_status",
                )
            },
        ),
        (
            "Delivery and deadlines",
            {
                "fields": (
                    ("requested_deadline", "requested_delivery_time"),
                    ("due_date", "due_date_acknowledged_at"),
                    ("due_date_revision_count", "lateness_minutes"),
                    ("is_late", "artwork_required"),
                    "artwork_reminder_sent",
                )
            },
        ),
        (
            "Operations flags and snapshots",
            {
                "classes": ("collapse",),
                "fields": (
                    ("dispute_open", "production_issue_flag"),
                    ("delivery_issue_flag", "ops_review_required"),
                    ("operational_snapshot", "workflow_metadata"),
                    "relationship_snapshot",
                ),
            },
        ),
        (
            "Lifecycle timestamps",
            {
                "classes": ("collapse",),
                "fields": (
                    ("accepted_at", "payment_confirmed_at"),
                    ("dispatched_at", "dispatched_by"),
                    ("assigned_at", "production_started_at"),
                    ("ready_at", "disputed_at"),
                    "cancelled_at",
                ),
            },
        ),
        (
            "Protected workflow state (read-only)",
            {
                "classes": ("collapse",),
                "description": (
                    "Status and handover fields are managed by the workflow services only. "
                    "They are shown here for reference."
                ),
                "fields": (
                    "status",
                    ("delivered_at", "completed_at"),
                    ("handover_code_set_at", "handover_code_set_by"),
                    ("handover_failed_attempts", "handover_confirmed_at"),
                    ("handover_confirmed_by", "completion_method"),
                    ("created_at", "updated_at"),
                ),
            },
        ),
    )

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        return _status_badge(obj.status, obj.get_status_display())

    @admin.display(description="Payment", ordering="payment_status")
    def payment_status_badge(self, obj):
        return _status_badge(obj.payment_status, obj.get_payment_status_display())

    @admin.display(description="Assignment", ordering="assignment_status")
    def assignment_status_badge(self, obj):
        return _status_badge(obj.assignment_status, obj.get_assignment_status_display())

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "money-summary/",
                self.admin_site.admin_view(self.money_summary_view),
                name="jobs_managedjob_money_summary",
            )
        ]
        return custom_urls + urls

    def money_summary_view(self, request):
        """Per-manager money totals (law 51): read-only, test jobs excluded."""
        from accounts.models import User
        from pricing.services.manager_money import manager_money_summary

        include_test = str(request.GET.get("include_test") or "").strip().lower() in {"1", "true", "yes"}
        range_key = str(request.GET.get("range") or "all").strip().lower()
        if range_key not in {"7d", "30d", "all"}:
            range_key = "all"
        manager_ids = (
            ManagedJob.objects.filter(broker__isnull=False)
            .values_list("broker_id", flat=True)
            .distinct()
        )
        rows = []
        for manager in User.objects.filter(pk__in=manager_ids).order_by("email"):
            summary = manager_money_summary(
                manager, range_key=range_key, include_test=include_test
            )
            rows.append(
                {
                    "manager": manager,
                    "totals": summary["totals"],
                    "by_source": summary["by_source"],
                }
            )
        context = {
            **self.admin_site.each_context(request),
            "title": "Manager money summary",
            "opts": self.model._meta,
            "rows": rows,
            "range_key": range_key,
            "include_test": include_test,
        }
        return render(request, "admin/jobs/managedjob/money_summary.html", context)

    @admin.action(description="Release manager and printer payouts")
    def release_payouts(self, request, queryset):
        released = 0
        from jobs.payout_run_services import custody_release_blockers

        for managed_job in queryset:
            try:
                blockers = custody_release_blockers(managed_job)
                if blockers:
                    self.message_user(
                        request,
                        f"{managed_job.managed_reference or managed_job.id}: payout not released — "
                        + "; ".join(item["detail"] for item in blockers),
                        level=messages.ERROR,
                    )
                    continue
                initialize_settlement_for_managed_job(managed_job=managed_job)
                result = release_managed_job_payouts(managed_job=managed_job, released_by=request.user)
                released += 1
                reconciliation = result.get("reconciliation") or {}
                self.message_user(
                    request,
                    f"{managed_job.managed_reference}: paid out "
                    f"{reconciliation.get('total_paid_out', '0.00')} of "
                    f"{reconciliation.get('client_total', '0.00')} "
                    f"(Printy fee {reconciliation.get('printy_fee', '0.00')}).",
                    level=messages.SUCCESS,
                )
            except (ValidationError, ValueError) as exc:
                self.message_user(
                    request,
                    f"{managed_job.managed_reference}: payout not released — {exc}",
                    level=messages.ERROR,
                )
        if released:
            self.message_user(
                request,
                f"{released} job(s) released. The buyer already saw the completion confirmation.",
                level=messages.INFO,
            )

    @admin.action(description="Flag late SLA and hold 10%% of the printer payout")
    def flag_late_sla_hold(self, request, queryset):
        now = timezone.now()
        for managed_job in queryset:
            assignment = _active_assignment(managed_job)
            if managed_job.due_date is None or managed_job.due_date >= now:
                managed_job.due_date = now - timedelta(minutes=30)
                managed_job.save(update_fields=["due_date", "updated_at"])
            record_lateness(managed_job)
            managed_job.refresh_from_db(fields=["is_late", "lateness_minutes"])

            base = Decimal(str(getattr(assignment, "shop_payout", None) or "0.00"))
            hold = (base * Decimal("0.10")).quantize(Decimal("0.01"))
            snapshot = dict(managed_job.operational_snapshot or {})
            snapshot["lateness_hold"] = {
                "rate": "0.10",
                "base": "shop_payout",
                "base_amount": str(base),
                "amount": str(hold),
                "recorded_at": now.isoformat(),
                "recorded_by": request.user.id,
            }
            managed_job.operational_snapshot = snapshot
            managed_job.payout_hold = True
            managed_job.save(update_fields=["payout_hold", "operational_snapshot", "updated_at"])
            record_job_status_event(
                managed_job=managed_job,
                assignment=assignment,
                event_type="lateness_hold",
                actor=request.user,
                summary="Late SLA: 10% of the printer payout is held for review.",
                metadata={"hold_rate": "0.10", "hold_amount": str(hold), "base": "shop_payout"},
            )
            self.message_user(
                request,
                f"{managed_job.managed_reference}: late by {managed_job.lateness_minutes} min; "
                f"{hold} held (10% of the printer payout).",
                level=messages.WARNING,
            )

    @admin.action(description="Clear the payout hold (after ops review)")
    def clear_payout_hold(self, request, queryset):
        cleared = 0
        for managed_job in queryset.filter(payout_hold=True):
            managed_job.payout_hold = False
            snapshot = dict(managed_job.operational_snapshot or {})
            previous = snapshot.pop("lateness_hold", None)
            if previous:
                snapshot["lateness_hold_cleared"] = {
                    **previous,
                    "cleared_at": timezone.now().isoformat(),
                    "cleared_by": request.user.id,
                }
            managed_job.operational_snapshot = snapshot
            managed_job.save(update_fields=["payout_hold", "operational_snapshot", "updated_at"])
            record_job_status_event(
                managed_job=managed_job,
                event_type="lateness_hold_cleared",
                actor=request.user,
                summary="Ops cleared the lateness payout hold after review.",
                metadata={"previous_hold": previous or {}},
            )
            cleared += 1
        if cleared:
            self.message_user(
                request,
                f"{cleared} payout hold(s) cleared. Payouts can now be released.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(request, "No held payouts in that selection.", level=messages.INFO)


@admin.register(JobAssignment)
class JobAssignmentAdmin(admin.ModelAdmin):
    list_display = ["managed_job", "assigned_shop", "status_badge", "due_at", "created_at"]
    list_filter = ["status", "assigned_shop"]
    search_fields = [
        "managed_job__managed_reference",
        "managed_job__title",
        "assigned_shop__name",
    ]
    list_select_related = ["managed_job", "assigned_shop"]

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        return _status_badge(obj.status, obj.get_status_display())


@admin.register(ManagedJobPayout)
class ManagedJobPayoutAdmin(admin.ModelAdmin):
    list_display = [
        "managed_job",
        "recipient_role",
        "recipient",
        "amount",
        "status",
        "disbursement_mode",
        "transfer_reference",
        "released_at",
    ]
    list_filter = ["recipient_role", "status", "disbursement_mode", "released_at"]
    search_fields = ["managed_job__managed_reference", "recipient__email", "release_reference", "transfer_reference"]
    readonly_fields = ["created_at", "updated_at", "released_at", "failed_at"]
    fieldsets = (
        (None, {"fields": ("managed_job", "recipient_role", "recipient", "amount", "currency", "assignment")}),
        (
            "Disbursement",
            {
                "fields": ("status", "disbursement_mode", "transfer_reference", "released_at", "released_by"),
                "description": (
                    "Printy has no automatic payout provider. 'released' means an admin "
                    "transferred the money manually and recorded the reference above. "
                    "Payouts left in 'pending' or 'failed' have NOT been paid."
                ),
            },
        ),
        ("Failure trail", {"fields": ("failure_reason", "failed_at", "provider_response")}),
        ("Audit", {"fields": ("release_reference", "metadata", "created_at", "updated_at")}),
    )


@admin.register(JobFile)
class JobFileAdmin(admin.ModelAdmin):
    list_display = ["managed_job", "original_filename", "file_type", "visibility", "status_badge", "created_at"]
    list_filter = ["file_type", "visibility", "status"]
    search_fields = ["managed_job__managed_reference", "original_filename"]
    list_select_related = ["managed_job"]

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        return _status_badge(obj.status, obj.get_status_display())


@admin.register(JobStatusEvent)
class JobStatusEventAdmin(admin.ModelAdmin):
    list_display = ["managed_job", "event_type", "actor", "created_at"]
    list_filter = ["event_type"]
    search_fields = ["managed_job__managed_reference", "event_type", "summary"]
    list_select_related = ["managed_job", "actor"]
