"""Project throttles. All IP keys come from the trusted resolver (audit #10b)."""
from rest_framework.throttling import SimpleRateThrottle

from common.throttling import TrustedIdentMixin


class AnalyticsEventThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Conservative per-client throttle for analytics ingestion."""

    scope = "analytics_event"
    rate = "60/min"

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            ident = f"user:{request.user.pk}"
        else:
            ident = f"ip:{self.get_ident(request)}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class GuestQuoteRequestThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Rate-limit anonymous quote request submissions to prevent spam."""

    scope = "guest_quote_request"
    rate = "10/hour"

    def get_cache_key(self, request, view):
        ident = f"ip:{self.get_ident(request)}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class TrackLookupIPThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Law 7.7: rate-limit signed-out tracking lookups per client IP."""

    scope = "track_lookup_ip"

    def get_cache_key(self, request, view):
        ident = f"ip:{self.get_ident(request)}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class TrackLookupCodeThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Law 7.7: rate-limit signed-out tracking lookups per looked-up code."""

    scope = "track_lookup_code"

    def get_cache_key(self, request, view):
        code = ""
        kwargs = getattr(view, "kwargs", None) or {}
        if isinstance(kwargs, dict):
            code = str(kwargs.get("code") or "")
        if not code:
            code = str(request.query_params.get("code") or "")
        ident = f"code:{code.strip().lower()}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class TicketLookupIPThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Job Ticket: rate-limit ticket lookups per client IP.

    The ticket endpoint now also serves signed-out guests (phone-verified),
    so — like the Law 7.7 track lookup — it must not be usable to enumerate
    sequential JT references.
    """

    scope = "ticket_lookup_ip"

    def get_cache_key(self, request, view):
        ident = f"ip:{self.get_ident(request)}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class TicketLookupReferenceThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Job Ticket: rate-limit ticket lookups per looked-up reference."""

    scope = "ticket_lookup_reference"

    def get_cache_key(self, request, view):
        reference = ""
        kwargs = getattr(view, "kwargs", None) or {}
        if isinstance(kwargs, dict):
            reference = str(kwargs.get("reference") or "")
        if not reference:
            reference = str(request.query_params.get("reference") or "")
        ident = f"reference:{reference.strip().lower()}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class _ManageAssignmentThrottle(TrustedIdentMixin, SimpleRateThrottle):
    """Shared user/IP keyed throttle for manager choice endpoints."""

    scope = "manage_switch"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            ident = f"user:{user.pk}"
        else:
            ident = f"ip:{self.get_ident(request)}"
        return self.cache_format % {
            "scope": self.scope,
            "ident": ident,
        }


class ManagerSwitchThrottle(_ManageAssignmentThrottle):
    scope = "manage_switch"


class ChooseForMeThrottle(_ManageAssignmentThrottle):
    scope = "manage_choose_for_me"
