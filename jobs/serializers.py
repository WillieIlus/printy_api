"""JobShare API serializers."""
from decimal import Decimal

from django.urls import reverse
from rest_framework import serializers

from api.visibility import (
    CLIENT_ACTOR,
    OPS_ACTOR,
    PARTNER_ACTOR,
    PUBLIC_ACTOR,
    SHOP_ACTOR,
    can_actor_view_shop_name,
    resolve_actor,
)
from jobs.artwork_confirmation import get_artwork_confirmation_payload
from jobs.artwork_workflow import get_artwork_workflow_payload
from jobs.file_services import managed_job_has_artwork, shop_safe_filename
from jobs.job_codes import job_code, job_from_quote_ref, job_tracking_url
from jobs.models import JobAssignment, JobFile, ManagedJob, JobStatusEvent
from jobs.workflow import project_workflow_state


def canonicalize_job_status(*, payment_status: str, reconciliation_status: str) -> str:
    # TODO(batch-2): remove reference to deleted billing status helper
    return reconciliation_status or payment_status or ""


def canonical_label(status: str) -> str:
    # TODO(batch-2): remove reference to deleted billing status helper
    return str(status or "").replace("_", " ").title()


def _money(value) -> str | None:
    if value is None:
        return None
    try:
        return str(Decimal(str(value)).quantize(Decimal("0.01")))
    except Exception:
        return None


class ManagedJobSerializer(serializers.ModelSerializer):
    job_reference = serializers.CharField(source="managed_reference", read_only=True)
    code = serializers.SerializerMethodField()
    from_quote_ref = serializers.SerializerMethodField()
    tracking_url = serializers.SerializerMethodField()
    quote_request_reference = serializers.SerializerMethodField()
    quote_reference = serializers.SerializerMethodField()
    tracking_reference = serializers.SerializerMethodField()
    # DEPRECATED (P10/C04): use ticket. Kept for compatibility.
    workflow_projection = serializers.SerializerMethodField()
    file_count = serializers.SerializerMethodField()
    payment_count = serializers.SerializerMethodField()
    urgency_label = serializers.SerializerMethodField()
    artwork_uploaded = serializers.SerializerMethodField()
    artwork_confirmation = serializers.SerializerMethodField()
    artwork_workflow = serializers.SerializerMethodField()
    ticket = serializers.SerializerMethodField()

    class Meta:
        model = ManagedJob
        fields = [
            "id",
            "managed_reference",
            "job_reference",
            "code",
            "from_quote_ref",
            "tracking_url",
            "quote_request_reference",
            "quote_reference",
            "tracking_reference",
            "title",
            "status",
            "payment_status",
            "assignment_status",
            "exception_status",
            "fulfillment_mode",
            "topology_type",
            "payout_hold",
            "dispute_open",
            "production_issue_flag",
            "delivery_issue_flag",
            "ops_review_required",
            "artwork_required",
            "artwork_uploaded",
            "artwork_confirmation",
            "artwork_workflow",
            "urgency_type",
            "urgency_label",
            "urgency_fee",
            "after_hours_fee",
            "requested_deadline",
            "requested_delivery_time",
            "operational_priority_level",
            "file_count",
            "payment_count",
            "workflow_projection",
            "ticket",
            "accepted_at",
            "payment_confirmed_at",
            "assigned_at",
            "ready_at",
            "delivered_at",
            "completed_at",
            "created_at",
            "updated_at",
        ]

    def get_workflow_projection(self, obj):
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        # DEPRECATED (P10/C04): use ticket. Kept for compatibility.
        return project_workflow_state(
            status=obj.status,
            actor=actor,
            payment_status=obj.payment_status,
            assignment_status=obj.assignment_status,
            exception_status=obj.exception_status,
            urgency_type=obj.urgency_type,
            operational_priority_level=obj.operational_priority_level,
        )

    def get_ticket(self, obj):
        # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
        try:
            from jobs.ticket_projection import build_ticket
            request = self.context.get("request")
            user = getattr(request, "user", None)
            actor = resolve_actor(user)
            role = {
                CLIENT_ACTOR: "buyer",
                PARTNER_ACTOR: "manager",
                SHOP_ACTOR: "printer",
                OPS_ACTOR: "admin",
                PUBLIC_ACTOR: "public",
            }.get(actor, "buyer")
            return build_ticket(obj, viewer_role=role, viewer_user=user)
        except Exception:
            return None

    def get_quote_request_reference(self, obj):
        quote_request = getattr(obj, "source_quote_request", None)
        if quote_request is None:
            return ""
        return getattr(quote_request, "ticket_reference", "") or quote_request.request_reference or f"JT-{quote_request.id}"

    def get_quote_reference(self, obj):
        quote = getattr(obj, "source_quote", None)
        if quote is None:
            return ""
        return quote.quote_reference or f"Q-{quote.id}"

    def get_tracking_reference(self, obj):
        return obj.managed_reference or str(obj.tracking_token)

    def get_code(self, obj):
        # Law 10.1: the immutable code is the source quote reference.
        return job_code(obj)

    def get_from_quote_ref(self, obj):
        return job_from_quote_ref(obj)

    def get_tracking_url(self, obj):
        # Law 7.7/10.1: a code-only tracking link (no secret token).
        return job_tracking_url(obj)

    def get_file_count(self, obj):
        return obj.job_files.count()

    def get_payment_count(self, obj):
        payments = getattr(obj, "canonical_payments", None) or getattr(obj, "payments", None)
        return payments.count() if payments is not None else 0

    def get_urgency_label(self, obj):
        return getattr(obj, "get_urgency_type_display", lambda: "")() or ""

    def get_artwork_uploaded(self, obj):
        return managed_job_has_artwork(managed_job=obj)

    def get_artwork_confirmation(self, obj):
        return get_artwork_confirmation_payload(obj)

    def get_artwork_workflow(self, obj):
        return get_artwork_workflow_payload(obj)


