"""One password policy for every place a user chooses a password.

Django's ``AUTH_PASSWORD_VALIDATORS`` (``config/settings.py``) are the single
source of truth:

- at least 8 characters;
- not entirely numeric;
- not one of Django's 20,000 most common passwords;
- not too similar to the account's username, name, or email address.

Password reset and password change already run these validators through
django-allauth's forms. Sign-up, client-invite claims and the demo seed call
the helpers here so every way of setting a password enforces the same rules.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError

# Short summary shown next to password fields. Keep in sync with
# ``config.settings.AUTH_PASSWORD_VALIDATORS`` and the frontend hints.
PASSWORD_POLICY_SUMMARY = (
    "Use at least 8 characters. Do not use a wholly numeric password, a very "
    "common password, or your email address or name."
)


def password_policy_errors(
    password,
    *,
    user=None,
    email: str = "",
    name: str = "",
    first_name: str = "",
    last_name: str = "",
) -> list[str]:
    """Return every policy violation for ``password`` (empty list = valid)."""
    if user is None:
        User = get_user_model()
        user = User(
            email=str(email or "").strip().lower() or None,
            name=str(name or "").strip(),
            first_name=str(first_name or "").strip(),
            last_name=str(last_name or "").strip(),
        )
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        return [str(message) for message in exc.messages]
    return []


def enforce_password_policy(
    password,
    *,
    user=None,
    email: str = "",
    name: str = "",
    first_name: str = "",
    last_name: str = "",
) -> None:
    """Raise ``ValueError`` with the combined policy message when invalid."""
    errors = password_policy_errors(
        password,
        user=user,
        email=email,
        name=name,
        first_name=first_name,
        last_name=last_name,
    )
    if errors:
        raise ValueError(" ".join(errors))
