"""Cookie-session helpers used by the P08 browser contract.

Thin, dependency-light wrappers around ``accounts.auth_cookies`` so the
frontend contract test can assert the exact cookie attributes without
logging in, issuing a JWT, or touching a database.
"""
from __future__ import annotations

from typing import Any

from accounts.auth_cookies import clear_auth_cookies, set_auth_cookies


def set_session(response, tokens: dict[str, Any], remember_me: bool = False):
    set_auth_cookies(
        response,
        access=str(tokens.get("access") or ""),
        refresh=str(tokens.get("refresh") or ""),
        remember_me=remember_me,
    )
    return response


def clear_session(response):
    clear_auth_cookies(response)
    return response
