"""JobShare API views."""
import uuid as _uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.db.models import Q
from django.utils.translation import gettext as _
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.services.client_visibility import (
    client_first_name,
    manager_can_see_client_identity,
)
from accounts.services.roles import (
    ActiveRoleNotHeld,
    get_request_active_role_raw,
    has_role,
    validate_active_role,
)
from api.permissions import manager_verification_block
from api.visibility import CLIENT_ACTOR, OPS_ACTOR, PARTNER_ACTOR, SHOP_ACTOR, resolve_actor
from common.renderers import ForceJSONNegotiationMixin
from api.services.actor_serializer import select_actor_serializer
from pricing.choices import ColorMode, Sides
from jobs.artwork_confirmation import (
    get_artwork_confirmation_payload,
    request_client_artwork_confirmation,
    respond_to_client_artwork_confirmation,
)
from jobs.artwork_workflow import (
    claim_artwork_with_manager,
    get_artwork_workflow_payload,
    manager_accept_artwork_claim,
    manager_approve_artwork,
    manager_decline_artwork_claim,
    manager_mark_holds_artwork,
    manager_request_artwork_changes,
    printer_acknowledge_artwork,
    record_artwork_uploaded,
)
from api.throttling import TrackLookupCodeThrottle, TrackLookupIPThrottle
from jobs.job_codes import job_code, job_from_quote_ref, job_tracking_url
from jobs.timing import stage_timeline, timing_fields
from jobs.action_resolver import resolve_next_step
from jobs.attention import build_attention
from services.pricing.role_projection import (
    ROLE_BUYER,
    ROLE_MANAGER,
    ROLE_PRINTER,
    assert_projection_is_clean,
    project_canonical,
    projection_role_for_actor,
)
from jobs.assignment_services import (
    accept_assignment,
    mark_assignment_finishing,
    mark_assignment_completed,
    mark_assignment_in_production,
    mark_assignment_ready,
    reject_assignment,
    report_assignment_issue,
)
from jobs.file_services import (
    approve_job_proof,
    get_visible_job_files_for_actor,
    shop_safe_filename,
    manager_approve_job_proof,
    manager_reject_job_proof,
    mark_file_print_ready,
    reject_job_proof,
    request_revision,
    sync_managed_job_artwork_requirement,
    upload_artwork_for_managed_job,
    upload_proof_for_managed_job,
)
from jobs.choices import JobFileStatus, JobFileType, ManagedJobStatus
from jobs.handover import HANDOVER_COMPLETE_MESSAGE, HandoverCodeError
from jobs.delivery_services import confirm_managed_job_completed, mark_managed_job_delivered
from jobs.models import JobAssignment, JobFile, ManagedJob
from payments.states import canonical_job_payment_state
from jobs.payment_services import (
    initialize_settlement_for_managed_job,
)
from quotes.choices import CalculatorDraftContext, CalculatorDraftIntent
from quotes.services_workflow import save_calculator_draft
from jobs.serializers import (
    HandoverActionSerializer,
    JobActionSerializer,
    JobAssignmentSerializer,
    JobFileSerializer,
    JobStatusEventSerializer,
    ManagedJobPublicTrackingSerializer,
    ManagedJobSerializer,
    JobPaymentSerializer,
    JobSettlementSplitSerializer,
    PrinterAdvanceSerializer,
)
from jobs.printer_workflow import (
    PrinterWorkflowError,
    advance_printer_job,
    undo_printer_advance,
)


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _first_non_empty(*values):
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _normalize_reorder_finishing_list(*, request_snapshot: dict, quote_item=None) -> list[str]:
    values: list[str] = []
    raw_finishings = request_snapshot.get("finishings")
    if isinstance(raw_finishings, list):
        for entry in raw_finishings:
            if isinstance(entry, dict):
                label = (
                    entry.get("label")
                    or entry.get("name")
                    or entry.get("value")
                    or entry.get("slug")
                )
            else:
                label = entry
            label = str(label or "").strip()
            if label:
                values.append(label)
    lamination = str(request_snapshot.get("lamination") or "").strip()
    if lamination:
        values.append(lamination)
    if quote_item is not None:
        for finishing in quote_item.finishings.select_related("finishing_rate").all():
            rate = getattr(finishing, "finishing_rate", None)
            label = ""
            if rate is not None:
                label = str(getattr(rate, "name", "") or "").strip()
            if label:
                values.append(label)
    unique_values: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        unique_values.append(value)
    return unique_values


def _format_finished_size(*, request_snapshot: dict, quote_item=None) -> str:
    explicit = _first_non_empty(
        request_snapshot.get("finished_size"),
        request_snapshot.get("size"),
        request_snapshot.get("size_label"),
    )
    if explicit is not None:
        return str(explicit).strip()
    if quote_item is None:
        return ""
    width = getattr(quote_item, "chosen_width_mm", None)
    height = getattr(quote_item, "chosen_height_mm", None)
    if width and height:
        return f"{width}x{height}mm"
    return ""


