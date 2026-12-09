from rest_framework import serializers

from accounts.services.client_visibility import (
    client_user_for_quote_request,
    first_name_from_text,
    manager_can_see_client_identity,
    scrub_client_pii,
)
from api.visibility import project_request_snapshot_for_client


def _first_item(instance):
    try:
        return instance.items.order_by("id").first()
    except Exception:
        return None


def _item_specs(item):
    if item is None:
        return {}
    return {
        "title": item.title,
        "quantity": item.quantity,
        "spec_text": item.spec_text,
        "paper": item.paper_id,
        "size": f"{item.chosen_width_mm}x{item.chosen_height_mm}mm"
        if item.chosen_width_mm and item.chosen_height_mm
        else "",
    }


class QuoteRequestClientSerializer(serializers.Serializer):
    def to_representation(self, instance):
        item = _first_item(instance)
        public_snapshot = project_request_snapshot_for_client(instance.request_snapshot)
        return {
            "id": instance.id,
            "status": instance.status,
            "product": getattr(item, "product_id", None),
            "quantity": getattr(item, "quantity", None),
            "specs": _item_specs(item),
            "uploaded_file": None,
            "public_draft_snapshot": public_snapshot,
            "created_at": instance.created_at,
            "updated_at": instance.updated_at,
            "current_quote_summary": None,
            "price_updated": bool(getattr(instance, "price_updated", False)),
            "price_updated_old_total": (
                str(old_total) if (old_total := getattr(instance, "price_updated_old_total", None)) is not None else None
            ),
            "price_updated_new_total": (
                str(new_total) if (new_total := getattr(instance, "price_updated_new_total", None)) is not None else None
            ),
        }


class QuoteRequestBrokerSerializer(serializers.Serializer):
    def _viewer_manager(self, instance):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            return user
        # No request context: this serializer is only ever selected for the
        # broker/manager actor, so fall back to the request's own manager.
        return (
            getattr(instance, "assigned_manager", None)
            or getattr(instance, "created_by_manager", None)
        )

    def to_representation(self, instance):
        data = QuoteRequestClientSerializer(instance).data
        # LAW 37-41: first name only until escrow (law 38) or this manager is
        # the client's origin (law 39).
        visible = manager_can_see_client_identity(
            self._viewer_manager(instance),
            client_user=client_user_for_quote_request(instance),
            quote_request=instance,
        )
        data.update(
            {
                "internal_sourcing_snapshot": scrub_client_pii(
                    instance.request_snapshot or {}, visible=visible
                ),
                "production_options": [
                    option.id for option in instance.production_options.all()
                ],
                "client": {
                    "id": instance.on_behalf_of_id or instance.created_by_id,
                    "name": instance.customer_name if visible else first_name_from_text(instance.customer_name),
                    "email": instance.customer_email if visible else "",
                    "phone": instance.customer_phone if visible else "",
                },
                "internal_notes": instance.notes,
            }
        )
        return data


class QuoteRequestShopSerializer(serializers.Serializer):
    def to_representation(self, instance):
        item = _first_item(instance)
        return {
            "id": instance.id,
            "product": getattr(item, "product_id", None),
            "quantity": getattr(item, "quantity", None),
            "specs": _item_specs(item),
            "uploaded_file": None,
            "deadline": None,
        }


class QuoteRequestAdminSerializer(serializers.Serializer):
    def to_representation(self, instance):
        return {field.name: getattr(instance, field.name) for field in instance._meta.fields}