# DEPRECATED (Stage 1A): legacy public tracking projection. Use the role-aware
# card endpoint (managed-jobs/<pk>/card/) for one stage/owner/next action and
# the single thread. This serializer remains for compatibility.
class ManagedJobPublicTrackingSerializer(serializers.ModelSerializer):
    tracking_reference = serializers.SerializerMethodField()
    code = serializers.SerializerMethodField()
    job_status = serializers.SerializerMethodField()
    estimated_ready = serializers.SerializerMethodField()
    # DEPRECATED (P10/C04): use ticket.next_action.
    next_action = serializers.SerializerMethodField()
    # DEPRECATED (P10/C04): use ticket.current_stage_key.
    current_stage = serializers.SerializerMethodField()
    # DEPRECATED (P10/C04): use ticket.stages.
    stage_label = serializers.SerializerMethodField()
    # DEPRECATED (P10/C04): use ticket.owner.
    stage_owner = serializers.SerializerMethodField()
    due_date = serializers.DateTimeField(read_only=True)
    is_late = serializers.SerializerMethodField()
    # DEPRECATED (P10/C04): use ticket.stages (7-stage). Kept for compatibility.
    timeline = serializers.SerializerMethodField()
    ticket = serializers.SerializerMethodField()

    class Meta:
        model = ManagedJob
        fields = [
            "tracking_reference",
            "code",
            "job_status",
            "estimated_ready",
            "next_action",
            "current_stage",
            "stage_label",
            "stage_owner",
            "due_date",
            "is_late",
            "timeline",
            "ticket",
        ]

    def get_tracking_reference(self, obj):
        return obj.managed_reference or str(obj.tracking_token)

    def get_code(self, obj):
        # Law 10.1: the one code, the source quote reference.
        return job_code(obj)

    def get_job_status(self, obj):
        return getattr(obj, "get_status_display", lambda: obj.status)()

    def get_estimated_ready(self, obj):
        return getattr(getattr(obj, "source_quote", None), "estimated_ready_at", None)

    def get_next_action(self, obj):
        if obj.ready_at:
            return "Your job is ready for the next collection or delivery step."
        if obj.payment_status == "pending":
            return "Sign in to review any private payment or artwork actions."
        return "Check back here for the next public status update."

    def _timing(self, obj):
        from jobs.timing import timing_fields

        return timing_fields(obj)

    def get_current_stage(self, obj):
        return self._timing(obj).get("current_stage") or ""

    def get_stage_label(self, obj):
        return self._timing(obj).get("stage_label") or ""

    def get_stage_owner(self, obj):
        return self._timing(obj).get("stage_owner") or ""

    def get_is_late(self, obj):
        return bool(self._timing(obj).get("is_late"))

    def get_timeline(self, obj):
        # Law 7.6: the public track-job view shows the full stage timeline with
        # owner, SLA, time taken/elapsed, remaining and overdue flags. No prices.
        # DEPRECATED (P10/C04): use ticket.stages (7-stage). Kept for compatibility.
        from jobs.timing import stage_timeline

        return stage_timeline(obj, events=list(obj.job_events.all()))

    def get_ticket(self, obj):
        # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
        try:
            from jobs.ticket_projection import build_ticket
            request = self.context.get("request")
            user = getattr(request, "user", None)
            # Public tracking serializer is role-agnostic; mask as public/buyer-safe.
            return build_ticket(obj, viewer_role="public", viewer_user=user)
        except Exception:
            return None


