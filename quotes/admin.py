from django.contrib import admin
from django.shortcuts import render
from django.urls import path
from django.utils.html import format_html

from .models import (
    CalculatorDraft,
    ManagerAssignmentDelivery,
    PriceTransaction,
    ProductionOption,
    QuoteFinancialSplit,
    QuoteItem,
    QuoteItemFinishing,
    QuoteRequest,
    QuoteRequestAttachment,
    QuoteShareLink,
    Quote,
    QuoteAttachment,
    QuoteVersion,
)
from .services import (
    calculate_quote_item,
    get_quote_item_calculation_description,
    get_quote_item_missing_fields,
)


def _price_diagnostic(item):
    """Show missing fields or calculation when price is 0."""
    if not item.pk:
        return ""
    unit_price, line_total = calculate_quote_item(item, force=True)
    if line_total and line_total > 0:
        return format_html(
            "<strong>OK</strong> — unit: {}, total: {}",
            unit_price,
            line_total,
        )
    missing = get_quote_item_missing_fields(item)
    if missing:
        parts = ["<strong>Fill to get price:</strong><ul>"]
        for model_label, field_name in missing:
            parts.append(f"<li><code>{model_label}.{field_name}</code></li>")
        parts.append("</ul>")
        return format_html("".join(parts))
    return ""


def _calculation_help(item):
    """Show calculation formula for this item."""
    if not item.pk:
        return "Save the item first to see calculation."
    desc = get_quote_item_calculation_description(item)
    return format_html("<pre style='font-size:11px;'>{}</pre>", desc)


class QuoteItemInline(admin.TabularInline):
    model = QuoteItem
    extra = 0
    fields = [
        "product",
        "quantity",
        "pricing_mode",
        "paper",
        "chosen_width_mm",
        "chosen_height_mm",
        "sides",
        "color_mode",
        "machine",
        "special_instructions",
        "unit_price",
        "line_total",
        "price_diagnostic",
        "calculation_help",
    ]
    readonly_fields = ["unit_price", "line_total", "price_diagnostic", "calculation_help"]

    def price_diagnostic(self, obj):
        return _price_diagnostic(obj)

    price_diagnostic.short_description = "Price status (missing fields)"

    def calculation_help(self, obj):
        return _calculation_help(obj)

    calculation_help.short_description = "Calculation formula"


class QuoteItemFinishingInline(admin.TabularInline):
    model = QuoteItemFinishing
    extra = 0
    fields = ["finishing_rate", "apply_to_sides", "coverage_qty", "price_override"]


class QuoteRequestAttachmentInline(admin.TabularInline):
    model = QuoteRequestAttachment
    extra = 0
    fields = ["file", "name"]


