"""One place to read the job specs stored on ``QuoteRequest.request_snapshot``."""
from __future__ import annotations

from typing import Any

# Calculator intake writes ``calculator_inputs``. Manager walk-in requests created
# before that key was added only carry the nested copies.
_SPEC_KEYS = ("calculator_inputs", "request_snapshot", "request_details")


def request_specs(snapshot: Any) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        return {}
    for key in _SPEC_KEYS:
        value = snapshot.get(key)
        if isinstance(value, dict) and (value.get("product_type") or value.get("quantity")):
            return value
    value = snapshot.get("calculator_inputs")
    return value if isinstance(value, dict) else {}


def product_title(snapshot: Any) -> str:
    """A product name suitable for a job title, or an empty string."""
    specs = request_specs(snapshot)
    name = specs.get("product_label") or specs.get("custom_title")
    if name:
        return str(name)
    return str(specs.get("product_type") or "").replace("_", " ").title()