def _build_reorder_draft_payload(*, managed_job: ManagedJob) -> dict:
    quote_request = getattr(managed_job, "source_quote_request", None)
    snapshot_root = _as_dict(getattr(quote_request, "request_snapshot", None))
    request_snapshot = _as_dict(snapshot_root.get("request_snapshot")) or snapshot_root
    quote_item = None
    if quote_request is not None:
        quote_item = (
            quote_request.items.select_related("paper")
            .prefetch_related("finishings__finishing_rate")
            .order_by("id")
            .first()
        )
    if not request_snapshot and quote_item is None:
        raise ValueError("Original job specs unavailable for reorder.")

    product_type = str(
        _first_non_empty(
            request_snapshot.get("product_type"),
            _as_dict(snapshot_root.get("calculator_inputs")).get("product_type"),
        ) or ""
    ).strip()
    quantity = _first_non_empty(
        request_snapshot.get("quantity"),
        _as_dict(snapshot_root.get("calculator_inputs")).get("quantity"),
        getattr(quote_item, "quantity", None),
        1,
    )
    paper_stock = str(_first_non_empty(request_snapshot.get("paper_stock"), "") or "").strip()
    requested_gsm = _first_non_empty(
        request_snapshot.get("requested_gsm"),
        getattr(getattr(quote_item, "paper", None), "gsm", None),
    )
    print_sides = (Sides.from_friendly(
        _first_non_empty(request_snapshot.get("print_sides"), getattr(quote_item, "sides", None), "SIMPLEX")
    ) or "SIMPLEX")
    color_mode = (ColorMode.from_friendly(
        _first_non_empty(request_snapshot.get("color_mode"), getattr(quote_item, "color_mode", None), "COLOR")
    ) or "COLOR")
    lamination = str(_first_non_empty(request_snapshot.get("lamination"), "none") or "none").strip() or "none"
    finished_size = _format_finished_size(request_snapshot=request_snapshot, quote_item=quote_item)
    finishing_list = _normalize_reorder_finishing_list(request_snapshot=request_snapshot, quote_item=quote_item)
    special_instructions = str(
        _first_non_empty(
            request_snapshot.get("special_instructions"),
            request_snapshot.get("custom_brief"),
            getattr(quote_item, "special_instructions", None),
            getattr(quote_request, "notes", None),
            "",
        ) or ""
    ).strip()

    product_label = str(
        _first_non_empty(
            request_snapshot.get("product_label"),
            product_type.replace("_", " ").title() if product_type else "",
        ) or "Print Job"
    ).strip()
    title = f"Reorder {product_label}".strip()
    if len(title) > 255:
        title = title[:255]

    calculator_inputs_snapshot = {
        "product_type": product_type,
        "quantity": int(quantity or 1),
        "finished_size": finished_size,
        "paper_stock": paper_stock,
        "requested_gsm": int(requested_gsm) if requested_gsm not in (None, "") else None,
        "print_sides": print_sides,
        "color_mode": color_mode,
        "lamination": lamination,
        "finishings": finishing_list,
        "custom_brief": special_instructions,
        "special_instructions": special_instructions,
    }
    request_details_snapshot = {
        "title": title,
        "notes": special_instructions,
        "request_snapshot": {
            **calculator_inputs_snapshot,
            "product_label": product_label,
            "size_label": str(request_snapshot.get("size_label") or finished_size or "").strip(),
            "paper_label": str(request_snapshot.get("paper_label") or "").strip(),
            "print_sides_label": str(request_snapshot.get("print_sides_label") or "").strip(),
            "color_mode_label": str(request_snapshot.get("color_mode_label") or "").strip(),
            "lamination_label": str(request_snapshot.get("lamination_label") or "").strip(),
        },
        "reorder_meta": {
            "source_job_id": managed_job.id,
            "specs_copied_from": managed_job.id,
            "finishing_list": finishing_list,
        },
    }
    return {
        "title": title,
        "calculator_inputs_snapshot": calculator_inputs_snapshot,
        "request_details_snapshot": request_details_snapshot,
    }


class PublicJobView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, token):
        return Response({"detail": "Overflow public job links are disabled in this batch."}, status=status.HTTP_410_GONE)


