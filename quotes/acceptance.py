from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.services.roles import is_broker
from payments.services import create_payment_for_quote
from pricing.services.platform_fee_policy import ensure_quote_financial_split
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteVersionOutcome
from quotes.snapshots import mark_quote_outcome


def _can_accept(quote: Quote, user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return True
    quote_request = quote.quote_request
    if quote_request.created_by_id == user.id and not is_broker(user):
        return True
    if quote_request.on_behalf_of_id == user.id:
        return True
    return False


@transaction.atomic
def accept_quote_for_payment(*, quote: Quote, accepted_by, payer_phone: str = "", authorized: bool = False):
    """Accept a quote and create its custody payment.

    ``authorized=True`` is the capability path: the caller is not a signed-in
    account but has already proved possession of the single-job client link and
    verified the phone on it with an OTP (clients.views.ClientLinkPaymentView).
    LAW 10 requires exactly that - a client pays a sent quote without an account -
    so the account check is skipped only when the caller passes this flag.
    """
    quote = Quote.objects.select_for_update().select_related("quote_request").get(pk=quote.pk)
    if quote.client_quote_status == "superseded":
        raise ValidationError("This offer was replaced by a newer revision. Refresh and review the latest offer.")
    if getattr(quote, "client_quote_status", "") == "voided":
        raise ValidationError(
            "This quote was withdrawn because the job moved to another manager."
        )
    if not authorized and not _can_accept(quote, accepted_by):
        raise ValidationError("You cannot accept this quote.")
    if quote.is_expired:
        raise ValidationError("This quote has expired.")
    if quote.status not in {
        QuoteOfferStatus.SENT,
        QuoteOfferStatus.REVISED,
        QuoteOfferStatus.MODIFIED,
        QuoteOfferStatus.ACCEPTED,
    }:
        raise ValidationError("Only sent or revised quotes can be accepted.")
    ensure_quote_financial_split(quote=quote)

    quote_request = quote.quote_request
    # The phone used to pay is the phone on the job: signed-out tracking
    # (law 11) matches the job code + this phone. Persist it when the request
    # has no customer phone yet.
    if payer_phone and not str(quote_request.customer_phone or "").strip():
        quote_request.customer_phone = str(payer_phone).strip()
        quote_request.save(update_fields=["customer_phone", "updated_at"])
    if quote_request.status in {
        QuoteStatus.REJECTED,
        QuoteStatus.CANCELLED,
        QuoteStatus.EXPIRED,
        QuoteStatus.CLOSED,
    } and quote.status != QuoteOfferStatus.ACCEPTED:
        raise ValidationError("This request can no longer be accepted.")
    if quote_request.price_updated:
        raise ValidationError(
            "The price for this quote was updated. Please review and acknowledge "
            "the new price before payment can start."
        )
    # Audit #8: a revised due date needs the same acknowledgement (law 6.5)
    # before the buyer commits money against it.
    if quote_request.date_updated:
        raise ValidationError(
            "The due date for this quote was updated. Please review and acknowledge "
            "the new date before payment can start."
        )

    now = timezone.now()
    if quote.status != QuoteOfferStatus.ACCEPTED:
        quote.status = QuoteOfferStatus.ACCEPTED
        quote.accepted_at = now
        quote.rejected_at = None
        quote.rejection_reason = ""
        quote.rejection_message = ""
        quote.save(
            update_fields=[
                "status",
                "accepted_at",
                "rejected_at",
                "rejection_reason",
                "rejection_message",
                "updated_at",
            ]
        )

    if quote_request.status != QuoteStatus.CLOSED:
        quote_request.status = QuoteStatus.CLOSED
        quote_request.save(update_fields=["status", "updated_at"])

    Quote.objects.filter(quote_request=quote_request).exclude(pk=quote.pk).exclude(
        status=QuoteOfferStatus.PENDING,
    ).update(
        status=QuoteOfferStatus.REJECTED,
        rejected_at=now,
        rejection_reason="Superseded by accepted quote",
        rejection_message="Another quote was accepted.",
        updated_at=now,
    )

    # Law 3.4/4: the accepted version and terms are preserved, and every other
    # offered version is closed as lost so the outcome is never lost.
    mark_quote_outcome(
        quote_request=quote_request,
        outcome=QuoteVersionOutcome.ACCEPTED,
        quote=quote,
        create_if_missing=True,
        user=accepted_by,
        reason="quote accepted",
    )
    for other in (
        Quote.objects.filter(quote_request=quote_request)
        .exclude(pk=quote.pk)
        .exclude(status=QuoteOfferStatus.PENDING)
    ):
        mark_quote_outcome(
            quote_request=quote_request,
            outcome=QuoteVersionOutcome.LOST,
            quote=other,
            user=accepted_by,
            reason="superseded by accepted quote",
        )
    from jobs.timing_services import set_due_date_at_acceptance

    due = set_due_date_at_acceptance(quote=quote, actor=accepted_by)
    # Price and date lock together at acceptance (prompt 6 item 6).
    quote.pricing_locked_at = quote.pricing_locked_at or now
    quote.save(update_fields=["pricing_locked_at", "updated_at"])
    quote_request.due_date = due
    quote_request.save(update_fields=["due_date", "updated_at"])

    payment = create_payment_for_quote(quote=quote, payer=accepted_by, payer_phone=payer_phone)
    from notifications.fanout import emit_event, resolve_actions

    emit_event(
        "quote_accepted",
        quote_request=quote_request,
        actor=accepted_by,
        extra={"quote_id": quote.id, "cycle": f"accepted:{quote.id}:{quote.accepted_at or now}"},
    )
    resolve_actions(
        quote,
        ["review_quote", "confirm_price", "confirm_date", "pay_quote"],
        user=accepted_by,
    )
    return quote, payment


def accept_quote(*, quote: Quote, accepted_by, payer_phone: str = "") -> Quote:
    quote, _payment = accept_quote_for_payment(
        quote=quote,
        accepted_by=accepted_by,
        payer_phone=payer_phone,
    )
    return quote
