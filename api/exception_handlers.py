"""
Normalized API error responses for frontend consumption.
Format: { code, message, reason, field_errors, suggestions }
"""
from rest_framework.views import exception_handler
from rest_framework import status


def api_exception_handler(exc, context):
    """Convert DRF and Django exceptions to normalized error format."""
    response = exception_handler(exc, context)
    if response is None:
        return None

    data = response.data
    if response.status_code == 429:
        # Honest cooldowns: say how long, in seconds (the Redis-backed
        # counters know exactly), instead of a bare "too many requests".
        import math

        from rest_framework.exceptions import Throttled

        wait = getattr(exc, "wait", None) if isinstance(exc, Throttled) else None
        wait_seconds = int(math.ceil(wait)) if wait else None
        if wait_seconds:
            message = f"Too many attempts. Please wait {wait_seconds} seconds and try again."
        else:
            message = "Too many attempts. Please wait a moment and try again."
        response.data = {
            "code": "THROTTLED",
            "message": message,
            "reason": "Please wait before trying again.",
            "field_errors": {},
            "suggestions": [],
            "retry_after_seconds": wait_seconds,
        }
        if wait_seconds:
            response["Retry-After"] = str(wait_seconds)
        return response
    if response.status_code == 404:
        # Never leak ORM wording ("No ManagedJob matches the given query.")
        # or any other raw 404 detail to clients: one honest generic message.
        response.data = {
            "code": "NOT_FOUND",
            "message": "This does not exist or is not available to you.",
            "reason": _reason_for_status(404),
            "field_errors": {},
            "suggestions": [],
        }
        return response
    if isinstance(data, dict) and "detail" in data and len(data) == 1:
        # Simple DRF error: {"detail": "..."}
        normalized = {
            "code": _status_to_code(response.status_code),
            "message": str(data["detail"]) if not isinstance(data["detail"], list) else data["detail"][0],
            "reason": _reason_for_status(response.status_code),
            "field_errors": {},
            "suggestions": [],
        }
        response.data = normalized
        return response

    if isinstance(data, dict):
        # DRF validation error: {"field": ["error"], ...}
        field_errors = {}
        for k, v in data.items():
            if isinstance(v, list):
                field_errors[k] = v
            else:
                field_errors[k] = [str(v)]

        # Extract first message as main message
        first_msg = ""
        for vals in field_errors.values():
            if vals:
                first_msg = vals[0]
                break

        app_code = _first_scalar(data.get("code"))
        normalized = {
            "code": app_code or ("VALIDATION_ERROR" if response.status_code == 400 else _status_to_code(response.status_code)),
            "message": first_msg or "Validation failed.",
            "reason": "Please check the fields below.",
            "field_errors": field_errors,
            "suggestions": [],
        }
        email = _first_scalar(data.get("email"))
        if email:
            normalized["email"] = email
        resend_available = _first_scalar(data.get("resend_available"))
        if resend_available is not None:
            normalized["resend_available"] = resend_available in (True, "true", "True", "1", 1)
        if "suggestions" in data:
            normalized["suggestions"] = data["suggestions"]
        if "reason" in data:
            normalized["reason"] = data["reason"]
        response.data = normalized

    return response


def _first_scalar(value):
    if isinstance(value, list):
        return _first_scalar(value[0]) if value else None
    if value in ("", None):
        return None
    return value


def _status_to_code(status_code):
    codes = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        429: "THROTTLED",
        409: "CONFLICT",
        500: "SERVER_ERROR",
    }
    return codes.get(status_code, "ERROR")


def _reason_for_status(status_code):
    reasons = {
        400: "Invalid request.",
        401: "Please sign in to continue.",
        403: "You don't have permission for this action.",
        404: "The requested resource was not found.",
        409: "Conflict with current state.",
        429: "Please wait before trying again.",
        500: "Something went wrong. Please try again.",
    }
    return reasons.get(status_code, "An error occurred.")


