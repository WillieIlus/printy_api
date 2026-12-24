"""Cheap polling changes feed for in-app notification updates (1.3).

GET /api/me/changes/?since=<cursor>
  cursor = highest Notification id the client has seen (0/missing = start).
  Returns {cursor, unread_count, attention_total, changed: [...]} where
  changed is de-duplicated by object and capped at 100 items.

ETag / If-None-Match returns 304 when the user's notification cursor and unread
count have not changed. The 304 path uses only the (user, id) index plus a
cheap unread count; attention_total is computed only for a 200 response.
"""
from __future__ import annotations

from django.http import HttpResponse
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from accounts.presence import touch
from accounts.services.roles import (
    ActiveRoleNotHeld,
    get_request_active_role_raw,
    validate_active_role,
)
from api.attention_views import attention_counts_for_user
from common.throttling import TrustedIdentMixin
from notifications.models import Notification

_CHANGES_CAP = 100
_SCAN_LIMIT = 500


class ChangesPollThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Per-user throttle sized for 15-20s polling from several open tabs."""

    scope = "me_changes"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            ident = f"user:{user.pk}"
        else:
            ident = f"ip:{self.get_ident(request)}"
        return self.cache_format % {"scope": self.scope, "ident": ident}


def _parse_since(raw) -> int:
    try:
        value = int(str(raw if raw is not None else "0").strip() or "0")
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    candidates = [part.strip() for part in str(header).split(",")]
    for candidate in candidates:
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
            candidate = candidate[1:-1]
        if candidate == etag:
            return True
    return False


class MeChangesView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ChangesPollThrottle]

    def get(self, request):
        try:
            active_role = validate_active_role(
                request.user, get_request_active_role_raw(request)
            )
        except ActiveRoleNotHeld as exc:
            return Response({"detail": str(exc)}, status=403)

        user = request.user
        touch(user)
        since = _parse_since(request.query_params.get("since"))
        base = Notification.objects.filter(user=user)
        latest_id = (
            base.order_by("-id").values_list("id", flat=True).first() or 0
        )
        unread_count = base.filter(read_at__isnull=True).count()
        etag = f"changes-{latest_id}-{unread_count}"

        inm = request.headers.get("If-None-Match") or request.META.get(
            "HTTP_IF_NONE_MATCH"
        )
        if _etag_matches(inm, etag):
            response = HttpResponse(status=304)
            response["ETag"] = f'"{etag}"'
            response["Cache-Control"] = "private, no-cache"
            return response

        rows = list(
            base.filter(id__gt=since).order_by("-id").only(
                "id",
                "object_type",
                "object_id",
                "managed_job_id",
                "quote_request_id",
                "template_key",
                "notification_type",
                "created_at",
            )[:_SCAN_LIMIT]
        )
        changed: list[dict] = []
        seen: set[tuple[str, int]] = set()
        for row in rows:
            object_type = str(row.object_type or "")
            if not object_type:
                if row.managed_job_id:
                    object_type = "managed_job"
                elif row.quote_request_id:
                    object_type = "quote_request"
            object_id = row.object_id
            if object_id is None:
                object_id = row.managed_job_id or row.quote_request_id
            if not object_type or object_id is None:
                continue
            key = (object_type, int(object_id))
            if key in seen:
                continue
            seen.add(key)
            managed_job_id = row.managed_job_id
            if managed_job_id is None and object_type == "managed_job":
                managed_job_id = object_id
            quote_request_id = row.quote_request_id
            if quote_request_id is None and object_type == "quote_request":
                quote_request_id = object_id
            event = str(row.template_key or row.notification_type or "")
            changed.append(
                {
                    "object_type": object_type,
                    "object_id": int(object_id),
                    "managed_job_id": managed_job_id,
                    "quote_request_id": quote_request_id,
                    "event": event,
                    "notification_id": row.id,
                }
            )
            if len(changed) >= _CHANGES_CAP:
                break

        counts = attention_counts_for_user(user, active_role)
        if counts is None:
            return Response({"detail": "Unsupported role."}, status=403)
        payload = {
            "cursor": max(since, int(latest_id)),
            "unread_count": int(unread_count),
            "attention_total": int(counts["total"]),
            "changed": changed,
        }
        response = Response(payload)
        response["ETag"] = f'"{etag}"'
        response["Cache-Control"] = "private, no-cache"
        return response


__all__ = ["MeChangesView", "ChangesPollThrottle"]