@admin.register(QuoteRequest)
class QuoteRequestAdmin(admin.ModelAdmin):
    list_display = ["id", "shop", "assigned_manager", "created_by", "customer_name", "utm_source", "utm_medium", "utm_campaign", "status", "delivery_preference", "created_at"]
    list_filter = ["shop", "assigned_manager", "status", "delivery_preference", "utm_source", "utm_medium", "utm_campaign"]
    search_fields = ["customer_name", "customer_email", "request_reference", "utm_source", "utm_medium", "utm_campaign", "first_visit_referrer"]
    inlines = [QuoteItemInline, QuoteRequestAttachmentInline]
    readonly_fields = ["utm_source", "utm_medium", "utm_campaign", "first_visit_referrer"]
    fieldsets = (
        (None, {"fields": ("shop", "assigned_manager", "created_by", "customer_name", "customer_email", "customer_phone", "status", "notes")}),
        ("Delivery", {"fields": ("delivery_preference", "delivery_address")}),
        (
            "Traffic source",
            {
                "classes": ("collapse",),
                "description": "First-touch attribution captured when the quote request was created. Blank means unknown.",
                "fields": ("utm_source", "utm_medium", "utm_campaign", "first_visit_referrer"),
            },
        ),
    )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "source-stats/",
                self.admin_site.admin_view(self.traffic_source_stats_view),
                name="quotes_quoterequest_traffic_source_stats",
            )
        ]
        return custom_urls + urls

    def traffic_source_stats_view(self, request):
        """Quote requests and paid jobs per traffic source (utm trio)."""
        from quotes.traffic_source import traffic_source_stats

        context = {
            **self.admin_site.each_context(request),
            "title": "Traffic source stats",
            "opts": self.model._meta,
            "stats": traffic_source_stats(),
        }
        return render(request, "admin/quotes/quoterequest/traffic_source_stats.html", context)

    def save_formset(self, request, form, formset, change):
        """Save inline items, then recalculate unit_price/line_total for each."""
        super().save_formset(request, form, formset, change)
        if formset.model == QuoteItem and form.instance.pk:
            # Recalculate all items (force=True to always recalc in admin)
            for item in form.instance.items.prefetch_related(
                "paper", "machine", "finishings__finishing_rate", "product"
            ):
                unit_price, line_total = calculate_quote_item(item, force=True)
                QuoteItem.objects.filter(pk=item.pk).update(
                    unit_price=unit_price, line_total=line_total
                )


@admin.register(ManagerAssignmentDelivery)
class ManagerAssignmentDeliveryAdmin(admin.ModelAdmin):
    """Read-only delivery log for manager assignment alerts (law 44)."""

    list_display = ["id", "quote_request", "manager", "channel", "status", "provider", "recipient", "created_at"]
    list_filter = ["channel", "status", "provider", "created_at"]
    search_fields = ["quote_request__request_reference", "manager__email", "recipient", "provider_message_id"]
    readonly_fields = [field.name for field in ManagerAssignmentDelivery._meta.fields]
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(QuoteItem)
class QuoteItemAdmin(admin.ModelAdmin):
    list_display = ["id", "quote_request", "product", "quantity", "unit_price", "line_total"]
    list_filter = ["quote_request__shop"]
    inlines = [QuoteItemFinishingInline]
    readonly_fields = ["price_diagnostic", "calculation_help"]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "quote_request",
                    "product",
                    "quantity",
                    "pricing_mode",
                    "special_instructions",
                )
            },
        ),
        (
            "SHEET mode (paper products)",
            {
                "fields": ("paper", "machine", "sides", "color_mode"),
                "description": "Paper.selling_price + PrintingRate (machine+sheet_size+color_mode). "
                "Imposition: copies per sheet from catalog.Imposition.",
            },
        ),
        (
            "Booklet",
            {
                "fields": ("input_pages", "normalized_pages", "binding_type"),
                "description": "Booklet-specific fields. Leave blank for flat jobs.",
                "classes": ["collapse"],
            },
        ),
        (
            "Calculated",
            {
                "fields": ("unit_price", "line_total", "price_diagnostic", "calculation_help"),
                "description": "Auto-calculated on save. If 0, see 'Price status' for missing fields.",
            },
        ),
    )

    def price_diagnostic(self, obj):
        return _price_diagnostic(obj)

    price_diagnostic.short_description = "Price status (missing fields)"

    def calculation_help(self, obj):
        return _calculation_help(obj)

    calculation_help.short_description = "Calculation formula"

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        unit_price, line_total = calculate_quote_item(obj, force=True)
        obj.unit_price = unit_price
        obj.line_total = line_total
        obj.save(update_fields=["unit_price", "line_total"])


@admin.register(CalculatorDraft)
class CalculatorDraftAdmin(admin.ModelAdmin):
    list_display = ["id", "draft_reference", "user", "calculator_context", "intent", "status", "created_at"]
    list_filter = ["calculator_context", "intent", "status", "created_at"]
    search_fields = ["draft_reference", "title", "user__email"]
    readonly_fields = ["draft_reference", "created_at", "updated_at"]


