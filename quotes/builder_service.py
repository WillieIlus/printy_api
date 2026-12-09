"""Quote builder helpers for shop-scoped client draft actions."""

from accounts.services.roles import is_broker
from django.db import transaction
from django.utils import timezone

from notifications.models import Notification
from notifications.services import notify
from quotes.choices import QuoteStatus
from quotes.models import QuoteItem, QuoteItemAttachment, QuoteItemFinishing, QuoteRequest, QuoteRequestMessage
from quotes.traffic_source import TRAFFIC_SOURCE_FIELDS, merge_traffic_sources, traffic_source_kwargs


def _build_reference(prefix: str, instance_id: int) -> str:
    return f"{prefix}-{timezone.now():%Y%m%d}-{int(instance_id):04d}"


def _clone_quote_item_to_request(*, source_item: QuoteItem, quote_request: QuoteRequest) -> QuoteItem:
    # Copy only fields QuoteItem still has (e.g. ``material`` was removed);
    # this legacy path referenced several since-deleted fields.
    _item_fields = {field.name for field in QuoteItem._meta.get_fields() if field.concrete}
    _clone_candidates = {
        name: getattr(source_item, name, None)
        for name in (
            "item_type",
            "title",
            "spec_text",
            "has_artwork",
            "product",
            "quantity",
            "pricing_mode",
            "paper",
            "material",
            "chosen_width_mm",
            "chosen_height_mm",
            "sides",
            "color_mode",
            "machine",
            "special_instructions",
            "unit_price",
            "line_total",
            "pricing_snapshot",
            "pricing_locked_at",
            "item_spec_snapshot",
            "needs_review",
        )
        if name in _item_fields
    }
    cloned_item = QuoteItem.objects.create(
        quote_request=quote_request,
        quote=None,
        **_clone_candidates,
    )
    QuoteItemFinishing.objects.bulk_create(
        [
            QuoteItemFinishing(
                quote_item=cloned_item,
                finishing_rate=finishing.finishing_rate,
                coverage_qty=finishing.coverage_qty,
                price_override=finishing.price_override,
                apply_to_sides=finishing.apply_to_sides,
                selected_side=finishing.selected_side,
            )
            for finishing in source_item.finishings.select_related("finishing_rate").all()
        ]
    )
    QuoteItemAttachment.objects.bulk_create(
        [
            QuoteItemAttachment(
                quote_item=cloned_item,
                file=attachment.file,
                name=attachment.name,
            )
            for attachment in source_item.attachments.all()
            if attachment.file
        ]
    )
    return cloned_item


def send_quote_request_item_to_shop(*, draft: QuoteRequest, item: QuoteItem, user, traffic_source: dict | None = None) -> QuoteRequest:
    if draft.created_by_id != user.id:
        raise ValueError("You do not own this quote draft.")
    if draft.status != QuoteStatus.DRAFT:
        raise ValueError("Only draft quote requests can send individual items.")
    if item.quote_request_id != draft.id:
        raise ValueError("This item does not belong to the selected draft.")
    if is_broker(user) and draft.on_behalf_of_id is None:
        raise ValueError("client_id is required for partner quote requests.")

    with transaction.atomic():
        # Legacy draft fields (customer_inquiry/customer/delivery_location/
        # calculator_draft_file) no longer exist on QuoteRequest; only pass
        # kwargs for fields the model still has so this path can run at all.
        _existing_fields = {field.name for field in QuoteRequest._meta.get_fields()}
        _legacy_kwargs = {
            name: getattr(draft, name)
            for name in ("customer_inquiry", "customer", "delivery_location", "calculator_draft_file")
            if name in _existing_fields
        }
        single_request = QuoteRequest.objects.create(
            shop=draft.shop,
            created_by=user,
            on_behalf_of=draft.on_behalf_of,
            customer_name=draft.customer_name,
            customer_email=draft.customer_email,
            customer_phone=draft.customer_phone,
            status=QuoteStatus.SUBMITTED,
            notes=draft.notes,
            delivery_address=draft.delivery_address,
            delivery_preference=draft.delivery_preference,
            source_draft=draft.source_draft,
            **_legacy_kwargs,
            # Traffic source inherits the draft request's first-touch attribution.
            **traffic_source_kwargs(
                merge_traffic_sources(
                    {field: getattr(draft, field, "") for field in TRAFFIC_SOURCE_FIELDS},
                    traffic_source,
                )
            ),
            request_snapshot={
                "source": "single_item_submit",
                "source_draft_id": draft.id,
                "source_item_id": item.id,
            },
        )
        single_request.request_reference = _build_reference("QR", single_request.id)
        single_request.save(update_fields=["request_reference", "updated_at"])
        _clone_quote_item_to_request(source_item=item, quote_request=single_request)
        QuoteRequestMessage.objects.create(
            quote_request=single_request,
            sender=user,
            sender_role="client",
            message_kind="status",
            body="Request submitted to the shop.",
            metadata={
                "status": QuoteStatus.SUBMITTED,
                "source": "single_item_submit",
                "source_draft_id": draft.id,
                "source_item_id": item.id,
            },
        )
        if draft.shop.owner_id and draft.shop.owner_id != user.id:
            notify(
                recipient=draft.shop.owner,
                notification_type=Notification.QUOTE_REQUEST_SUBMITTED,
                message=f"New quote request #{single_request.id} from a client",
                object_type="quote_request",
                object_id=single_request.id,
                actor=user,
            )
        item.delete()
        draft.save(update_fields=["updated_at"])
        return single_request
