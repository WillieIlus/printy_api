"""HttpOnly auth-cookie transport for JWT access/refresh tokens (P08).

Tokens are never placed in localStorage and are never readable by JS. The
browser receives HttpOnly cookies from the API and sends them back with
credentialed requests. A separate non-secret hint cookie (NOT a token,
NOT HttpOnly) lets the SPA skip pointless session probes when clearly signed
out; the server remains the source of truth.
"""
from __future__ import annotations

from datetime import timedelta
import secrets
from typing import Any

from django.conf import settings
from django.utils import timezone
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

# Sentinel used in logs/errors only — never log actual token values.
_TOKEN_REDACTED = "[redacted]"


def _cfg(name: str, default: Any = None) -> Any:
    return getattr(settings, name, default)


def access_cookie_name() -> str:
    return str(_cfg("AUTH_COOKIE_ACCESS_NAME", "__Host-printy-access"))


def refresh_cookie_name() -> str:
    return str(_cfg("AUTH_COOKIE_REFRESH_NAME", "__Secure-printy-refresh"))


def hint_cookie_name() -> str:
    return str(_cfg("AUTH_COOKIE_HINT_NAME", "__Secure-printy-session"))


def csrf_cookie_name() -> str:
    return str(_cfg("AUTH_COOKIE_CSRF_NAME", "__Secure-printy-csrf"))


def _common_cookie_kwargs() -> dict[str, Any]:
    # __Host- cookies must be host-only (no Domain attribute). __Secure- cookies
    # are host-only here too, so the same-origin /api proxy and api.printy.ke
    # share a jar without leaking to sibling subdomains.
    return {
        "secure": bool(_cfg("AUTH_COOKIE_SECURE", True)),
        "samesite": str(_cfg("AUTH_COOKIE_SAMESITE", "Lax")),
    }


def _access_max_age(*, remember_me: bool) -> int | None:
    # Access token is short-lived server-side; keep its cookie for the session
    # unless remember_me requests persistence.
    if remember_me:
        return int(_cfg("AUTH_COOKIE_ACCESS_MAX_AGE", 30 * 60))
    return None


def _refresh_max_age(*, remember_me: bool) -> int | None:
    if remember_me:
        return int(_cfg("AUTH_COOKIE_REFRESH_MAX_AGE", 30 * 24 * 60 * 60))
    return None


def hint_value(*, remember_me: bool) -> str:
    # Non-secret marker only (NOT a token). Encodes remember-me preference so
    # refresh can preserve cookie persistence without storing tokens in JS.
    return "persistent" if remember_me else "session"


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def set_csrf_cookie(response, token: str | None = None) -> str:
    """Set the readable CSRF proof cookie and return the token."""
    value = token or new_csrf_token()
    domain = _cfg("AUTH_COOKIE_CSRF_DOMAIN", None) or None
    response.set_cookie(
        csrf_cookie_name(),
        value,
        max_age=int(_cfg("AUTH_COOKIE_REFRESH_MAX_AGE", 30 * 24 * 60 * 60)),
        path=str(_cfg("AUTH_COOKIE_PATH", "/")),
        domain=domain,
        httponly=False,
        **_common_cookie_kwargs(),
    )
    return value


def get_csrf_token_from_request(request) -> str | None:
    value = request.COOKIES.get(csrf_cookie_name())
    return str(value) if value else None


def csrf_header_valid(request) -> bool:
    if str(getattr(request, "method", "")).upper() in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        return True
    cookie = get_csrf_token_from_request(request)
    header = str(request.META.get("HTTP_X_CSRFTOKEN") or "")
    return bool(cookie and header and secrets.compare_digest(cookie, header))


def remember_me_from_request(request) -> bool:
    """Infer remember_me from explicit body field or existing hint cookie."""
    body = getattr(request, "data", None)
    if isinstance(body, dict) and "remember_me" in body:
        return request_remember_me(request)
    return request.COOKIES.get(hint_cookie_name()) == "persistent"


def set_auth_cookies(response, *, access: str, refresh: str, remember_me: bool = False) -> None:
    """Set HttpOnly access/refresh cookies, the hint, and a CSRF proof."""
    common = _common_cookie_kwargs()
    access_age = _access_max_age(remember_me=remember_me)
    refresh_age = _refresh_max_age(remember_me=remember_me)
    response.set_cookie(
        access_cookie_name(),
        access,
        max_age=access_age,
        path=str(_cfg("AUTH_COOKIE_PATH", "/")),
        httponly=True,
        **common,
    )
    response.set_cookie(
        refresh_cookie_name(),
        refresh,
        max_age=refresh_age,
        path=str(_cfg("AUTH_COOKIE_REFRESH_PATH", "/api/auth/")),
        httponly=True,
        **common,
    )
    # Non-secret hint for SPA boot optimization (NOT a token, NOT HttpOnly).
    # It must be readable on the static site's host, so it uses the shared
    # printy.ke domain rather than a host-only __Host- cookie.
    response.set_cookie(
        hint_cookie_name(),
        hint_value(remember_me=remember_me),
        max_age=refresh_age,
        path=str(_cfg("AUTH_COOKIE_PATH", "/")),
        domain=_cfg("AUTH_COOKIE_HINT_DOMAIN", None) or None,
        httponly=False,
        **common,
    )
    set_csrf_cookie(response)


