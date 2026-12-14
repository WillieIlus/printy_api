"""Renderer/negotiation helpers for file download endpoints."""
from __future__ import annotations

from rest_framework.renderers import JSONRenderer


class ForceJSONNegotiationMixin:
    """Always negotiate JSON for DRF error responses, ignoring Accept.

    A browser opening a download URL sends ``Accept: text/html``. With only
    JSONRenderer configured DRF would reject that with 406 before the view even
    runs, including for successful FileResponse downloads. This mixin pins the
    negotiated renderer to JSON so the view runs, files stream as FileResponse,
    and 401/403/404/410 errors are plain JSON — never the browsable HTML page.
    """

    renderer_classes = [JSONRenderer]

    def perform_content_negotiation(self, request, force=False):
        return JSONRenderer(), "application/json"


class ForceJSONNegotiationForActionsMixin:
    """Force JSON negotiation for selected viewset actions only."""

    json_only_actions: frozenset[str] = frozenset()

    def perform_content_negotiation(self, request, force=False):
        if getattr(self, "action", None) in self.json_only_actions:
            return JSONRenderer(), "application/json"
        return super().perform_content_negotiation(request, force=force)
