from django.contrib import admin
from django.forms.models import BaseInlineFormSet
from django.shortcuts import render
from django.urls import path
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from core.templatetags.printy_admin import badge_tone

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


def _status_badge(value, label=None):
    if value in (None, ""):
        return "—"
    return format_html(
        '<span class="pi-badge pi-badge-{}">{}</span>',
        badge_tone(value),
        label or value,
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
        return mark_safe("".join(parts))
    return ""


def _calculation_help(item):
    """Show calculation formula for this item."""
    if not item.pk:
        return "Save the item first to see calculation."
    desc = get_quote_item_calculation_description(item)
    return format_html("<pre class='pi-formula'>{}</pre>", desc)


class QuoteItemFinishingInline(admin.TabularInline):
    model = QuoteItemFinishing
    extra = 0
    fields = ["finishing_rate", "apply_to_sides", "coverage_qty", "price_override"]


class QuoteItemInlineFormSet(BaseInlineFormSet):
    """Item formset that also validates the nested finishing formsets.

    Finishing formsets are attached by QuoteRequestAdmin._create_formsets and
    rendered inside each item card by the nested inline template.
    """

    def is_valid(self):
        valid = super().is_valid()
        nested_pairs = getattr(self, "_nested_formsets", None)
        if (
            not nested_pairs
            or not self.is_bound
            or not getattr(self, "printy_nested_can_change", False)
        ):
            return valid
        nested_valid = True
        for form, nested_formset in nested_pairs:
            if nested_formset is None or not nested_formset.is_bound:
                continue
            cleaned = getattr(form, "cleaned_data", None) or {}
            if self.can_delete and cleaned.get("DELETE"):
                continue
            if not nested_formset.is_valid():
                nested_valid = False
        if not nested_valid:
            message = "Please correct the errors in the finishing details below."
            existing = [str(error) for error in (self._non_form_errors or [])]
            if message not in existing:
                self._non_form_errors.append(message)
            return False
        return valid


class QuoteItemInline(admin.TabularInline):
    model = QuoteItem
    formset = QuoteItemInlineFormSet
    template = "admin/quotes/quoterequest/quoteitem_inline.html"
    extra = 0
    verbose_name_plural = "Quote items"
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


class QuoteRequestAttachmentInline(admin.TabularInline):
    model = QuoteRequestAttachment
    extra = 0
    fields = ["file", "name"]
    verbose_name_plural = "Request attachments"


@admin.register(QuoteRequest)
class QuoteRequestAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "shop",
        "assigned_manager",
        "created_by",
        "customer_name",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "status_badge",
        "delivery_preference",
        "created_at",
    ]
    list_filter = ["shop", "assigned_manager", "status", "delivery_preference", "utm_source", "utm_medium", "utm_campaign"]
    search_fields = ["customer_name", "customer_email", "request_reference", "utm_source", "utm_medium", "utm_campaign", "first_visit_referrer"]
    list_select_related = ["shop", "assigned_manager", "created_by"]
    inlines = [QuoteItemInline, QuoteRequestAttachmentInline]
    readonly_fields = ["utm_source", "utm_medium", "utm_campaign", "first_visit_referrer"]
    fieldsets = (
        (
            "Customer and request",
            {
                "fields": (
                    ("shop", "assigned_manager"),
                    ("created_by", "customer_name"),
                    ("customer_email", "customer_phone"),
                    ("status", "delivery_preference"),
                    "notes",
                )
            },
        ),
        ("Delivery", {"fields": ("delivery_address",)}),
        (
            "Traffic source",
            {
                "classes": ("collapse",),
                "description": "First-touch attribution captured when the quote request was created. Blank means unknown.",
                "fields": (("utm_source", "utm_medium"), ("utm_campaign", "first_visit_referrer")),
            },
        ),
    )

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        return _status_badge(obj.status, obj.get_status_display())

    def _nested_finishing_inline(self):
        if not hasattr(self, "_nested_finishing_inline_instance"):
            self._nested_finishing_inline_instance = QuoteItemFinishingInline(
                QuoteItem, self.admin_site
            )
        return self._nested_finishing_inline_instance

    def _build_nested_finishing_formset(self, request, instance, prefix, *, bound):
        inline = self._nested_finishing_inline()
        formset_class = inline.get_formset(request, None)
        kwargs = {"instance": instance, "prefix": prefix}
        if bound:
            kwargs["data"] = request.POST
            kwargs["files"] = request.FILES
        return formset_class(**kwargs)

    def _create_formsets(self, request, obj, change):
        formsets, inline_instances = super()._create_formsets(request, obj, change)
        nested_inline = self._nested_finishing_inline()
        can_change = nested_inline.has_change_permission(request, None)
        can_add = nested_inline.has_add_permission(request, None)
        can_delete = nested_inline.has_delete_permission(request, None)
        for formset, inline in zip(formsets, inline_instances):
            if formset.model is not QuoteItem:
                continue
            formset.printy_nested_can_change = can_change
            formset.printy_nested_can_add = can_add
            formset.printy_nested_can_delete = can_delete
            nested_pairs = []
            try:
                item_forms = list(formset.forms)
            except Exception:
                item_forms = []
            for form in item_forms:
                prefix = f"{form.prefix}-finishings"
                bound = request.method == "POST" and f"{prefix}-TOTAL_FORMS" in request.POST
                try:
                    nested_formset = self._build_nested_finishing_formset(
                        request, form.instance, prefix, bound=bound
                    )
                except Exception:
                    nested_formset = None
                nested_pairs.append((form, nested_formset))
            formset._nested_formsets = nested_pairs
        return formsets, inline_instances

    def get_inline_formsets(self, request, formsets, inline_instances, obj=None):
        inline_formsets = super().get_inline_formsets(request, formsets, inline_instances, obj)
        nested_inline = self._nested_finishing_inline()
        can_change = nested_inline.has_change_permission(request, None)
        can_add = nested_inline.has_add_permission(request, None)
        can_delete = nested_inline.has_delete_permission(request, None)
        for inline_formset, formset in zip(inline_formsets, formsets):
            if formset.model is not QuoteItem:
                continue
            mapping = {
                form.prefix: nested_formset
                for form, nested_formset in getattr(formset, "_nested_formsets", [])
            }
            ordered = []
            for form in list(formset.initial_forms) + list(formset.extra_forms):
                ordered.append(mapping.get(form.prefix))
            empty_prefix = f"{formset.prefix}-__prefix__-finishings"
            try:
                empty_nested = self._build_nested_finishing_formset(
                    request, QuoteItem(), empty_prefix, bound=False
                )
            except Exception:
                empty_nested = None
            ordered.append(empty_nested)
            inline_formset.printy_nested_formsets = ordered
            inline_formset.printy_nested_can_change = can_change
            inline_formset.printy_nested_can_add = can_add
            inline_formset.printy_nested_can_delete = can_delete
        return inline_formsets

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
        """Save inline items and nested finishings, then recalculate prices."""
        if formset.model != QuoteItem:
            super().save_formset(request, form, formset, change)
            return

        nested_pairs = list(getattr(formset, "_nested_formsets", []))
        super().save_formset(request, form, formset, change)

        can_change = getattr(formset, "printy_nested_can_change", False)
        if can_change and nested_pairs:
            for item_form, nested_formset in nested_pairs:
                if nested_formset is None or not nested_formset.is_bound:
                    continue
                cleaned = getattr(item_form, "cleaned_data", None) or {}
                if formset.can_delete and cleaned.get("DELETE"):
                    continue
                if nested_formset.instance.pk is None:
                    continue
                if not nested_formset.is_valid():
                    continue
                nested_formset.instance = item_form.instance
                nested_formset.save()

        if form.instance.pk:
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
    search_fields = ["quote_request__request_reference", "quote_request__customer_name", "product__name"]
    list_select_related = ["quote_request", "quote", "product"]
    inlines = [QuoteItemFinishingInline]
    readonly_fields = ["price_diagnostic", "calculation_help"]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    ("quote_request", "quote"),
                    ("item_type", "product"),
                    ("title", "quantity"),
                    "spec_text",
                    ("pricing_mode", "special_instructions"),
                )
            },
        ),
        (
            "SHEET mode (paper products)",
            {
                "fields": (
                    ("paper", "machine"),
                    ("sides", "color_mode"),
                ),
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
    list_select_related = ["user"]


class QuoteAttachmentInline(admin.TabularInline):
    model = QuoteAttachment
    extra = 0
    fields = ["file", "name"]
    verbose_name_plural = "Quote attachments"


@admin.register(Quote)
class QuoteAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "quote_request",
        "shop",
        "status_badge",
        "total",
        "turnaround_hours",
        "turnaround_days",
        "turnaround_label",
        "revision_number",
        "sent_at",
        "created_at",
    ]
    list_filter = ["shop", "status"]
    search_fields = ["quote_reference", "quote_request__customer_name", "quote_request__customer_email"]
    list_select_related = ["quote_request", "shop"]
    readonly_fields = ["created_at", "updated_at"]
    inlines = [QuoteAttachmentInline]
    fieldsets = (
        (
            "Quote overview",
            {
                "fields": (
                    ("quote_request", "shop"),
                    ("production_option", "created_by"),
                    ("status", "quote_reference"),
                    ("total", "revision_number"),
                )
            },
        ),
        (
            "Delivery and turnaround",
            {
                "fields": (
                    ("turnaround_days", "turnaround_hours"),
                    ("estimated_ready_at", "turnaround_label"),
                    "human_ready_text",
                    ("sent_at", "expires_at"),
                    ("sent_to_client_at", "sent_to_client_by"),
                    "client_quote_status",
                    "pricing_locked_at",
                )
            },
        ),
        (
            "Messages and notes",
            {"fields": ("note", "whatsapp_message", "rejection_reason", "rejection_message")},
        ),
        (
            "Acceptance and response data",
            {
                "classes": ("collapse",),
                "fields": (
                    ("accepted_at", "rejected_at"),
                    ("response_snapshot", "revised_pricing_snapshot"),
                    ("created_at", "updated_at"),
                ),
            },
        ),
    )

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        return _status_badge(obj.status, obj.get_status_display())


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