class PublicManagedJobTrackingView(APIView):
    """Law 7.7 public track-job lookup.

    An unguessable capability link (the tracking token) reveals status and
    dates. Looking a job up by its (guessable) job number instead requires the
    email or phone number recorded on the job, so a signed-out stranger cannot
    enumerate jobs. The serialized payload never carries prices or margins.
    """

    permission_classes = [AllowAny]

    def get(self, request, token):
        token = str(token or "").strip()
        managed_job = None
        if token and _looks_like_uuid(token):
            managed_job = self._by_token(token)
        reference_lookup = managed_job is None
        if managed_job is None:
            managed_job = self._by_reference(token)
        if managed_job is None:
            raise Http404
        if reference_lookup and not self._viewer_is_entitled(request, managed_job):
            if not self._contact_matches(request, managed_job):
                return Response(
                    {"detail": _("Enter the email address or phone number on the job to track it.")},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        serializer = ManagedJobPublicTrackingSerializer(managed_job, context={"request": request})
        return Response(serializer.data)

    @staticmethod
    def _queryset():
        return ManagedJob.objects.select_related(
            "broker",
            "broker__profile",
            "client",
            "source_quote",
            "source_quote_request",
        )

    def _by_token(self, token):
        return self._queryset().filter(tracking_token=token).first()

    def _by_reference(self, token):
        # Law 10.1: the buyer's job_code is the source quote reference
        # (QR-...), so the public track link must resolve that identity too,
        # not just the managed reference (MJ-...).
        return _resolve_managed_job_by_code(self._queryset(), token)

    def _viewer_is_entitled(self, request, managed_job):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        actor = resolve_actor(user)
        return _can_access_managed_job(user=user, managed_job=managed_job, actor=actor)

    def _contact_matches(self, request, managed_job) -> bool:
        provided = {
            str(request.query_params.get("email") or "").strip().lower(),
            str(request.query_params.get("phone") or "").strip(),
        }
        provided.discard("")
        if not provided:
            return False
        candidates: set[str] = set()
        quote_request = getattr(managed_job, "source_quote_request", None)
        if quote_request is not None:
            if quote_request.customer_email:
                candidates.add(str(quote_request.customer_email).strip().lower())
            if quote_request.customer_phone:
                candidates.add(str(quote_request.customer_phone).strip())
        client = getattr(managed_job, "client", None)
        if client is not None:
            if getattr(client, "email", None):
                candidates.add(str(client.email).strip().lower())
            profile = getattr(client, "profile", None)
            if profile is not None and getattr(profile, "phone", None):
                candidates.add(str(profile.phone).strip())
        candidates.discard("")
        if provided & candidates:
            return True

        def _digits(value: str) -> str:
            return "".join(character for character in value if character.isdigit())

        # Compare the significant (last 9) digits so "+254733444555" matches
        # the local "0733444555" the buyer is likely to type.
        def _significant(value: str) -> str:
            digits = _digits(value)
            return digits[-9:] if len(digits) >= 9 else ""

        provided_digits = {_significant(item) for item in provided}
        provided_digits.discard("")
        candidate_digits = {_significant(item) for item in candidates}
        candidate_digits.discard("")
        return bool(provided_digits & candidate_digits)


def _significant_phone(value: str) -> str:
    digits = "".join(character for character in str(value or "") if character.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


def _phone_matches(provided: str, candidates) -> bool:
    provided_significant = _significant_phone(provided)
    if not provided_significant:
        return False
    return any(_significant_phone(candidate) == provided_significant for candidate in candidates)


_BUYER_SAFE_OWNER = {
    "printer": "manager",
    "shop": "manager",
    "production": "manager",
    "printshop": "manager",
}
_BUYER_SAFE_NEXT_ACTION = {
    "print the job": "Your manager is running production",
    "deliver or hand off the job": "Your manager is arranging delivery",
}


def _buyer_owner_label(owner):
    key = str(owner or "").strip().lower()
    return _BUYER_SAFE_OWNER.get(key, owner)


def _buyer_next_action(action):
    return _BUYER_SAFE_NEXT_ACTION.get(str(action or "").strip().lower(), action)


def _buyer_safe_stage(stage: dict) -> dict:
    safe = dict(stage)
    safe["owner"] = _buyer_owner_label(safe.get("owner"))
    safe["next_action"] = _buyer_next_action(safe.get("next_action"))
    return safe


# DEPRECATED (Stage 1A): legacy tracking view. The role-aware card endpoint
# (managed-jobs/<pk>/card/) is the single projection going forward.
class JobTrackView(APIView):
    """Law 7.7 / 10.1: the single track page, resolved by job code.

    The code is the job's immutable identity: the quote reference (``QR-...``)
    it was accepted from (law 10.1), falling back to the managed reference. The
    quote reference and the job code both resolve here to the same item.

    - An authenticated viewer entitled to the job (buyer, manager, printer or
      admin) gets the law 7.6 stage timeline projected to their role allowlist.
    - A signed-out (or non-entitled) lookup must supply the phone number on the
      job and then receives the stage timeline (law 11): stages, their
      timestamps and who has the ball, with no shop identity and no money.
    - An unknown code and a missing/wrong phone return the SAME generic error,
      so the endpoint cannot be used to probe which codes exist.
    """

    permission_classes = [AllowAny]
    throttle_classes = [TrackLookupIPThrottle, TrackLookupCodeThrottle]

    _GENERIC_ERROR = _("No job found for that tracking code.")

    def get(self, request, code):
        managed_job = self._resolve(code)
        if managed_job is None:
            return self._generic_error()
        actor = resolve_actor(getattr(request, "user", None))
        user = getattr(request, "user", None)
        entitled = bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and _can_access_managed_job(user=user, managed_job=managed_job, actor=actor)
        )
        if entitled:
            return Response(self._role_payload(managed_job, actor, viewer=user))
        if self._phone_matches_request(request, managed_job):
            return Response(self._signed_out_payload(managed_job))
        return self._generic_error()

    def _generic_error(self):
        return Response({"detail": self._GENERIC_ERROR}, status=status.HTTP_404_NOT_FOUND)

    @staticmethod
    def _queryset():
        return ManagedJob.objects.select_related(
            "broker",
            "broker__profile",
            "client",
            "client__profile",
            "source_quote",
            "source_quote_request",
            "assigned_shop",
        )

    def _resolve(self, code):
        # The managed reference (MJ-...) and the quote reference (QR-...) are
        # both accepted and resolve to the same job (law 10.1).
        return _resolve_managed_job_by_code(self._queryset(), code)

    def _phone_matches_request(self, request, managed_job) -> bool:
        provided = str(request.query_params.get("phone") or "").strip()
        if not provided:
            return False
        candidates: list[str] = []
        quote_request = getattr(managed_job, "source_quote_request", None)
        if quote_request is not None and quote_request.customer_phone:
            candidates.append(str(quote_request.customer_phone))
        client = getattr(managed_job, "client", None)
        profile = getattr(client, "profile", None) if client is not None else None
        if profile is not None and getattr(profile, "phone", None):
            candidates.append(str(profile.phone))
        return _phone_matches(provided, candidates)

    def _role_payload(self, managed_job, actor, viewer=None) -> dict[str, object]:
        role = projection_role_for_actor(actor)
        timing = project_canonical(timing_fields(managed_job), role)
        assert_projection_is_clean(timing, role)
        events = getattr(managed_job, "job_events", None)
        event_list = list(events.all()) if events is not None else []
        timeline = stage_timeline(managed_job, events=event_list)
        if role == ROLE_BUYER:
            # The buyer's contract is with their manager; production-shop
            # ownership is presented as the manager handling the job.
            timing = dict(timing)
            timing["stage_owner"] = _buyer_owner_label(timing.get("stage_owner"))
            timing["next_action"] = _buyer_next_action(timing.get("next_action"))
            timeline = {
                **timeline,
                "stages": [
                    _buyer_safe_stage(stage) for stage in timeline.get("stages") or []
                ],
            }
        # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
        try:
            from jobs.ticket_projection import build_ticket
            ticket = build_ticket(managed_job, viewer_role=role, viewer_user=viewer)
        except Exception:
            ticket = None

        payload: dict[str, object] = {
            "code": job_code(managed_job),
            "title": managed_job.title or "Print job",
            "from_quote_ref": job_from_quote_ref(managed_job),
            "tracking_url": job_tracking_url(managed_job),
            "job_status": getattr(managed_job, "get_status_display", lambda: managed_job.status)(),
            "raw_status": managed_job.status,
            "payment_status": managed_job.payment_status,
            # Law 10.7: canonical state; "awaiting_confirmation" after an STK
            # push, "paid" only after a verified confirmation.
            "payment_state": canonical_job_payment_state(managed_job),
            # DEPRECATED (P10/C04): use ticket.stages (7-stage). Kept for compatibility.
            # Law 7.6: the stage timeline (owner, SLA, time taken/remaining,
            # overdue) carries no money for any role.
            "timeline": timeline,
            # DEPRECATED (P10/C04): use ticket.current_stage_key/progress/owner. Kept for compatibility.
            "timing": timing,
            "ticket": ticket,
        }
        if role in {ROLE_MANAGER, ROLE_PRINTER}:
            payload["assigned_shop_name"] = (
                getattr(managed_job.assigned_shop, "name", "") if managed_job.assigned_shop_id else ""
            )
        if role in {ROLE_BUYER, ROLE_MANAGER, ROLE_PRINTER}:
            payload["next_step"] = resolve_next_step(managed_job, role)
            payload["attention"] = build_attention(managed_job, role, payload["next_step"])
        if role == ROLE_MANAGER:
            client = getattr(managed_job, "client", None)
            # LAW 37-41: track-job manager payload carries first name only
            # until paid into escrow or origin. No phone/email ever here.
            if manager_can_see_client_identity(viewer, client_user=client, job=managed_job):
                payload["client_name"] = (
                    getattr(client, "name", "") or getattr(client, "email", "") or "Client"
                )
            else:
                payload["client_name"] = client_first_name(client)
        return payload

    def _signed_out_payload(self, managed_job) -> dict[str, object]:
        """Law 11: stages, timestamps and who has the ball - nothing else.

        Built from an explicit allowlist rather than from the role projection, so
        the signed-out view cannot pick up shop identity, production cost or the
        manager's margin even if a projection allowlist later grows. Stage owners
        are the role labels (client / printy / printer), never a shop name or id.
        """
        events = getattr(managed_job, "job_events", None)
        event_list = list(events.all()) if events is not None else []
        timeline = stage_timeline(managed_job, events=event_list)
        stages = [
            {
                "key": stage.get("key"),
                "label": stage.get("label"),
                "owner": _buyer_owner_label(stage.get("owner")),
                "next_action": _buyer_next_action(stage.get("next_action")),
                "state": stage.get("state"),
                "started_at": stage.get("started_at"),
                "due_at": stage.get("due_at"),
                "completed_at": stage.get("completed_at"),
                "is_overdue": stage.get("is_overdue"),
            }
            for stage in timeline.get("stages") or []
        ]
        current_key = timeline.get("current_stage")
        current = next((stage for stage in stages if stage["key"] == current_key), None) or {}
        # P10 (C04): one server-computed ticket (7 stages, real/null timestamps).
        try:
            from jobs.ticket_projection import build_ticket
            ticket = build_ticket(managed_job, viewer_role="public")
        except Exception:
            ticket = None

        return {
            "code": job_code(managed_job),
            "job_status": getattr(managed_job, "get_status_display", lambda: managed_job.status)(),
            "raw_status": managed_job.status,
            # DEPRECATED (P10/C04): use ticket.current_stage_key.
            "current_stage": current_key,
            # DEPRECATED (P10/C04): use ticket.stages.
            "current_stage_label": current.get("label"),
            # DEPRECATED (P10/C04): use ticket.owner.
            "who_has_the_ball": _buyer_owner_label(current.get("owner")),
            # DEPRECATED (P10/C04): use ticket.next_action.
            "next_action": _buyer_next_action(current.get("next_action")),
            "due_date": timeline.get("due_date"),
            "is_late": timeline.get("is_late"),
            # DEPRECATED (P10/C04): use ticket.stages (7-stage). Kept for compatibility.
            "stages": stages,
            "dates": {
                "created_at": managed_job.created_at,
                "accepted_at": managed_job.accepted_at,
                "payment_confirmed_at": managed_job.payment_confirmed_at,
                "dispatched_at": getattr(managed_job, "dispatched_at", None),
                "ready_at": managed_job.ready_at,
                "delivered_at": managed_job.delivered_at,
                "completed_at": managed_job.completed_at,
                "due_date": getattr(managed_job, "due_date", None),
            },
            "ticket": ticket,
        }


def _resolve_managed_job_by_code(queryset, code):
    """Law 10.1: one identity for the Job Ticket reference and the job code.

    The managed reference (MJ-...), the canonical ticket reference (JT-...)
    and every preserved legacy QR-... alias all resolve to the same canonical
    job. A ticket with no stored reference falls back to JT-<id>/QR-<id>.
    Shared by the public tracking endpoints so a buyer's
    ``/track/{job_code}`` link never points at a code one endpoint rejects.
    Resolution stays inside the caller's queryset scoping.
    """
    code = str(code or "").strip()
    if not code:
        return None
    by_managed = queryset.filter(managed_reference__iexact=code).order_by("-id").first()
    if by_managed is not None:
        return by_managed
    by_reference = (
        queryset.filter(source_quote_request__request_reference__iexact=code)
        .order_by("-id")
        .first()
    )
    if by_reference is not None:
        return by_reference
    # Job Ticket: canonical JT-... and preserved legacy QR-... aliases resolve
    # through the one ticket resolver to the canonical ManagedJob.
    from jobs.canonical_job import canonical_managed_job_for_request
    from quotes.ticket_references import resolve_job_ticket_request

    ticket_request = resolve_job_ticket_request(code)
    if ticket_request is not None:
        canonical_job = canonical_managed_job_for_request(ticket_request)
        if canonical_job is not None:
            scoped = queryset.filter(pk=canonical_job.pk).first()
            if scoped is not None:
                return scoped
    normalized = code.upper()
    if (normalized.startswith("QR-") or normalized.startswith("JT-")) and normalized[3:].isdigit():
        return (
            queryset.filter(source_quote_request_id=int(normalized[3:]))
            .order_by("-id")
            .first()
        )
    return None


def _looks_like_uuid(value: str) -> bool:
    try:
        _uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _can_access_managed_job(*, user, managed_job: ManagedJob, actor: str) -> bool:
    if actor == OPS_ACTOR:
        return True
    if _is_managed_job_broker(user=user, managed_job=managed_job):
        return True
    if actor == SHOP_ACTOR:
        if managed_job.assigned_shop_id and getattr(managed_job.assigned_shop, "owner_id", None) == user.id:
            return True
        return managed_job.assignments.filter(
            reassigned_from__isnull=True,
            assigned_shop__owner=user,
        ).exists()
    if actor == PARTNER_ACTOR:
        return managed_job.broker_id == user.id
    return managed_job.client_id == user.id or managed_job.created_by_id == user.id


def _is_managed_job_broker(*, user, managed_job: ManagedJob) -> bool:
    return bool(managed_job.broker_id and managed_job.broker_id == getattr(user, "id", None))


def _effective_managed_job_actor(*, user, managed_job: ManagedJob, actor: str) -> str:
    if actor != OPS_ACTOR and _is_managed_job_broker(user=user, managed_job=managed_job):
        return PARTNER_ACTOR
    return actor


def _can_manage_assignment(*, user, assignment: JobAssignment, actor: str) -> bool:
    if actor == OPS_ACTOR:
        return True
    if actor == SHOP_ACTOR:
        if assignment.assigned_shop_id and getattr(assignment.assigned_shop, "owner_id", None) == user.id:
            return True
        return False
    return False


class ManagedJobFileListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        files = get_visible_job_files_for_actor(
            managed_job=managed_job,
            actor=_effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor),
        )
        return Response(JobFileSerializer(files, many=True, context={"request": request}).data)