def clear_auth_cookies(response) -> None:
    """Expire auth cookies, the hint and the CSRF proof."""
    common = _common_cookie_kwargs()
    for name, path, httponly in (
        (access_cookie_name(), str(_cfg("AUTH_COOKIE_PATH", "/")), True),
        (refresh_cookie_name(), str(_cfg("AUTH_COOKIE_REFRESH_PATH", "/api/auth/")), True),
        (hint_cookie_name(), str(_cfg("AUTH_COOKIE_PATH", "/")), False),
        (csrf_cookie_name(), str(_cfg("AUTH_COOKIE_PATH", "/")), False),
    ):
        domain = (
            (_cfg("AUTH_COOKIE_CSRF_DOMAIN", None) or None) if name == csrf_cookie_name()
            else (_cfg("AUTH_COOKIE_HINT_DOMAIN", None) or None) if name == hint_cookie_name()
            else None
        )
        response.delete_cookie(name, path=path, domain=domain, samesite=common["samesite"])
        # Also set an expired cookie for hosts that ignore delete_cookie edge cases.
        response.set_cookie(
            name,
            "",
            max_age=0,
            expires="Thu, 01 Jan 1970 00:00:00 GMT",
            path=path,
            domain=domain,
            httponly=httponly,
            **common,
        )


def get_access_token_from_request(request) -> str | None:
    value = request.COOKIES.get(access_cookie_name())
    if value:
        return str(value)
    return None


def get_refresh_token_from_request(request) -> str | None:
    value = request.COOKIES.get(refresh_cookie_name())
    if value:
        return str(value)
    # Body fallback is intentionally NOT used by default; callers may opt in.
    return None


def request_remember_me(request) -> bool:
    body = getattr(request, "data", None)
    if isinstance(body, dict):
        raw = body.get("remember_me")
    else:
        raw = None
    if isinstance(raw, str):
        return raw.lower() in ("1", "true", "yes", "on")
    return bool(raw)


def token_pair_for_user(user) -> dict[str, Any]:
    refresh = RefreshToken.for_user(user)
    return {"access": str(refresh.access_token), "refresh": str(refresh), "user": user}


def _blacklist_token(refresh: RefreshToken) -> None:
    try:
        refresh.blacklist()
    except AttributeError:
        # Blacklist app not configured; nothing to revoke.
        pass
    except Exception:
        # Best-effort blacklist; do not leak token details.
        pass


def blacklist_refresh_token(raw: str | None) -> bool:
    """Blacklist a refresh token if possible. Returns True when blacklisted."""
    if not raw:
        return False
    try:
        token = RefreshToken(raw)
    except Exception:
        return False
    try:
        token.blacklist()
        return True
    except Exception:
        return False


def _is_blacklisted_error(exc: TokenError) -> bool:
    # simplejwt uses "blacklisted" in the detail; be tolerant of wording.
    text = " ".join(str(arg) for arg in getattr(exc, "args", [])).lower()
    return "blacklist" in text


def _rotation_marker_key(jti: str) -> str:
    return f"p08:rotated:{jti}"


def _mark_rotation_blacklist(jti: str, window_seconds: int) -> None:
    if not jti or window_seconds <= 0:
        return
    try:
        from django.core.cache import cache

        cache.set(_rotation_marker_key(jti), "1", timeout=window_seconds)
    except Exception:
        pass


def _has_rotation_marker(jti: str) -> bool:
    if not jti:
        return False
    try:
        from django.core.cache import cache

        return cache.get(_rotation_marker_key(jti)) == "1"
    except Exception:
        return False