class QuoteAttachmentInline(admin.TabularInline):
    model = QuoteAttachment
    extra = 0
    fields = ["file", "name"]


@admin.register(Quote)
class QuoteAdmin(admin.ModelAdmin):
    list_display = ["id", "quote_request", "shop", "status", "total", "turnaround_hours", "turnaround_days", "turnaround_label", "revision_number", "sent_at", "created_at"]
    list_filter = ["shop", "status"]
    search_fields = ["quote_reference", "quote_request__customer_name", "quote_request__customer_email"]
    readonly_fields = ["created_at", "updated_at"]
    inlines = [QuoteAttachmentInline]


@admin.register(ProductionOption)
class ProductionOptionAdmin(admin.ModelAdmin):
    list_display = ["quote_request", "shop", "production_cost", "status", "score", "created_by", "created_at"]
    list_filter = ["status", "created_at"]
    search_fields = ["quote_request__customer_name", "shop__name"]
    autocomplete_fields = ["quote_request", "shop", "created_by"]


@admin.register(QuoteFinancialSplit)
class QuoteFinancialSplitAdmin(admin.ModelAdmin):
    list_display = [
        "quote",
        "production_cost",
        "manager_markup",
        "production_fee_component",
        "markup_fee_component",
        "printy_fee",
        "fee_waived",
        "shop_payout",
        "manager_payout",
        "client_total",
        "applied_policy_version",
        "locked",
        "calculated_at",
    ]
    readonly_fields = [
        "quote",
        "policy_used",
        "production_option",
        "production_cost",
        "manager_markup",
        "production_fee_component",
        "markup_fee_component",
        "broker_client_price",
        "gross_margin",
        "printer_side_fee",
        "broker_margin_fee",
        "printy_fee",
        "fee_waived",
        "shop_payout",
        "manager_payout",
        "broker_payout",
        "client_total",
        "currency",
        "pricing_tier",
        "applied_policy_version",
        "locked",
        "max_allowed_client_price",
        "applied_markup_multiple",
        "calculated_at",
    ]
    autocomplete_fields = ["quote", "policy_used", "production_option"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(QuoteVersion)
class QuoteVersionAdmin(admin.ModelAdmin):
    """Read-only: law 10.2 history must never be edited or deleted."""

    list_display = [
        "id",
        "quote_request",
        "version_number",
        "outcome",
        "printer",
        "printer_quoted_price",
        "manager_margin",
        "fees",
        "buyer_price",
        "due_date",
        "created_at",
    ]
    list_filter = ["outcome", "printer"]
    search_fields = ["quote_request__request_reference", "spec_fingerprint"]
    readonly_fields = [
        "quote_request",
        "quote",
        "version_number",
        "total",
        "per_piece",
        "snapshot",
        "reason",
        "printer",
        "printer_quoted_price",
        "manager_margin",
        "fees",
        "buyer_price",
        "due_date",
        "outcome",
        "spec_fingerprint",
        "pricing_rule_version",
        "created_by",
        "created_at",
        "updated_at",
    ]
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PriceTransaction)
class PriceTransactionAdmin(admin.ModelAdmin):
    """Read-only: verified transactions are append-only (law 10.2(b))."""

    list_display = [
        "id",
        "payment",
        "quote_request",
        "printer",
        "price_paid",
        "currency",
        "confirmed_payment_at",
        "created_at",
    ]
    list_filter = ["currency", "printer", "confirmed_payment_at"]
    search_fields = ["provider_reference", "payment__account_reference", "spec_fingerprint"]
    readonly_fields = [field.name for field in PriceTransaction._meta.fields]
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(QuoteShareLink)
class QuoteShareLinkAdmin(admin.ModelAdmin):
    list_display = ["id", "quote", "token", "created_by", "created_at", "expires_at"]
    list_filter = ["created_at"]
    readonly_fields = ["token", "created_at"]
    search_fields = ["token"]