class ManagedJobArtworkUploadView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        if actor not in {OPS_ACTOR, CLIENT_ACTOR, PARTNER_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"detail": _("An artwork file is required.")}, status=status.HTTP_400_BAD_REQUEST)
        assignment = managed_job.assignments.filter(reassigned_from__isnull=True).first()
        try:
            job_file = upload_artwork_for_managed_job(
                managed_job=managed_job,
                assignment=assignment,
                uploaded_by=request.user,
                file=upload,
                original_filename=getattr(upload, "name", ""),
                notes=request.data.get("note", "") or "Artwork uploaded for production.",
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        record_artwork_uploaded(managed_job=managed_job, actor=request.user)
        return Response(JobFileSerializer(job_file, context={"request": request}).data, status=status.HTTP_201_CREATED)


# DEPRECATED (Stage 1A): legacy managed-job list. New clients use the card
# envelope at managed-jobs/<pk>/card/.
class ManagedJobListView(APIView):
    """Deprecated list scoped by the active role the caller holds."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        raw_active_role = get_request_active_role_raw(request)
        try:
            active_role = validate_active_role(user, raw_active_role)
        except ActiveRoleNotHeld as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)

        queryset = (
            ManagedJob.objects.select_related(
                "assigned_shop",
                "client",
                "broker",
                "created_by",
                "source_quote",
                "source_quote_request",
                "source_quote__quote_request",
            )
            .prefetch_related("job_files", "job_events")
        )
        ordering = ("-operational_priority_level", "-created_at")

        if active_role == "super_admin":
            items = queryset.order_by(*ordering)
        elif active_role == "production":
            items = queryset.filter(
                Q(assigned_shop__owner=user) | Q(broker=user)
            ).distinct().order_by(*ordering)
        elif active_role == "partner":
            items = queryset.filter(broker=user).order_by(*ordering)
        else:  # "client" (buyer)
            items = queryset.filter(client=user).order_by(*ordering)

        rows = []
        for item in items:
            serializer = select_actor_serializer(
                "managed_job",
                user,
                default=ManagedJobSerializer,
                instance=item,
                # Preserve the legacy object-aware projection when no header
                # was sent; an explicit active role always wins.
                active_role=active_role if raw_active_role not in (None, "") else None,
            )
            data = serializer(item, context={"request": request}).data
            code = job_code(item)
            quote_request = getattr(item, "source_quote_request", None)
            if quote_request is None:
                quote_request = getattr(
                    getattr(item, "source_quote", None), "quote_request", None
                )
            data.update(
                {
                    "id": item.id,
                    "code": code,
                    "ticket_reference": code,
                    "quote_request_reference": getattr(
                        quote_request, "request_reference", ""
                    )
                    or "",
                    "managed_reference": item.managed_reference,
                    "job_reference": item.managed_reference,
                    "title": item.title,
                }
            )
            rows.append(data)
        return Response(rows)


class ManagedJobReorderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        actor = resolve_actor(request.user)
        if actor != CLIENT_ACTOR:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("source_quote_request").prefetch_related("source_quote_request__items__finishings__finishing_rate"),
            Q(client=request.user) | Q(created_by=request.user),
            pk=pk,
        )
        if managed_job.status != "completed":
            return Response({"detail": "Can only reorder completed jobs"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            payload = _build_reorder_draft_payload(managed_job=managed_job)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        draft = save_calculator_draft(
            user=request.user,
            source_job=managed_job,
            title=payload["title"],
            calculator_inputs_snapshot=payload["calculator_inputs_snapshot"],
            request_details_snapshot=payload["request_details_snapshot"],
            calculator_context=CalculatorDraftContext.CLIENT_DASHBOARD,
            intent=CalculatorDraftIntent.SAVE_DRAFT,
        )
        return Response(
            {
                "draft_id": draft.id,
                "specs_copied_from": managed_job.id,
            },
            status=status.HTTP_201_CREATED,
        )


class ManagedJobDeliverView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)
        if effective_actor not in {OPS_ACTOR, SHOP_ACTOR, PARTNER_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        serializer = HandoverActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            managed_job = mark_managed_job_delivered(
                managed_job=managed_job,
                actor=request.user,
                note=serializer.validated_data.get("note", ""),
                handover_code=serializer.validated_data.get("handover_code", ""),
            )
        except HandoverCodeError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        data = ManagedJobSerializer(managed_job, context={"request": request}).data
        # Handover contract: the dispatcher gets the code immediately so it can
        # travel with the parcel; the buyer/printer/manager also see it on the
        # job card after dispatch.
        data["handover_code"] = managed_job.handover_code
        return Response(data)


class ManagedJobConfirmCompletionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)
        if effective_actor not in {OPS_ACTOR, CLIENT_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        serializer = HandoverActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            managed_job = confirm_managed_job_completed(
                managed_job=managed_job,
                actor=request.user,
                note=serializer.validated_data.get("note", ""),
                handover_code=serializer.validated_data.get("handover_code", ""),
            )
        except HandoverCodeError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        data = ManagedJobSerializer(managed_job, context={"request": request}).data
        if managed_job.status == ManagedJobStatus.COMPLETED:
            data["message"] = HANDOVER_COMPLETE_MESSAGE
        return Response(data)


class ManagedJobPaymentListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        return Response([])


class ManagedJobSettlementDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        settlement = initialize_settlement_for_managed_job(managed_job=managed_job)
        return Response(JobSettlementSplitSerializer(settlement, context={"request": request}).data)


class JobStatusEventListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        events = managed_job.events.select_related("actor").order_by("-created_at", "-id")[:50]
        return Response(JobStatusEventSerializer(events, many=True).data)


class ManagedJobProofUploadView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        if actor not in {OPS_ACTOR, SHOP_ACTOR, PARTNER_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"detail": _("A proof file is required.")}, status=status.HTTP_400_BAD_REQUEST)
        try:
            job_file = upload_proof_for_managed_job(
                managed_job=managed_job,
                assignment=managed_job.assignments.filter(reassigned_from__isnull=True).first(),
                uploaded_by=request.user,
                file=upload,
                original_filename=getattr(upload, "name", ""),
                notes=request.data.get("note", "") or "Proof uploaded for approval.",
            )
        except ValueError as exc:
            # Audit #9: wrong type, oversize or renamed file.
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(JobFileSerializer(job_file, context={"request": request}).data, status=status.HTTP_201_CREATED)


class ManagerJobProofApprovalView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, job_id):
        if has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=job_id,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)
        if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)

        serializer = JobActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        note = serializer.validated_data.get("note", "")
        action_name = str(request.data.get("action") or "approve").lower()
        proof = managed_job.job_files.filter(
            file_type=JobFileType.PROOF,
            status__in=[
                JobFileStatus.MANAGER_REVIEW,
                JobFileStatus.PROOF_UPLOADED,
            ],
        ).order_by("-created_at", "-id").first()
        if proof is None:
            return Response({"detail": _("No proof is waiting for manager approval.")}, status=status.HTTP_404_NOT_FOUND)
        try:
            if action_name == "approve":
                proof = manager_approve_job_proof(job_file=proof, actor=request.user, notes=note)
            elif action_name == "reject":
                proof = manager_reject_job_proof(job_file=proof, actor=request.user, notes=note)
            else:
                return Response({"detail": _("Unsupported proof approval action.")}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(JobFileSerializer(proof, context={"request": request}).data)


class ManagedJobArtworkConfirmationRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)
        if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        serializer = JobActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            managed_job = request_client_artwork_confirmation(
                managed_job=managed_job,
                actor=request.user,
                note=serializer.validated_data.get("note", ""),
            )
        except ValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"artwork_confirmation": get_artwork_confirmation_payload(managed_job)})


class ManagedJobArtworkConfirmationResponseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        if actor not in {OPS_ACTOR, CLIENT_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        action_name = str(request.data.get("action") or "").lower()
        if action_name not in {"approve", "reject"}:
            return Response({"detail": _("Unsupported artwork confirmation action.")}, status=status.HTTP_400_BAD_REQUEST)
        serializer = JobActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            managed_job = respond_to_client_artwork_confirmation(
                managed_job=managed_job,
                actor=request.user,
                approved=action_name == "approve",
                note=serializer.validated_data.get("note", ""),
            )
        except ValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"artwork_confirmation": get_artwork_confirmation_payload(managed_job)})


class ManagedJobArtworkWorkflowView(APIView):
    """Law 7.2 artwork workflow: buyer claim, manager accept/hold/decline, printer ack."""

    permission_classes = [IsAuthenticated]

    ACTION_CLAIM = "claim"
    ACTION_MANAGER_ACCEPT = "manager_accept"
    ACTION_MANAGER_HOLDS = "manager_holds"
    ACTION_MANAGER_DECLINE = "manager_decline"
    ACTION_MANAGER_APPROVE = "manager_approve"
    ACTION_MANAGER_CHANGES = "manager_request_changes"
    ACTION_PRINTER_ACKNOWLEDGE = "printer_acknowledge"

    def post(self, request, pk):
        action_name = str(request.data.get("action") or "").lower()
        if action_name.startswith("manager_") and has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        managed_job = get_object_or_404(
            ManagedJob.objects.select_related("assigned_shop", "client", "broker", "created_by"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)
        note = str(request.data.get("note") or "")
        reason = str(request.data.get("reason") or "")
        try:
            if action_name == self.ACTION_CLAIM:
                if effective_actor not in {OPS_ACTOR, CLIENT_ACTOR}:
                    return Response({"detail": _("Only the buyer can claim the artwork is with the manager.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = claim_artwork_with_manager(managed_job=managed_job, actor=request.user, note=note)
            elif action_name == self.ACTION_MANAGER_ACCEPT:
                if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
                    return Response({"detail": _("Only the manager can accept the artwork claim.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = manager_accept_artwork_claim(managed_job=managed_job, actor=request.user, note=note)
            elif action_name == self.ACTION_MANAGER_HOLDS:
                if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
                    return Response({"detail": _("Only the manager can mark that they hold the artwork.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = manager_mark_holds_artwork(managed_job=managed_job, actor=request.user, note=note)
            elif action_name == self.ACTION_MANAGER_DECLINE:
                if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
                    return Response({"detail": _("Only the manager can decline the artwork claim.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = manager_decline_artwork_claim(managed_job=managed_job, actor=request.user, reason=reason or note)
            elif action_name == self.ACTION_MANAGER_APPROVE:
                if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
                    return Response({"detail": _("Only the manager can approve the artwork.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = manager_approve_artwork(
                    managed_job=managed_job,
                    actor=request.user,
                    file_id=request.data.get("file_id"),
                    note=note,
                )
            elif action_name == self.ACTION_MANAGER_CHANGES:
                if effective_actor not in {OPS_ACTOR, PARTNER_ACTOR}:
                    return Response({"detail": _("Only the manager can request artwork changes.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = manager_request_artwork_changes(
                    managed_job=managed_job,
                    actor=request.user,
                    reason=reason or note,
                )
            elif action_name == self.ACTION_PRINTER_ACKNOWLEDGE:
                if effective_actor not in {OPS_ACTOR, SHOP_ACTOR}:
                    return Response({"detail": _("Only the printer can acknowledge the artwork.")}, status=status.HTTP_403_FORBIDDEN)
                managed_job = printer_acknowledge_artwork(managed_job=managed_job, actor=request.user, note=note)
            else:
                return Response({"detail": _("Unsupported artwork workflow action.")}, status=status.HTTP_400_BAD_REQUEST)
        except ValidationError as exc:
            return Response({"detail": "; ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"artwork_workflow": get_artwork_workflow_payload(managed_job)})


class JobFileActionView(APIView):
    permission_classes = [IsAuthenticated]
    action_name = ""

    def post(self, request, pk):
        if self.action_name in {"approve", "reject", "revision"} and has_role(request.user, "partner"):
            blocked = manager_verification_block(request.user)
            if blocked is not None:
                return blocked
        job_file = get_object_or_404(
            JobFile.objects.select_related("managed_job__assigned_shop", "managed_job__client", "managed_job__broker", "managed_job__created_by", "assignment"),
            pk=pk,
        )
        managed_job = job_file.managed_job
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)

        serializer = JobActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        note = serializer.validated_data.get("note", "")

        if self.action_name in {"approve", "reject", "revision"} and effective_actor not in {OPS_ACTOR, CLIENT_ACTOR, PARTNER_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        if self.action_name == "print_ready" and effective_actor not in {OPS_ACTOR, SHOP_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)

        try:
            if self.action_name == "approve":
                if effective_actor in {OPS_ACTOR, PARTNER_ACTOR} and job_file.status in {JobFileStatus.MANAGER_REVIEW, JobFileStatus.PROOF_UPLOADED}:
                    job_file = manager_approve_job_proof(job_file=job_file, actor=request.user, notes=note)
                else:
                    job_file = approve_job_proof(job_file=job_file, actor=request.user, notes=note)
            elif self.action_name == "reject":
                if effective_actor in {OPS_ACTOR, PARTNER_ACTOR} and job_file.status in {JobFileStatus.MANAGER_REVIEW, JobFileStatus.PROOF_UPLOADED}:
                    job_file = manager_reject_job_proof(job_file=job_file, actor=request.user, notes=note)
                else:
                    job_file = reject_job_proof(job_file=job_file, actor=request.user, notes=note)
            elif self.action_name == "revision":
                job_file = request_revision(job_file=job_file, actor=request.user, notes=note)
            else:
                job_file = mark_file_print_ready(job_file=job_file, actor=request.user, notes=note)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(JobFileSerializer(job_file, context={"request": request}).data)


class JobFileApproveView(JobFileActionView):
    action_name = "approve"


class JobFileRejectView(JobFileActionView):
    action_name = "reject"


class JobFileRevisionView(JobFileActionView):
    action_name = "revision"


class JobFilePrintReadyView(JobFileActionView):
    action_name = "print_ready"


class ShopAssignmentListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        actor = resolve_actor(request.user)
        if actor not in {OPS_ACTOR, SHOP_ACTOR}:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        queryset = JobAssignment.objects.select_related(
            "managed_job",
            "managed_job__source_quote_request",
            "managed_job__source_quote",
            "managed_job__assigned_shop",
            "assigned_shop",
            "production_order",
        ).prefetch_related(
            "managed_job__job_files",
            "managed_job__job_events",
            "managed_job__assignments",
        ).filter(reassigned_from__isnull=True)
        if actor == SHOP_ACTOR:
            queryset = queryset.filter(assigned_shop__owner=request.user)
        data = JobAssignmentSerializer(queryset.order_by("-operational_priority_level", "-created_at"), many=True, context={"request": request}).data
        from jobs.listing import order_assignments
        from jobs.read_state import JOB as READ_STATE_JOB
        from jobs.read_state import read_fields, read_map

        # Per-user NEW state on the printer's managed job (same fields as the
        # other dashboard lists); the assignment row itself is unchanged.
        read_states = read_map(
            viewer=request.user, item_type=READ_STATE_JOB, item_ids=[row.get("managed_job") for row in data]
        )
        for row in data:
            row.update(read_fields(read_states.get(row.get("managed_job"))))
        return Response(order_assignments(data))


class JobAssignmentActionView(APIView):
    permission_classes = [IsAuthenticated]
    action_name = ""

    def post(self, request, pk):
        assignment = get_object_or_404(
            JobAssignment.objects.select_related("managed_job", "assigned_shop", "production_order"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if not _can_manage_assignment(user=request.user, assignment=assignment, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        serializer = JobActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        note = serializer.validated_data.get("note", "")
        try:
            if self.action_name == "accept":
                assignment = accept_assignment(assignment=assignment, actor=request.user, note=note)
            elif self.action_name == "reject":
                assignment = reject_assignment(assignment=assignment, actor=request.user, note=note)
            elif self.action_name == "in_production":
                assignment = mark_assignment_in_production(assignment=assignment, actor=request.user, note=note)
            elif self.action_name == "finishing":
                assignment = mark_assignment_finishing(assignment=assignment, actor=request.user, note=note)
            elif self.action_name == "ready":
                assignment = mark_assignment_ready(assignment=assignment, actor=request.user, note=note)
            elif self.action_name == "completed":
                assignment = mark_assignment_completed(assignment=assignment, actor=request.user, note=note)
            else:
                assignment = report_assignment_issue(assignment=assignment, actor=request.user, note=note)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        sync_managed_job_artwork_requirement(managed_job=assignment.managed_job)
        return Response(JobAssignmentSerializer(assignment, context={"request": request}).data)


class JobAssignmentAcceptView(JobAssignmentActionView):
    action_name = "accept"


class JobAssignmentRejectView(JobAssignmentActionView):
    action_name = "reject"


class JobAssignmentInProductionView(JobAssignmentActionView):
    action_name = "in_production"


class JobAssignmentFinishingView(JobAssignmentActionView):
    action_name = "finishing"


class JobAssignmentReadyView(JobAssignmentActionView):
    action_name = "ready"


class JobAssignmentCompletedView(JobAssignmentActionView):
    action_name = "completed"


class JobAssignmentIssueView(JobAssignmentActionView):
    action_name = "issue"


class JobAssignmentAdvanceView(APIView):
    """Prompt 4: one tap advances the printer's next stage.

    The body is optional. If the client sends ``expected_stage``, a stale or
    double tap cannot advance twice; a replay of an already-completed stage is
    a no-op. Any client timestamp is ignored in favour of the server clock.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        assignment = get_object_or_404(
            JobAssignment.objects.select_related("managed_job", "assigned_shop"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if actor != SHOP_ACTOR or not _can_manage_assignment(user=request.user, assignment=assignment, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        serializer = PrinterAdvanceSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        client_time = data.get("client_time") or data.get("client_timestamp")
        try:
            assignment, _progress, _applied = advance_printer_job(
                assignment=assignment,
                actor=request.user,
                expected_stage=data.get("expected_stage") or None,
                request_id=data.get("request_id") or None,
                client_timestamp=client_time or None,
            )
        except PrinterWorkflowError as exc:
            return Response(
                {"detail": exc.detail, "code": exc.code},
                status=exc.status_code,
            )
        return Response(JobAssignmentSerializer(assignment, context={"request": request}).data)


class JobAssignmentUndoView(APIView):
    """Prompt 4.5: revert the most recent printer advance within 2 minutes."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        assignment = get_object_or_404(
            JobAssignment.objects.select_related("managed_job", "assigned_shop"),
            pk=pk,
        )
        actor = resolve_actor(request.user)
        if actor != SHOP_ACTOR or not _can_manage_assignment(user=request.user, assignment=assignment, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        try:
            assignment, _progress, _applied = undo_printer_advance(
                assignment=assignment,
                actor=request.user,
            )
        except PrinterWorkflowError as exc:
            return Response(
                {"detail": exc.detail, "code": exc.code},
                status=exc.status_code,
            )
        return Response(JobAssignmentSerializer(assignment, context={"request": request}).data)


class JobFileDownloadView(ForceJSONNegotiationMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        job_file = get_object_or_404(
            JobFile.objects.select_related(
                "managed_job__assigned_shop",
                "managed_job__client",
                "managed_job__broker",
                "managed_job__created_by",
            ),
            pk=pk,
        )
        managed_job = job_file.managed_job
        actor = resolve_actor(request.user)
        if not _can_access_managed_job(user=request.user, managed_job=managed_job, actor=actor):
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        effective_actor = _effective_managed_job_actor(user=request.user, managed_job=managed_job, actor=actor)
        visible_ids = set(
            get_visible_job_files_for_actor(managed_job=managed_job, actor=effective_actor).values_list("id", flat=True)
        )
        if job_file.id not in visible_ids:
            return Response({"detail": _("Not authorized.")}, status=status.HTTP_403_FORBIDDEN)
        if not job_file.file:
            return Response({"detail": _("File is not available for download.")}, status=status.HTTP_404_NOT_FOUND)
        # Shops get a generic filename: the client's original can carry their
        # identity (see shop_safe_filename). Buyers/managers/ops keep it.
        download_name = (
            shop_safe_filename(job_file)
            if effective_actor == SHOP_ACTOR
            else (job_file.original_filename or job_file.file.name.rsplit("/", 1)[-1])
        )
        return FileResponse(
            job_file.file.open("rb"),
            as_attachment=True,
            filename=download_name,
        )
