"""Backfill manager-authored replies which were stored with the SHOP role."""

from django.db import migrations


def backfill_manager_replies(apps, schema_editor):
    QuoteRequestMessage = apps.get_model("quotes", "QuoteRequestMessage")
    QuoteRequest = apps.get_model("quotes", "QuoteRequest")
    managed = QuoteRequest.objects.filter(
        assigned_manager_id__isnull=False
    ) | QuoteRequest.objects.filter(created_by_manager_id__isnull=False)
    for quote_request in managed.distinct().iterator():
        manager_ids = sorted(
            {
                quote_request.assigned_manager_id,
                quote_request.created_by_manager_id,
            }
            - {None}
        )
        if not manager_ids:
            continue
        QuoteRequestMessage.objects.filter(
            quote_request_id=quote_request.id,
            sender_role="shop",
            sender_id__in=manager_ids,
        ).update(sender_role="manager")


class Migration(migrations.Migration):
    dependencies = [("quotes", "0016_job_ticket_references")]
    operations = [
        migrations.RunPython(
            backfill_manager_replies,
            migrations.RunPython.noop,
        )
    ]
