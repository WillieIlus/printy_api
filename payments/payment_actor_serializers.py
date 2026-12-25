from rest_framework import serializers

from accounts.services.client_visibility import (
    first_name_from_text,
    manager_can_see_client_identity,
)
from payments.outcomes import payment_outcome
from payments.states import payment_state_for_status, payment_state_label


def _money(value):
    return str(value) if value is not None else None


class PaymentClientSerializer(serializers.Serializer):
    def to_representation(self, instance):
        state = payment_state_for_status(instance.status)
        return {
            "id": instance.id,
            "status": instance.status,
            "state": state,
            "state_label": payment_state_label(state),
            "is_paid": instance.status == instance.STATUS_PAID,
            "amount": _money(instance.amount),
            "currency": instance.currency,
            "provider": instance.provider,
            "account_reference": instance.account_reference,
            "mpesa_receipt_number": instance.mpesa_receipt_number if instance.status == instance.STATUS_PAID else None,
            "confirmed_at": instance.confirmed_at,
            # Buyer-visible outcome: what happened, whether money moved as far
            # as the server knows, next step, and whether a retry is allowed.
            "outcome": payment_outcome(instance),
        }


class PaymentBrokerSerializer(serializers.Serializer):
    def to_representation(self, instance):
        payer = getattr(instance, "payer", None)
        # LAW 37-41: payer contact/full name only once paid into escrow, or
        # when the job's broker is the payer's origin manager. This serializer
        # is only selected for the broker/manager actor; the job's broker is
        # that manager, and a PAID payment is itself escrow (law 38).
        job = getattr(instance, "managed_job", None)
        manager = getattr(job, "broker", None) if job is not None else None
        request = self.context.get("request")
        viewer = getattr(request, "user", None)
        if viewer is not None and getattr(viewer, "is_authenticated", False):
            manager = viewer
        # LAW 37-41: default deny; the shared helper decides from escrow state
        # (law 38) or the origin exception (law 39).
        visible = manager_can_see_client_identity(
            manager,
            client_user=payer,
            job=job,
            quote_request=getattr(job, "source_quote_request", None) if job else getattr(getattr(instance, "quote", None), "quote_request", None),
        )
        return {
            **PaymentClientSerializer(instance).data,
            "payer_summary": {
                "id": instance.payer_id,
                "name": (getattr(payer, "name", "") or first_name_from_text(getattr(payer, "first_name", ""))) if payer and visible else (first_name_from_text(getattr(payer, "name", "") or getattr(payer, "first_name", "")) if payer else ""),
                "email": getattr(payer, "email", "") if payer and visible else "",
            },
            "payment_timeline": {
                "created_at": instance.created_at,
                "confirmed_at": instance.confirmed_at,
            },
            "related_split_summary": {
                "quote": instance.quote_id,
                "managed_job": instance.managed_job_id,
            },
            "method": instance.method,
            "checkout_request_id": instance.checkout_request_id,
            "merchant_request_id": instance.merchant_request_id,
        }


class PaymentShopSerializer(serializers.Serializer):
    def to_representation(self, instance):
        return {}


class PaymentAdminSerializer(serializers.Serializer):
    def to_representation(self, instance):
        # Relations serialize as ids: dumping FK objects made the admin
        # payment-detail endpoint 500 (Quote is not JSON serializable).
        data = {}
        for field in instance._meta.fields:
            value = getattr(instance, field.name)
            if getattr(field, "is_relation", False) and value is not None and not isinstance(value, (int, str)):
                value = value.pk
            data[field.name] = value
        return data


PaymentManagerSerializer = PaymentBrokerSerializer
