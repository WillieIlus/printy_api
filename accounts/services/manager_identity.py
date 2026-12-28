"""Public display identity for print managers.

A manager's account email is a login/contact detail, not a safe public label.
Buyer, guest, printer and other outward-facing projections must use the name the
manager published (or a neutral fallback), while internal delivery/notification
code may still use the account email for its own purpose.
"""
from __future__ import annotations

from accounts.models import UserProfile


def public_manager_name(manager, *, fallback: str = "Print Manager") -> str:
    """Return a manager label suitable for an outward-facing response.

    Prefer the manager's public display name, then their account name. Never
    fall back to their email address. System/Printy fallback accounts without a
    name are labelled ``Printy``; unnamed real managers use ``fallback``.
    """
    if manager is None:
        return fallback

    profile = None
    try:
        profile = manager.profile
    except (UserProfile.DoesNotExist, AttributeError):
        profile = None
    public_name = str(getattr(profile, "public_display_name", "") or "").strip()
    if public_name:
        return public_name

    name = str(getattr(manager, "name", "") or "").strip()
    if name:
        return name

    try:
        is_system = bool(getattr(profile, "is_system_account", False))
    except Exception:
        is_system = False
    if is_system:
        return "Printy"
    return fallback


__all__ = ["public_manager_name"]
