"""Cookie-aware JWT authentication (P08).

Falls back to the HttpOnly access-token cookie when no Authorization header is
present. This lets browser clients authenticate without JS-readable tokens while
keeping Authorization: Bearer working for non-browser callers.
"""
from __future__ import annotations

import logging
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

from django.conf import settings
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication

from accounts.auth_cookies import csrf_header_valid, get_access_token_from_request

SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")


def _trusted_origin(request) -> bool:
    """Allow a same-site static client that cannot read the API-host cookie.

    The API and the static site are different hosts on the same registrable
    domain. A browser still sends Origin/Referer; checking it against Django's
    CSRF_TRUSTED_ORIGINS gives the same protection as the double-submit cookie
    without requiring JavaScript to read an HttpOnly-adjacent host cookie.
    """
    trusted = {str(item).rstrip("/") for item in getattr(settings, "CSRF_TRUSTED_ORIGINS", []) or []}
    for value in (request.META.get("HTTP_ORIGIN"), request.META.get("HTTP_REFERER")):
        if not value:
            continue
        parsed = urlparse(str(value))
        if parsed.scheme and parsed.netloc and f"{parsed.scheme}://{parsed.netloc}" in trusted:
            return True
    return False


class CookieJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        header = self.get_header(request)
        if header is not None:
            return super().authenticate(request)

        raw_token = get_access_token_from_request(request)
        if not raw_token:
            return None
        # Cookie-borne credentials must prove the request came from our own
        # page. Accept either the readable CSRF proof or a trusted Origin.
        if not csrf_header_valid(request) and not _trusted_origin(request):
            # Reason-coded diagnostic (no token values): a lone 403 in the
            # access log must be explainable after the fact.
            logger.warning(
                "auth_csrf_denied auth=cookie_jwt path=%s method=%s origin_present=%s",
                request.path, request.method, bool(request.META.get("HTTP_ORIGIN")),
            )
            raise PermissionDenied("CSRF check failed. Refresh the page and retry.")
        validated_token = self.get_validated_token(raw_token)
        return self.get_user(validated_token), validated_token


class PrintySessionAuthentication(SessionAuthentication):
    """Django-session fallback enforcing Printy's CSRF policy, not Django's.

    Stock DRF ``SessionAuthentication`` re-validates the ``X-CSRFToken``
    header with Django's masked-token rules (a 32-char secret in the
    ``csrftoken`` cookie, 32/64-char tokens). The SPA instead sends our
    readable double-submit proof (``__Secure-printy-csrf``, 43 chars), so any
    write carrying a Django ``sessionid`` cookie — e.g. after visiting a
    Django HTML page on the API host — died with "CSRF token from the
    'X-Csrftoken' HTTP header has incorrect length", including public POSTs
    (calculator preview, manager recommendations).

    Session-carrying writes therefore use the same rule as cookie-JWT auth
    above: valid double-submit proof OR a trusted Origin/Referer. As a final
    fallback, Django's own CSRF check still accepts a genuine
    ``csrftoken``-cookie token, keeping Django-form clients (the DRF
    browsable API) working — our 43-char proof is accepted before that check
    runs, so its format rules never see it.
    """

    def enforce_csrf(self, request):
        if request.method in SAFE_METHODS:
            return
        if csrf_header_valid(request) or _trusted_origin(request):
            return
        # Django-form fallback (mirrors DRF's stock enforce_csrf).
        from django.middleware.csrf import CsrfViewMiddleware

        def dummy_get_response(_request):  # pragma: no cover
            return None

        check = CsrfViewMiddleware(dummy_get_response)
        check.process_request(request)
        reason = check.process_view(request, None, (), {})
        if reason:
            logger.warning(
                "auth_csrf_denied auth=session path=%s method=%s origin_present=%s reason=%s",
                request.path, request.method, bool(request.META.get("HTTP_ORIGIN")), reason,
            )
            raise PermissionDenied("CSRF check failed. Refresh the page and retry.")
