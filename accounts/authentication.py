"""Cookie-aware JWT authentication (P08).

Falls back to the HttpOnly access-token cookie when no Authorization header is
present. This lets browser clients authenticate without JS-readable tokens while
keeping Authorization: Bearer working for non-browser callers.
"""
from __future__ import annotations

from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication

from accounts.auth_cookies import csrf_header_valid, get_access_token_from_request


class CookieJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        header = self.get_header(request)
        if header is not None:
            return super().authenticate(request)

        raw_token = get_access_token_from_request(request)
        if not raw_token:
            return None
        # Cookie-borne credentials must prove the request came from our own
        # page. Bearer callers are exempt because a cross-site attacker cannot
        # read or set their Authorization header.
        if not csrf_header_valid(request):
            raise PermissionDenied("CSRF check failed. Refresh the page and retry.")
        validated_token = self.get_validated_token(raw_token)
        return self.get_user(validated_token), validated_token
