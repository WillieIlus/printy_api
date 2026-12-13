"""Small P08/P22 response middleware.

The SPA reads a non-secret CSRF proof from a readable cookie and sends it back
in ``X-CSRFToken`` for unsafe requests. Every response therefore carries the
proof, including anonymous 401s from ``/auth/me/`` and public quote pages, so a
first write never has to guess or retry blindly.
"""
from __future__ import annotations

from accounts.auth_cookies import (
    csrf_cookie_name,
    get_csrf_token_from_request,
    set_csrf_cookie,
)


class EnsureCsrfCookieMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            if not get_csrf_token_from_request(request) and response.status_code < 500:
                set_csrf_cookie(response)
        except Exception:  # pragma: no cover - never break a response
            pass
        return response
