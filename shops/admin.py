"""Shop admin with canonical shop-scoped resource inlines."""
from django.contrib import admin

from inventory.models import Machine, Paper
from pricing.models import FinishingRate

from .models import Shop


class MachineInline(admin.TabularInline):
    model = Machine
    extra = 0
    fields = ["name", "machine_type", "max_width_mm", "max_height_mm", "min_gsm", "max_gsm", "is_active"]
    show_change_link = True
    verbose_name_plural = "Machines"


class PaperInline(admin.TabularInline):
    model = Paper
    extra = 0
    fields = ["display_name", "sheet_size", "gsm", "category", "paper_type", "buying_price", "selling_price", "is_active", "is_default"]
    show_change_link = True
    verbose_name_plural = "Paper stock"


class FinishingRateInline(admin.TabularInline):
    model = FinishingRate
    extra = 0
    fields = ["name", "charge_unit", "billing_basis", "side_mode", "price", "double_side_price", "is_active"]
    show_change_link = True
    verbose_name_plural = "Finishing rates"


@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "owner", "currency", "is_active", "timezone", "opening_time", "closing_time", "created_at"]
    list_filter = ["is_active"]
    search_fields = ["name", "slug", "owner__email"]
    list_select_related = ["owner"]
    inlines = [MachineInline, PaperInline, FinishingRateInline]
    fieldsets = (
        (
            "Shop identity",
            {
                "fields": (
                    ("name", "slug"),
                    ("owner", "currency"),
                    ("is_active", "is_vat_enabled"),
                    ("vat_rate", "vat_mode"),
                    "description",
                )
            },
        ),
        (
            "Contact and location",
            {
                "fields": (
                    ("phone_number", "public_whatsapp_number"),
                    ("public_email", "business_email"),
                    "address_line",
                    ("city", "state"),
                    ("country", "zip_code"),
                    ("latitude", "longitude"),
                    "google_place_id",
                )
            },
        ),
        (
            "Operations and hours",
            {
                "fields": (
                    ("service_area", "standard_turnaround_hours"),
                    "turnaround_statement",
                    ("opening_time", "closing_time"),
                    ("closing_soon_minutes", "same_day_cutoff_time"),
                    ("timezone", "opening_hours_text"),
                )
            },
        ),
        (
            "Readiness and publishing",
            {
                "fields": (
                    ("pricing_ready", "public_match_ready"),
                    ("supports_custom_requests", "supports_catalog_requests"),
                    "is_public",
                )
            },
        ),
    )