def _recently_blacklisted(raw: str, window_seconds: int) -> bool:
    """True when this token was blacklisted by a recent refresh rotation.

    Only rotation-blacklisted tokens are eligible for the short reuse window.
    Explicit logout/revocation does not qualify, so logged-out tokens cannot be
    reused.
    """
    if window_seconds <= 0:
        return False
    try:
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
        from rest_framework_simplejwt.settings import api_settings as jwt_settings
        from rest_framework_simplejwt.state import token_backend
    except Exception:
        return False
    try:
        payload = token_backend.decode(raw, verify=True)
        jti = str(payload.get(jwt_settings.JTI_CLAIM) or "")
        if not jti:
            return False
        outstanding = OutstandingToken.objects.filter(jti=jti).first()
        if outstanding is None:
            return False
        blacklisted = BlacklistedToken.objects.filter(token=outstanding).first()
        if blacklisted is None:
            return False
        if blacklisted.blacklisted_at < timezone.now() - timedelta(seconds=window_seconds):
            return False

        # Primary signal: marker set by our rotation path.
        if _has_rotation_marker(jti):
            return True

        # Fallback for cache-miss / cross-process cache: allow only when it looks
        # like a single-token rotation (exactly one token blacklisted for this
        # user in the window AND a successor created around the same moment).
        # Bulk revocation (e.g. account security / password reset) blacklists
        # multiple tokens and must NOT be reusable.
        window_start = blacklisted.blacklisted_at - timedelta(seconds=5)
        window_end = blacklisted.blacklisted_at + timedelta(seconds=5)
        recent_blacklist_count = BlacklistedToken.objects.filter(
            token__user_id=outstanding.user_id,
            blacklisted_at__gte=window_start,
            blacklisted_at__lte=window_end,
        ).count()
        if recent_blacklist_count != 1:
            return False
        has_successor = OutstandingToken.objects.filter(
            user_id=outstanding.user_id,
            created_at__gte=window_start,
            created_at__lte=window_end,
        ).exclude(pk=outstanding.pk).exists()
        return has_successor
    except Exception:
        return False


def _user_from_refresh_raw(raw: str):
    """Resolve the user for a refresh token payload without trusting blacklist state.

    This is used only for the short reuse-window race recovery. The token's
    signature and expiry are still verified; we only bypass the blacklist check
    (which we have already confirmed is recent).
    """
    try:
        from rest_framework_simplejwt.settings import api_settings as jwt_settings
        from rest_framework_simplejwt.state import token_backend

        # decode() verifies signature + expiry + standard claims.
        payload = token_backend.decode(raw, verify=True)
        if payload.get(jwt_settings.TOKEN_TYPE_CLAIM) != "refresh":
            return None
        user_id = payload.get(jwt_settings.USER_ID_CLAIM)
        if user_id is None:
            return None
        from django.contrib.auth import get_user_model

        User = get_user_model()
        return User.objects.filter(pk=user_id, is_active=True).first()
    except Exception:
        return None


def rotate_refresh_token(raw: str) -> tuple[dict[str, str] | None, str | None]:
    """Rotate a refresh token, tolerating a recent-blacklist race.

    Returns ({"access","refresh"}, None) on success, or (None, error_code).
    error_code is 'missing' | 'expired' | 'invalid' | 'blacklisted'.
    """
    if not raw:
        return None, "missing"
    window = int(_cfg("AUTH_COOKIE_REFRESH_REUSE_WINDOW_SECONDS", 30))

    # First attempt: normal rotation.
    try:
        token = RefreshToken(raw)
    except TokenError as exc:
        if _is_blacklisted_error(exc) and _recently_blacklisted(raw, window):
            user = _user_from_refresh_raw(raw)
            if user is not None:
                # Race loser: old token was rotated very recently by another tab/request.
                # Issue a fresh pair for the same verified user.
                return token_pair_for_user(user), None
            return None, "blacklisted"
        # Distinguish expired vs invalid for caller messaging.
        msg = " ".join(str(a) for a in getattr(exc, "args", [])).lower()
        if "expired" in msg:
            return None, "expired"
        if "blacklist" in msg:
            return None, "blacklisted"
        return None, "invalid"
    except Exception:
        return None, "invalid"

    # Normal path: token is valid (not blacklisted). Rotate.
    user_id = token.get(getattr(settings, "SIMPLE_JWT", {}).get("USER_ID_CLAIM", "user_id"))
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.filter(pk=user_id, is_active=True).first() if user_id is not None else None
    if user is None:
        return None, "invalid"

    # Blacklist the presented token (rotation). simplejwt's blacklist() marks it.
    if bool(_cfg("SIMPLE_JWT", {}).get("BLACKLIST_AFTER_ROTATION", False)):
        jti = str(token.get(getattr(settings, "SIMPLE_JWT", {}).get("JTI_CLAIM", "jti")) or "")
        _mark_rotation_blacklist(jti, int(_cfg("AUTH_COOKIE_REFRESH_REUSE_WINDOW_SECONDS", 30)))
        _blacklist_token(token)

    return token_pair_for_user(user), None
