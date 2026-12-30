# Job Ticket references: canonical JT-... with preserved QR-... aliases.
#
# Safety contract (see docs/job-ticket-architecture.md):
# - Audit production first (read-only queries in the architecture doc);
#   this migration needs explicit approval before it runs anywhere live.
# - Every existing non-blank legacy reference is preserved in
#   JobTicketReferenceAlias BEFORE its row's canonical value is rewritten,
#   so no previously issued reference is ever lost.
# - Canonical JT values derive from the unique row id, so they cannot
#   collide. If two rows somehow hold the same legacy value, the migration
#   halts (atomic rollback) instead of guessing an owner.
# - Idempotent: stored JT-... rows are left alone; re-running is a no-op.
# - Reversible: the reverse restores each row's earliest preserved alias
#   (rows that were blank before get blank again) and drops the alias rows.

from django.db import migrations, models
from django.utils import timezone


def _derived_ticket_reference(request):
    created_at = getattr(request, "created_at", None) or timezone.now()
    return f"JT-{created_at:%Y%m%d}-{int(request.pk):04d}"


def migrate_references_to_job_ticket(apps, schema_editor):
    QuoteRequest = apps.get_model("quotes", "QuoteRequest")
    JobTicketReferenceAlias = apps.get_model("quotes", "JobTicketReferenceAlias")

    collisions = []
    rewrites = []
    for request in QuoteRequest.objects.all().iterator(chunk_size=500):
        stored = str(request.request_reference or "").strip()
        if stored.upper().startswith("JT-"):
            # Already canonical (created after the rename); leave untouched.
            continue
        if stored:
            key = stored.upper()
            owner = JobTicketReferenceAlias.objects.filter(reference_key=key).first()
            if owner is not None and owner.quote_request_id != request.pk:
                collisions.append(
                    {
                        "reference": stored,
                        "alias_owner_ticket_id": owner.quote_request_id,
                        "colliding_ticket_id": request.pk,
                    }
                )
                continue
            JobTicketReferenceAlias.objects.get_or_create(
                reference_key=key,
                defaults={"quote_request_id": request.pk, "reference": stored},
            )
        derived = _derived_ticket_reference(request)
        if stored != derived:
            rewrites.append((request.pk, derived))

    if collisions:
        raise RuntimeError(
            "Job Ticket reference migration halted: legacy references collide "
            "across tickets and no owner can be assumed. Resolve these rows "
            "manually (read-only audit queries in docs/job-ticket-architecture.md), "
            f"then re-run. Collisions: {collisions[:20]!r}"
        )

    if rewrites:
        QuoteRequest.objects.bulk_update(
            [
                QuoteRequest(pk=pk, request_reference=reference)
                for pk, reference in rewrites
            ],
            ["request_reference"],
        )


def restore_legacy_references(apps, schema_editor):
    QuoteRequest = apps.get_model("quotes", "QuoteRequest")
    JobTicketReferenceAlias = apps.get_model("quotes", "JobTicketReferenceAlias")

    for request in QuoteRequest.objects.all().iterator(chunk_size=500):
        alias = (
            JobTicketReferenceAlias.objects.filter(quote_request_id=request.pk)
            .order_by("created_at", "id")
            .first()
        )
        if alias is not None:
            QuoteRequest.objects.filter(pk=request.pk).update(
                request_reference=alias.reference
            )
        elif str(request.request_reference or "").upper().startswith("JT-"):
            QuoteRequest.objects.filter(pk=request.pk).update(request_reference="")
    JobTicketReferenceAlias.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('quotes', '0015_alter_managercalculatorquote_status'),
    ]

    operations = [
        migrations.AlterField(
            model_name='quoterequest',
            name='request_reference',
            field=models.CharField(blank=True, db_index=True, default='', help_text='Canonical Job Ticket reference (JT-...). Former QR-... values are preserved as aliases in JobTicketReferenceAlias and keep resolving to this ticket.', max_length=50, verbose_name='request reference'),
        ),
        migrations.CreateModel(
            name='JobTicketReferenceAlias',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True, help_text='Timestamp when the record was created.', verbose_name='created at')),
                ('updated_at', models.DateTimeField(auto_now=True, help_text='Timestamp when the record was last updated.', verbose_name='updated at')),
                ('reference', models.CharField(help_text='Former public reference (e.g. QR-20260101-0001) preserved as an alias.', max_length=50, verbose_name='alias reference')),
                ('reference_key', models.CharField(help_text='Upper-cased alias reference used for case-insensitive lookup.', max_length=50, unique=True, verbose_name='alias reference key')),
                ('quote_request', models.ForeignKey(help_text='The Job Ticket this former reference still resolves to.', on_delete=models.CASCADE, related_name='reference_aliases', to='quotes.quoterequest', verbose_name='job ticket')),
            ],
            options={
                'verbose_name': 'job ticket reference alias',
                'verbose_name_plural': 'job ticket reference aliases',
                'ordering': ['created_at', 'id'],
                'indexes': [models.Index(fields=['quote_request'], name='jt_alias_request_idx')],
            },
        ),
        migrations.RunPython(
            migrate_references_to_job_ticket,
            restore_legacy_references,
        ),
    ]
