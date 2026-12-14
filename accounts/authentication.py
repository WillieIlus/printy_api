"""Cookie-aware JWT authentication (P08).

Falls back to the HttpOnly access-token cookie when no Authorization header is
present. This lets browser clients authenticate without JS-readable tokens while
keeping Authorization: Bearer working for non-browser callers.
"""
from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication

from accounts.auth_cookies import csrf_header_valid, get_access_token_from_request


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
            raise PermissionDenied("CSRF check failed. Refresh the page and retry.")
        validated_token = self.get_validated_token(raw_token)
        return self.get_user(validated_token), validated_token
