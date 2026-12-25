"""Buyer-visible payment outcomes.

Translates a canonical ``payments.Payment`` (plus its latest STK request) into
one explicit outcome a buyer screen can render verbatim: what happened,
whether money moved *as far as the server knows*, and the next step.

Rules (law 10.7 extended):

* ``money_moved`` is ``True`` only for a provider-confirmed ``paid``.
* ``money_moved`` is ``False`` only where a Daraja failure/cancel callback or
  the absence of any prompt proves no debit for the latest attempt.
* Otherwise it is ``None`` — the server does not know, and the copy must say
  so instead of implying either way (awaiting confirmation, timed out with a
  possible late callback, needs_review where money may have moved).
* ``can_retry`` is ``False`` while a payment is paid, awaiting confirmation,
  or under review, so screens block a second payment in exactly the states
  the server-side initiate guard blocks it.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

OUTCOME_PAID = "paid"
OUTCOME_AWAITING = "awaiting_confirmation"
OUTCOME_NOT_STARTED = "not_started"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_INSUFFICIENT = "insufficient_funds"
OUTCOME_FAILED = "failed"
OUTCOME_TIMED_OUT = "timed_out"
OUTCOME_NEEDS_REVIEW = "needs_review"

# Daraja STK result codes with a safe, mapping-specific buyer message.
_INSUFFICIENT_FUNDS_CODE = "2001"
_CANCELLED_BY_USER_CODE = "1032"


def _kes(value) -> str:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return ""
    if amount == amount.to_integral_value():
        return f"KES {int(amount):,}"
    return f"KES {amount:,.2f}"


def _latest_stk_request(payment):
    requests = getattr(payment, "mpesa_stk_requests", None)
    if requests is None:
        return None
    return requests.order_by("-requested_at", "-id").first()


def _outcome(*, outcome, title, message, money_moved, next_step, can_retry, money_detail=""):
    return {
        "outcome": outcome,
        "title": title,
        "message": message,
        "money_moved": money_moved,
        "money_detail": money_detail,
        "next_step": next_step,
        "can_retry": can_retry,
    }


def payment_outcome(payment, latest_stk=None) -> dict:
    """Derive the buyer-visible outcome for a canonical ``Payment``."""
    from payments.models import Payment

    if latest_stk is None:
        latest_stk = _latest_stk_request(payment)
    status = str(getattr(payment, "status", "") or "").lower()
    expected = _kes(getattr(payment, "expected_amount", None) or getattr(payment, "amount", None))

    if status == Payment.STATUS_PAID:
        return _outcome(
            outcome=OUTCOME_PAID,
            title="Payment confirmed",
            message="M-Pesa has confirmed this payment to Printy.",
            money_moved=True,
            next_step="You're all set. This page will show your order's progress.",
            can_retry=False,
        )

    if status == Payment.STATUS_NEEDS_REVIEW:
        received = _kes(getattr(payment, "received_amount", None))
        if received:
            message = (
                f"We recorded {received} from M-Pesa for this order"
                + (f", but {expected} is due, so" if expected else ", so")
                + " it is not marked paid yet."
            )
        else:
            message = "M-Pesa reported a payment we could not verify against this order, so it is not marked paid yet."
        return _outcome(
            outcome=OUTCOME_NEEDS_REVIEW,
            title="Payment needs checking",
            message=message,
            money_moved=None,
            money_detail=received,
            next_step=(
                "Please don't pay again. Printy is checking this payment and will update this page. "
                "If you need to talk to someone now, message your manager."
            ),
            can_retry=False,
        )

    if status == Payment.STATUS_PROCESSING:
        return _outcome(
            outcome=OUTCOME_AWAITING,
            title="Waiting for M-Pesa confirmation",
            message="We've sent the payment prompt. It only counts once M-Pesa confirms it back to us.",
            money_moved=None,
            next_step="Approve the prompt on your phone. If nothing arrives, tap Check again in a minute.",
            can_retry=False,
        )

    if status == Payment.STATUS_EXPIRED:
        return _outcome(
            outcome=OUTCOME_TIMED_OUT,
            title="Payment prompt timed out",
            message="We never received confirmation for the last prompt, so no payment is recorded.",
            money_moved=None,
            next_step=(
                "If you approved a prompt and money left your account, M-Pesa's confirmation may still "
                "arrive and will be matched to this order automatically — check this page before paying again. "
                "Otherwise, you can retry below."
            ),
            can_retry=True,
        )

    if status == Payment.STATUS_CANCELLED:
        return _outcome(
            outcome=OUTCOME_CANCELLED,
            title="Payment cancelled",
            message="The M-Pesa prompt was cancelled, so no money moved.",
            money_moved=False,
            next_step="You can retry below when you're ready.",
            can_retry=True,
        )

    if status == Payment.STATUS_FAILED:
        code = str(getattr(latest_stk, "response_code", "") or "").strip()
        if code == _INSUFFICIENT_FUNDS_CODE:
            return _outcome(
                outcome=OUTCOME_INSUFFICIENT,
                title="Insufficient funds",
                message="M-Pesa reported insufficient funds on this prompt. No money moved.",
                money_moved=False,
                next_step="Top up your M-Pesa balance or use a different number, then retry below.",
                can_retry=True,
            )
        return _outcome(
            outcome=OUTCOME_FAILED,
            title="Payment didn't go through",
            message="M-Pesa did not complete this payment. No money moved.",
            money_moved=False,
            next_step="You can retry below, or message your manager if it keeps failing.",
            can_retry=True,
        )

    # pending (row exists, no accepted prompt yet) and anything unknown.
    return _outcome(
        outcome=OUTCOME_NOT_STARTED,
        title="Payment not started",
        message="No payment prompt has been sent yet.",
        money_moved=False,
        next_step="Enter your M-Pesa number and tap Pay to send the prompt.",
        can_retry=True,
    )


__all__ = [
    "OUTCOME_PAID",
    "OUTCOME_AWAITING",
    "OUTCOME_NOT_STARTED",
    "OUTCOME_CANCELLED",
    "OUTCOME_INSUFFICIENT",
    "OUTCOME_FAILED",
    "OUTCOME_TIMED_OUT",
    "OUTCOME_NEEDS_REVIEW",
    "payment_outcome",
]