# DEPRECATED (Stage 1A): legacy printer/assignment projection. It still carries
# production_stage, next_allowed_actions, printer_action and next_step for
# compatibility; new clients read the single card projection instead.
class JobAssignmentSerializer(serializers.ModelSerializer):
    assignment_reference = serializers.SerializerMethodField()
    shop_name = serializers.SerializerMethodField()
    managed_reference = serializers.CharField(source="managed_job.managed_reference", read_only=True)
    job_reference = serializers.CharField(source="managed_job.managed_reference", read_only=True)
    quote_request_reference = serializers.SerializerMethodField()
    quote_reference = serializers.SerializerMethodField()
    managed_job_status = serializers.CharField(source="managed_job.status", read_only=True)
    managed_job_payment_status = serializers.CharField(source="managed_job.payment_status", read_only=True)
    workflow_projection = serializers.SerializerMethodField()
    urgency_label = serializers.CharField(source="get_urgency_type_display", read_only=True)
    production_stage = serializers.SerializerMethodField()
    production_stage_label = serializers.SerializerMethodField()
    production_timeline_steps = serializers.SerializerMethodField()
    current_step = serializers.SerializerMethodField()
    next_allowed_actions = serializers.SerializerMethodField()
    payment_confirmed = serializers.SerializerMethodField()
    payout_amount = serializers.SerializerMethodField()
    payout_status_label = serializers.SerializerMethodField()
    artwork_available = serializers.SerializerMethodField()
    proof_status = serializers.SerializerMethodField()
    canonical = serializers.SerializerMethodField()
    timing = serializers.SerializerMethodField()
    section = serializers.SerializerMethodField()
    section_label = serializers.SerializerMethodField()
    needs_attention = serializers.SerializerMethodField()
    muted = serializers.SerializerMethodField()
    timeline = serializers.SerializerMethodField()
    next_step = serializers.SerializerMethodField()
    # Computed single-answer "does this assignment need me" projection.
    attention = serializers.SerializerMethodField()
    # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
    ticket = serializers.SerializerMethodField()
    # Law Part 5 / prompt 4: one-action printer stage workflow. The label is
    # decided by the server; the client never invents an action.
    printer_action = serializers.SerializerMethodField()
    printer_workflow = serializers.SerializerMethodField()
    can_undo = serializers.SerializerMethodField()
    undo_expires_at = serializers.SerializerMethodField()

    class Meta:
        model = JobAssignment
        fields = [
            "id",
            "assignment_reference",
            "managed_job",
            "managed_reference",
            "job_reference",
            "quote_request_reference",
            "quote_reference",
            "assigned_shop",
            "shop_name",
            "status",
            "urgency_type",
            "urgency_label",
            "operational_priority_level",
            "managed_job_status",
            "managed_job_payment_status",
            "production_stage",
            "production_stage_label",
            "production_timeline_steps",
            "current_step",
            "next_allowed_actions",
            "payment_confirmed",
            "payout_amount",
            "payout_status_label",
            "artwork_available",
            "proof_status",
            "canonical",
            "timing",
            "section",
            "section_label",
            "needs_attention",
            "muted",
            "timeline",
            "next_step",
            "attention",
            "ticket",
            "printer_action",
            "printer_workflow",
            "can_undo",
            "undo_expires_at",
            "workflow_projection",
            "production_order",
            "due_at",
            "requested_deadline",
            "accepted_at",
            "rejected_at",
            "assignment_notes",
        ]

    def get_shop_name(self, obj):
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor in {SHOP_ACTOR, OPS_ACTOR, PARTNER_ACTOR} and can_actor_view_shop_name(actor=actor, topology_mode="managed"):
            return getattr(obj.assigned_shop, "name", "") if obj.assigned_shop_id else ""
        return None

    def get_assignment_reference(self, obj):
        return f"PA-{obj.id:04d}"

    def get_quote_request_reference(self, obj):
        quote_request = getattr(obj.managed_job, "source_quote_request", None)
        if quote_request is None:
            return ""
        return getattr(quote_request, "ticket_reference", "") or quote_request.request_reference or f"JT-{quote_request.id}"

    def get_quote_reference(self, obj):
        quote = getattr(obj.managed_job, "source_quote", None) or getattr(obj, "source_quote", None)
        if quote is None:
            return ""
        return quote.quote_reference or f"Q-{quote.id}"

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor in {CLIENT_ACTOR, PUBLIC_ACTOR}:
            data.pop("assigned_shop", None)
            data.pop("shop_name", None)
        return data

    def get_workflow_projection(self, obj):
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        return project_workflow_state(
            status=obj.managed_job.status,
            actor=actor,
            payment_status=obj.managed_job.payment_status,
            assignment_status=obj.managed_job.assignment_status,
            exception_status=obj.managed_job.exception_status,
            urgency_type=obj.urgency_type or obj.managed_job.urgency_type,
            operational_priority_level=obj.operational_priority_level or obj.managed_job.operational_priority_level,
        )

    def _production_stage(self, obj) -> str:
        status = str(obj.status or "").lower()
        return {
            "pending": "dispatch_received",
            "accepted": "accepted",
            "in_production": "printing",
            "finishing": "finishing",
            "ready": "ready",
            "completed": "completed",
        }.get(status, status or "dispatch_received")

    def _requires_finishing(self, obj) -> bool:
        managed_job = obj.managed_job
        snapshot = getattr(getattr(managed_job, "source_quote_request", None), "request_snapshot", None)
        if not isinstance(snapshot, dict):
            return False
        request_snapshot = snapshot.get("request_snapshot") if isinstance(snapshot.get("request_snapshot"), dict) else snapshot
        return bool(
            request_snapshot.get("lamination")
            or request_snapshot.get("lamination_label")
            or request_snapshot.get("binding_type")
            or request_snapshot.get("cover_lamination")
        )

    def get_production_stage(self, obj):
        return self._production_stage(obj)

    def get_production_stage_label(self, obj):
        return self.get_production_stage(obj).replace("_", " ").title()

    def get_current_step(self, obj):
        return self.get_production_stage(obj)

    def get_next_allowed_actions(self, obj):
        if obj.managed_job.dispute_open or str(obj.managed_job.status) == "disputed":
            return []
        status = str(obj.status or "").lower()
        # The manager approves the finished work, which makes the job ready.
        mark_ready = [] if obj.managed_job.broker_id else ["mark_ready"]
        if status == "pending":
            return ["accept", "reject"]
        if status == "accepted":
            return ["mark_printing"]
        if status == "in_production":
            actions = ["upload_proof"]
            if self._requires_finishing(obj):
                actions.append("mark_finishing")
            else:
                actions += mark_ready
            return actions
        if status == "finishing":
            return ["upload_proof", *mark_ready]
        if status == "ready":
            # Prompt 7: the shop dispatches with a handover code; only the
            # buyer's matching code completes the job.
            return ["mark_delivered"]
        return []

    def get_payment_confirmed(self, obj):
        return str(obj.managed_job.payment_status or "").lower() in {"confirmed", "paid", "completed", "release_ready", "released"}

    def get_payout_amount(self, obj):
        return _money(obj.shop_payout)

    def get_payout_status_label(self, obj):
        status = str(obj.managed_job.payment_status or "").lower()
        if status == "released":
            return "Manual payout pending"
        if status == "release_ready":
            return "Manual payout pending"
        if status == "payout_on_hold":
            return "Payout on hold"
        if status == "confirmed":
            return "Pending completion"
        return "Pending payment"

    def get_artwork_available(self, obj):
        return managed_job_has_artwork(managed_job=obj.managed_job)

    def get_proof_status(self, obj):
        cache = getattr(obj.managed_job, "_prefetched_objects_cache", None)
        if isinstance(cache, dict) and "job_files" in cache:
            proofs = [
                row
                for row in cache["job_files"]
                if str(getattr(row, "file_type", "") or "") == "proof"
            ]
            latest = max(
                proofs,
                key=lambda row: (
                    str(getattr(row, "created_at", "") or ""),
                    int(getattr(row, "id", 0) or 0),
                ),
            ) if proofs else None
            return getattr(latest, "status", "")
        latest_proof = obj.managed_job.job_files.filter(file_type="proof").order_by("-created_at", "-id").first()
        return getattr(latest_proof, "status", "")

    def get_canonical(self, obj):
        # Law 1.3: the printer sees the same canonical result projected to the
        # printer allowlist — production detail and own payout, never the buyer
        # total, per-piece price, manager margin, cost breakdown or fee tier.
        from api.canonical_jobs import build_job_projection
        from services.pricing.role_projection import ROLE_PRINTER

        return build_job_projection(obj.managed_job, ROLE_PRINTER)

    def get_timing(self, obj):
        # Law 6.3/1.3: schedule + per-stage timestamps, projected to the printer
        # allowlist. Never financial or reliability internals.
        from jobs.timing import timing_fields
        from services.pricing.role_projection import ROLE_PRINTER, project_canonical

        return project_canonical(timing_fields(obj.managed_job), ROLE_PRINTER)

    def get_next_step(self, obj):
        from jobs.action_resolver import resolve_next_step

        return resolve_next_step(obj.managed_job, "printer")

    def get_attention(self, obj):
        from jobs.attention import build_attention

        return build_attention(obj, "printer", self.get_next_step(obj))

    def get_ticket(self, obj):
        # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
        try:
            from jobs.ticket_projection import build_ticket
            job = getattr(obj, "managed_job", None)
            if job is None:
                return None
            return build_ticket(job, viewer_role="printer", viewer_user=getattr(getattr(self.context.get('request'), 'user', None), 'id', None) and getattr(self.context.get('request'), 'user', None))
        except Exception:
            return None

    def _section_flags(self, obj):
        from jobs.listing import assignment_flags

        return assignment_flags(assignment=obj)

    def get_section(self, obj):
        return self._section_flags(obj)["section"]

    def get_section_label(self, obj):
        return self._section_flags(obj)["section_label"]

    def get_needs_attention(self, obj):
        return self._section_flags(obj)["needs_attention"]

    def get_muted(self, obj):
        return self._section_flags(obj)["muted"]

    def get_timeline(self, obj):
        # Law 7.6: the printer's dashboard shows the full stage timeline with
        # owner, SLA, time taken/elapsed, remaining and overdue flags. No prices.
        from jobs.timing import stage_timeline

        events = getattr(obj.managed_job, "job_events", None)
        event_list = list(events.all()) if events is not None else []
        return stage_timeline(obj.managed_job, events=event_list)

    def _printer_progress(self, obj):
        cache = getattr(self, "_printer_progress_cache", None)
        if cache is None:
            cache = {}
            self._printer_progress_cache = cache
        key = getattr(obj, "pk", None) or id(obj)
        if key not in cache:
            from jobs.printer_workflow import build_printer_progress

            cache[key] = build_printer_progress(obj)
        return cache[key]

    def get_printer_action(self, obj):
        action = self._printer_progress(obj).get("next_action") or {}
        # Never leak money or buyer identity through an action object.
        return {
            "stage_key": action.get("stage_key", ""),
            "stage_label": action.get("stage_label", ""),
            "action": action.get("action", ""),
            "label": action.get("label", ""),
            "kind": action.get("kind", ""),
        }

    def get_printer_workflow(self, obj):
        progress = self._printer_progress(obj)
        return {
            "current_stage": progress.get("current_stage", ""),
            "current_stage_label": progress.get("current_stage_label", ""),
            "current_note": progress.get("current_note", ""),
            "stages": progress.get("stages", []),
            "time_taken_minutes": progress.get("time_taken_minutes", 0),
            "paid": progress.get("paid", False),
            "finished": progress.get("finished", False),
        }

    def get_can_undo(self, obj):
        return bool(self._printer_progress(obj).get("can_undo"))

    def get_undo_expires_at(self, obj):
        return self._printer_progress(obj).get("undo_expires_at")

    def get_production_timeline_steps(self, obj):
        operational_snapshot = obj.operational_snapshot if isinstance(obj.operational_snapshot, dict) else {}
        stage = self._production_stage(obj)
        requires_finishing = self._requires_finishing(obj)
        steps = [
            {
                "key": "dispatch_received",
                "label": "Dispatch received",
                "state": "completed",
                "completed_at": getattr(obj.managed_job, "dispatched_at", None) or obj.created_at,
            },
            {
                "key": "accepted",
                "label": "Accepted",
                "state": "completed" if stage in {"accepted", "printing", "finishing", "ready", "completed"} else ("current" if stage == "dispatch_received" else "pending"),
                "completed_at": obj.accepted_at,
            },
            {
                "key": "printing",
                "label": "Printing",
                "state": "completed" if stage in {"printing", "finishing", "ready", "completed"} else ("current" if stage == "accepted" else "pending"),
                "completed_at": getattr(obj.managed_job, "production_started_at", None),
            },
        ]
        if requires_finishing:
            steps.append(
                {
                    "key": "finishing",
                    "label": "Finishing",
                    "state": "completed" if stage in {"finishing", "ready", "completed"} else ("current" if stage == "printing" else "pending"),
                    "completed_at": operational_snapshot.get("finishing_started_at"),
                }
            )
        steps.extend(
            [
                {
                    "key": "ready",
                    "label": "Ready",
                    "state": "completed" if stage in {"ready", "completed"} else ("current" if stage == ("finishing" if requires_finishing else "printing") else "pending"),
                    "completed_at": getattr(obj.managed_job, "ready_at", None),
                },
                {
                    "key": "completed",
                    "label": "Complete",
                    "state": "completed" if stage == "completed" else ("current" if stage == "ready" else "pending"),
                    "completed_at": getattr(obj.managed_job, "completed_at", None),
                },
            ]
        )
        return steps


class JobFileSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()
    notes = serializers.SerializerMethodField()
    original_filename = serializers.SerializerMethodField()

    class Meta:
        model = JobFile
        fields = [
            "id",
            "managed_job",
            "assignment",
            "file_type",
            "visibility",
            "status",
            "version",
            "original_filename",
            "notes",
            "created_at",
            "download_url",
        ]

    def get_original_filename(self, obj):
        # Shops never see the client's original filename (it can carry their
        # identity); every other viewer keeps it. Mirrors the download view.
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor == SHOP_ACTOR:
            return shop_safe_filename(obj)
        return obj.original_filename

    def get_download_url(self, obj):
        request = self.context.get("request")
        path = reverse("job-file-download", kwargs={"pk": obj.pk})
        if request:
            return request.build_absolute_uri(path)
        return path

    def get_notes(self, obj):
        request = self.context.get("request")
        actor = resolve_actor(getattr(request, "user", None))
        if actor == OPS_ACTOR:
            return obj.notes
        if actor in {SHOP_ACTOR, PARTNER_ACTOR} and obj.visibility != "internal":
            return obj.notes
        return ""


class JobStatusEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = JobStatusEvent
        fields = [
            "id",
            "event_type",
            "summary",
            "metadata",
            "actor_name",
            "created_at",
        ]

    def get_actor_name(self, obj):
        if not obj.actor_id:
            return "System"
        return getattr(obj.actor, "name", "") or getattr(obj.actor, "email", "") or "User"


class JobActionSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=500)


class HandoverActionSerializer(JobActionSerializer):
    """Mark dispatched / "I received it": carries the delivery handover code."""

    handover_code = serializers.CharField(required=False, allow_blank=True, max_length=32, trim_whitespace=True)


class PrinterAdvanceSerializer(serializers.Serializer):
    """Body is optional by design (prompt 4.1): the server decides the stage.

    ``expected_stage`` is the idempotency guard: a retry that still names the
    stage it just completed is a no-op. ``client_time`` is accepted so a client
    cannot fail while sending it, then deliberately ignored (prompt 4.4).
    """

    expected_stage = serializers.CharField(required=False, allow_blank=True, max_length=64)
    request_id = serializers.CharField(required=False, allow_blank=True, max_length=64)
    client_time = serializers.CharField(required=False, allow_blank=True, max_length=64)
    client_timestamp = serializers.CharField(required=False, allow_blank=True, max_length=64)


class JobPaymentSerializer(serializers.Serializer):
    """Postponed managed-job payment projection."""

    def to_representation(self, instance):
        if isinstance(instance, dict):
            return instance
        return {"status": "postponed", "detail": "Managed-job payments are postponed for MVP."}


class ManagedJobStkInitiateSerializer(serializers.Serializer):
    phone_number = serializers.CharField(max_length=20)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)


class JobPaymentQuerySerializer(serializers.Serializer):
    checkout_request_id = serializers.CharField(max_length=100)


class JobSettlementSplitSerializer(serializers.Serializer):
    """Postponed managed-job settlement projection."""

    def to_representation(self, instance):
        if isinstance(instance, dict):
            return instance
        return {"status": "postponed", "detail": "Managed-job settlements are postponed for MVP."}

