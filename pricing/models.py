from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from common.models import TimeStampedModel
from inventory.choices import SheetSize
from inventory.models import Machine
from inventory.models import Paper as PaperStock
from shops.models import Shop

from .choices import (
    ChargeUnit,
    ColorMode,
    FinishingBillingBasis,
    FinishingSideMode,
    ServiceCode,
    ServicePricingType,
    Sides,
)


class ShopPricingSettings(TimeStampedModel):
    """
    DEPRECATED: transitional shop pricing setup flag.
    PlatformFeePolicy owns active fee rules.
    """

    shop = models.OneToOneField(
        Shop,
        on_delete=models.CASCADE,
        related_name="pricing_settings",
        verbose_name=_("shop"),
        help_text=_("Shop that owns these marketplace pricing settings."),
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_("is active"),
        help_text=_("Whether these pricing settings are active."),
    )

    class Meta:
        ordering = ["shop__name"]
        verbose_name = _("shop pricing settings")
        verbose_name_plural = _("shop pricing settings")

    def __str__(self):
        return f"Pricing settings for {self.shop.name}"


class ShopRateCardSetup(TimeStampedModel):
    """Exact production onboarding formset values for a shop."""

    shop = models.OneToOneField(
        Shop,
        on_delete=models.CASCADE,
        related_name="rate_card_setup",
        verbose_name=_("shop"),
    )
    paper_rows = models.JSONField(default=list, blank=True)
    finishing_rows = models.JSONField(default=list, blank=True)
    shop_details = models.JSONField(default=dict, blank=True)
    master_settings = models.JSONField(default=dict, blank=True)
    rate_card_version = models.CharField(max_length=64, default="1", blank=True)
    is_confirmed = models.BooleanField(default=False)
    completed = models.BooleanField(default=False)

    class Meta:
        ordering = ["shop__name"]
        verbose_name = _("shop rate card setup")
        verbose_name_plural = _("shop rate card setups")

    def __str__(self):
        return f"Rate card setup for {self.shop.name}"


class PlatformFeePolicy(models.Model):
    """Central platform fee and markup cap policy."""

    name = models.CharField(max_length=120, default="Default Printy Fee Policy")
    policy_version = models.CharField(max_length=40, default="printy-fees-v1")
    currency = models.CharField(max_length=3, default="KES")
    is_active = models.BooleanField(default=True)
    under_production_threshold = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("1000.00"),
        help_text=_("Live: production cost below this is tier A."),
    )
    under_production_fee_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.3000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    standard_production_fee_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.2000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    standard_markup_fee_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.2000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    high_markup_threshold = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.8000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    high_markup_fee_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.3000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    high_production_threshold = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("10000.00"),
        help_text=_("Live: production cost up to and including this is tier B; above it is tier C."),
    )
    high_production_fee_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.3000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    high_production_markup_fee_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.4000"),
        help_text=_("LEGACY - not used by the live split (see the tier_* fields). Only recorded in the pricing-rule version hash."),
    )
    maximum_manager_markup_multiple = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("2.00"),
        help_text=_("Live: partner markup cap as a multiple of production cost, the same for every tier (quotes.guardrails)."),
    )
    effective_from = models.DateTimeField(null=True, blank=True)
    printer_fee_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default=Decimal("0.2000"),
        editable=False,
        help_text=_("DEPRECATED historical field. Active quote pricing must not read this value."),
    )
    broker_margin_fee_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default=Decimal("0.2000"),
        editable=False,
        help_text=_("DEPRECATED historical field. Active quote pricing must not read this value."),
    )
    # Audit #6b: the six fields below are never read anywhere in the code and
    # their defaults disagree with the live tiers (tier A ends at
    # under_production_threshold=1000, not 2000; tier A/B max multiples are
    # 3.00/2.50, not 4.00/3.00). Columns are kept (no data migration); they
    # are non-editable so no form or serializer accepts writes to them.
    small_job_limit = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("2000.00"), editable=False,
        help_text=_("DEPRECATED - never read by pricing. Superseded by the tier_* fields; the default disagrees with the live tiers. Kept only so historical rows load; editing it has no effect."),
    )
    medium_job_limit = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("10000.00"), editable=False,
        help_text=_("DEPRECATED - never read by pricing. Superseded by the tier_* fields; the default disagrees with the live tiers. Kept only so historical rows load; editing it has no effect."),
    )
    small_job_max_multiple = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("4.00"), editable=False,
        help_text=_("DEPRECATED - never read by pricing. Superseded by the tier_* fields; the default disagrees with the live tiers. Kept only so historical rows load; editing it has no effect."),
    )
    medium_job_max_multiple = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("3.00"), editable=False,
        help_text=_("DEPRECATED - never read by pricing. Superseded by the tier_* fields; the default disagrees with the live tiers. Kept only so historical rows load; editing it has no effect."),
    )
    bulk_job_max_multiple = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("2.00"), editable=False,
        help_text=_("DEPRECATED - never read by pricing. Superseded by the tier_* fields; the default disagrees with the live tiers. Kept only so historical rows load; editing it has no effect."),
    )
    add_platform_fee_on_top = models.BooleanField(
        default=False, editable=False,
        help_text=_("DEPRECATED - never read by pricing. The Printy fee always comes out of the markup. Editing it has no effect."),
    )
    # Audit #6: the live split (pricing.services.platform_fee_policy) reads its
    # tier parameters from these fields, so admin edits take effect. Tier A is
    # production cost below ``under_production_threshold``; tier B is up to and
    # including ``high_production_threshold``; tier C is above it. The defaults
    # are the values that used to be hard-coded in the split.
    min_markup_multiple = models.DecimalField(
        max_digits=6,
        decimal_places=4,
        default=Decimal("1.0500"),
        help_text=_("Minimum client price as a multiple of production cost (1.05 = at least 5% markup)."),
    )
    tier_a_shop_floor_multiple = models.DecimalField(
        max_digits=6, decimal_places=4, default=Decimal("1.0000"),
        help_text=_("Tier A shop payout as a multiple of production cost."),
    )
    tier_b_shop_floor_multiple = models.DecimalField(
        max_digits=6, decimal_places=4, default=Decimal("1.0500"),
        help_text=_("Tier B shop payout as a multiple of production cost."),
    )
    tier_c_shop_floor_multiple = models.DecimalField(
        max_digits=6, decimal_places=4, default=Decimal("1.0800"),
        help_text=_("Tier C shop payout as a multiple of production cost."),
    )
    tier_a_manager_commission_cap_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.6000"),
        help_text=_("Tier A share of the markup paid to the manager (the rest, less the shop uplift, is the Printy fee)."),
    )
    tier_b_manager_commission_cap_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.4500"),
        help_text=_("Tier B share of the markup paid to the manager."),
    )
    tier_c_manager_commission_cap_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.3500"),
        help_text=_("Tier C share of the markup paid to the manager."),
    )
    tier_a_max_client_price_multiple = models.DecimalField(
        max_digits=6, decimal_places=4, default=Decimal("3.0000"),
        help_text=_("Tier A maximum client price as a multiple of production cost."),
    )
    tier_b_max_client_price_multiple = models.DecimalField(
        max_digits=6, decimal_places=4, default=Decimal("2.5000"),
        help_text=_("Tier B maximum client price as a multiple of production cost."),
    )
    tier_c_max_client_price_multiple = models.DecimalField(
        max_digits=6, decimal_places=4, default=Decimal("2.0000"),
        help_text=_("Tier C maximum client price as a multiple of production cost."),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-created_at"]
        verbose_name = _("platform fee policy")
        verbose_name_plural = _("platform fee policies")
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=models.Q(is_active=True),
                name="unique_active_platform_fee_policy",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}
        positive_money_fields = ("under_production_threshold", "high_production_threshold")
        for field in positive_money_fields:
            if getattr(self, field) <= 0:
                errors[field] = _("Threshold must be greater than zero.")
        if self.high_production_threshold <= self.under_production_threshold:
            errors["high_production_threshold"] = _("High production threshold must be greater than the small-production threshold.")
        non_negative_rate_fields = (
            "under_production_fee_rate",
            "standard_production_fee_rate",
            "standard_markup_fee_rate",
            "high_markup_threshold",
            "high_markup_fee_rate",
            "high_production_fee_rate",
            "high_production_markup_fee_rate",
        )
        for field in non_negative_rate_fields:
            if getattr(self, field) < 0:
                errors[field] = _("Rate cannot be negative.")
        if self.high_markup_threshold <= 0:
            errors["high_markup_threshold"] = _("Markup threshold must be greater than zero.")
        if self.maximum_manager_markup_multiple < 1:
            errors["maximum_manager_markup_multiple"] = _("Maximum manager markup multiple must be at least 1.")
        if self.min_markup_multiple is not None and self.min_markup_multiple < 1:
            errors["min_markup_multiple"] = _("Minimum markup multiple must be at least 1.")
        for tier in ("a", "b", "c"):
            floor = getattr(self, f"tier_{tier}_shop_floor_multiple")
            cap = getattr(self, f"tier_{tier}_manager_commission_cap_rate")
            max_multiple = getattr(self, f"tier_{tier}_max_client_price_multiple")
            if floor is not None and floor < 1:
                errors[f"tier_{tier}_shop_floor_multiple"] = _("The shop is never paid less than production cost.")
            if cap is not None and not (Decimal("0") <= cap < Decimal("1")):
                # cap == 1 would leave nothing to cover the shop uplift, so no
                # markup could ever satisfy the margin floor in this tier.
                errors[f"tier_{tier}_manager_commission_cap_rate"] = _("Manager share must be at least 0 and below 1.")
            if (
                max_multiple is not None
                and floor is not None
                and self.min_markup_multiple is not None
                and max_multiple < max(floor, self.min_markup_multiple)
            ):
                errors[f"tier_{tier}_max_client_price_multiple"] = _(
                    "Maximum client price multiple must be at least the minimum markup multiple and the shop floor."
                )
        if errors:
            raise ValidationError(errors)

    def get_max_markup_multiple(self, production_cost):
        return self.maximum_manager_markup_multiple


class WastePolicy(models.Model):
    """Configurable sheet spoilage and billable-sheet policy."""

    name = models.CharField(max_length=120, default="Default Waste Policy")
    is_active = models.BooleanField(default=True)
    fixed_waste_sheets = models.PositiveIntegerField(default=2)
    variable_waste_rate = models.DecimalField(max_digits=6, decimal_places=4, default=Decimal("0.1000"))
    minimum_billable_sheets = models.PositiveIntegerField(default=3)
    maximum_spoilage_rate = models.DecimalField(
        max_digits=6,
        decimal_places=4,
        default=Decimal("0.5000"),
        help_text=_(
            "Hard cap on billable spoilage. The maximum billable sheets are the theoretical "
            "sheets plus this fraction of the theoretical sheets (rounded up)."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-created_at"]
        verbose_name = _("waste policy")
        verbose_name_plural = _("waste policies")

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}
        if self.variable_waste_rate < 0:
            errors["variable_waste_rate"] = _("Variable waste rate cannot be negative.")
        if self.minimum_billable_sheets <= 0:
            errors["minimum_billable_sheets"] = _("Minimum billable sheets must be greater than zero.")
        if self.maximum_spoilage_rate < 0:
            errors["maximum_spoilage_rate"] = _("Maximum spoilage rate cannot be negative.")
        if errors:
            raise ValidationError(errors)


class SetupCostPolicy(models.Model):
    """Configurable fixed setup, labor, admin, and file-checking cost policy."""

    name = models.CharField(max_length=120, default="Default Setup Cost Policy")
    is_active = models.BooleanField(default=True)
    setup_minutes = models.PositiveIntegerField(default=10)
    labor_rate_per_hour = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("500.00"))
    machine_setup_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("75.00"))
    admin_handling_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("50.00"))
    file_check_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("50.00"))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-created_at"]
        verbose_name = _("setup cost policy")
        verbose_name_plural = _("setup cost policies")

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}
        for field in ("labor_rate_per_hour", "machine_setup_fee", "admin_handling_fee", "file_check_fee"):
            if getattr(self, field) < 0:
                errors[field] = _("Cost cannot be negative.")
        if errors:
            raise ValidationError(errors)


class QuantityPricingTier(models.Model):
    """Configurable low-volume multiplier and order floor by billable sheets."""

    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)
    min_sheets = models.PositiveIntegerField()
    max_sheets = models.PositiveIntegerField(null=True, blank=True)
    multiplier = models.DecimalField(max_digits=6, decimal_places=2)
    minimum_order_floor = models.DecimalField(max_digits=12, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["min_sheets", "max_sheets"]
        verbose_name = _("quantity pricing tier")
        verbose_name_plural = _("quantity pricing tiers")

    def __str__(self):
        upper = self.max_sheets if self.max_sheets is not None else "+"
        return f"{self.name} ({self.min_sheets}-{upper} sheets)"

    def clean(self):
        super().clean()
        errors = {}
        if self.max_sheets is not None and self.max_sheets < self.min_sheets:
            errors["max_sheets"] = _("Max sheets must be greater than or equal to min sheets.")
        if self.multiplier < 1:
            errors["multiplier"] = _("Multiplier must be at least 1.")
        if self.minimum_order_floor < 0:
            errors["minimum_order_floor"] = _("Minimum order floor cannot be negative.")
        if errors:
            raise ValidationError(errors)


class PrintingRate(TimeStampedModel):
    """
    Printing rate per machine, sheet size, color mode.
    Real print shop pricing: single_price is the print charge per side.
    double_price remains available as an optional duplex-per-sheet override.
    Shop implied via machine.
    """

    machine = models.ForeignKey(
        Machine,
        on_delete=models.CASCADE,
        related_name="printing_rates",
        verbose_name=_("machine"),
        help_text=_("Machine this rate applies to."),
    )
    sheet_size = models.CharField(
        max_length=20,
        choices=SheetSize.choices,
        default=SheetSize.A4,
        verbose_name=_("sheet size"),
        help_text=_("Sheet size this rate applies to."),
    )
    color_mode = models.CharField(
        max_length=10,
        choices=ColorMode.choices,
        default=ColorMode.BW,
        verbose_name=_("color mode"),
        help_text=_("Black & white or color printing."),
    )
    single_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("15.00"),
        verbose_name=_("single price"),
        help_text=_("Base print charge per side. Simplex uses this once; duplex uses it twice."),
    )
    double_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("double price"),
        help_text=_("Optional duplex-per-sheet override. Leave blank to calculate from per-side price plus any duplex surcharge."),
    )
    duplex_surcharge = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("5.00"),
        verbose_name=_("duplex surcharge"),
        help_text=_("Optional flat surcharge added once per duplex sheet when the surcharge rule applies."),
    )
    duplex_surcharge_enabled = models.BooleanField(
        default=False,
        verbose_name=_("duplex surcharge enabled"),
        help_text=_("Turn on duplex surcharge logic for this printing rate."),
    )
    duplex_surcharge_min_gsm = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("duplex surcharge min gsm"),
        help_text=_("Optional gsm threshold. The duplex surcharge only applies when the selected paper gsm meets or exceeds this value."),
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_("is active"),
        help_text=_("Whether this rate is active."),
    )
    is_default = models.BooleanField(
        default=False,
        verbose_name=_("is default"),
        help_text=_(
            "Use this rate as the main rate for the price list when no specific rate is specified. "
            "One default per machine."
        ),
    )

    class Meta:
        ordering = ["machine", "sheet_size", "color_mode"]
        verbose_name = _("printing rate")
        verbose_name_plural = _("printing rates")
        constraints = [
            models.UniqueConstraint(
                fields=["machine", "sheet_size", "color_mode"],
                name="unique_machine_sheet_color",
            ),
            models.UniqueConstraint(
                fields=["machine"],
                condition=models.Q(is_default=True),
                name="unique_machine_default_printing_rate",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.is_default and self.machine_id:
            PrintingRate.objects.filter(machine_id=self.machine_id).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.machine.name} - {self.sheet_size} {self.get_color_mode_display()}"

    def clean(self):
        super().clean()
        errors = {}
        if self.duplex_surcharge < 0:
            errors["duplex_surcharge"] = _("Duplex surcharge cannot be negative.")
        if self.duplex_surcharge_min_gsm is not None and self.duplex_surcharge_min_gsm <= 0:
            errors["duplex_surcharge_min_gsm"] = _("Minimum gsm must be greater than zero.")
        if errors:
            raise ValidationError(errors)

    def should_apply_duplex_surcharge(self, *, paper=None, apply_duplex_surcharge=None) -> bool:
        if apply_duplex_surcharge is False:
            return False
        if self.duplex_surcharge <= 0:
            return False
        if apply_duplex_surcharge is True:
            return True
        if not self.duplex_surcharge_enabled:
            return False

        # Business rule: Art 130 may have no surcharge
        if paper:
            paper_name = (getattr(paper, "name", "") or "").strip().lower()
            paper_gsm = getattr(paper, "gsm", 0)
            if "art" in paper_name and paper_gsm == 130:
                return False

        threshold = self.duplex_surcharge_min_gsm
        if threshold is None:
            return True
        paper_gsm = getattr(paper, "gsm", None)
        if paper_gsm is None:
            return False
        return int(paper_gsm) >= int(threshold)

    def get_duplex_price_breakdown(self, *, paper=None, apply_duplex_surcharge=None) -> dict:
        front_side_price = Decimal(self.single_price or 0)
        back_side_price = Decimal(self.single_price or 0)
        surcharge_applied = self.should_apply_duplex_surcharge(
            paper=paper,
            apply_duplex_surcharge=apply_duplex_surcharge,
        )
        surcharge_amount = Decimal(self.duplex_surcharge or 0) if surcharge_applied else Decimal("0")
        override_used = self.double_price is not None
        # double_price is the base print cost for both sides; surcharge is always added on top when applicable.
        base_per_sheet = Decimal(self.double_price) if override_used else (front_side_price + back_side_price)
        total_per_sheet = base_per_sheet + surcharge_amount
        return {
            "front_side_price": front_side_price,
            "back_side_price": back_side_price,
            "duplex_surcharge": surcharge_amount,
            "duplex_surcharge_applied": surcharge_applied,
            "duplex_override_used": override_used,
            "duplex_override_price": Decimal(self.double_price) if self.double_price is not None else None,
            "total_per_sheet": total_per_sheet,
        }

    def get_price_for_sides(self, sides, *, paper=None, apply_duplex_surcharge=None):
        """Return the effective per-sheet printing price for simplex or duplex.

        Law 11.3 / item 21: the heavy-stock surcharge is part of the print
        charge on BOTH simplex and duplex sheets whenever the surcharge rule
        applies, so the one-side total shown on the rate card equals what the
        engine charges.
        """
        if sides == Sides.DUPLEX:
            return self.get_duplex_price_breakdown(
                paper=paper,
                apply_duplex_surcharge=apply_duplex_surcharge,
            )["total_per_sheet"]
        surcharge_applied = self.should_apply_duplex_surcharge(
            paper=paper,
            apply_duplex_surcharge=apply_duplex_surcharge,
        )
        surcharge_amount = Decimal(self.duplex_surcharge or 0) if surcharge_applied else Decimal("0")
        return Decimal(self.single_price or 0) + surcharge_amount

    @classmethod
    def resolve(cls, machine, sheet_size, color_mode, sides, *, paper=None, apply_duplex_surcharge=None):
        """
        Resolve PrintingRate and return price for given sides.
        Order: 1) exact match (machine, sheet_size, color_mode), 2) default rate when
        sheet_size AND color_mode both match.
        B&W is optional: a shop that only holds COLOR rates never silently prices a
        black_only job at color rates — resolve returns (None, None) so the shop is
        "cannot produce" for that spec.
        """
        rate = cls.objects.filter(
            machine=machine,
            sheet_size=sheet_size,
            color_mode=color_mode,
            is_active=True,
        ).first()
        if rate:
            return rate, rate.get_price_for_sides(
                sides,
                paper=paper,
                apply_duplex_surcharge=apply_duplex_surcharge,
            )
        # Fallback: use machine's default rate only when sheet_size and color_mode match
        default_rate = cls.objects.filter(
            machine=machine,
            is_default=True,
            is_active=True,
        ).first()
        if (
            default_rate
            and default_rate.sheet_size == sheet_size
            and default_rate.color_mode == color_mode
        ):
            return default_rate, default_rate.get_price_for_sides(
                sides,
                paper=paper,
                apply_duplex_surcharge=apply_duplex_surcharge,
            )
        return None, None


class FinishingRate(TimeStampedModel):
    """Finishing service rate for a shop."""

    shop = models.ForeignKey(
        Shop,
        on_delete=models.CASCADE,
        related_name="finishing_rates",
        verbose_name=_("shop"),
        help_text=_("Shop that owns this finishing rate."),
    )
    name = models.CharField(
        max_length=255,
        default="",
        verbose_name=_("name"),
        help_text=_("Display name of the finishing service."),
    )
    slug = models.SlugField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("slug"),
        help_text=_("Stable frontend/backend key for this finishing rule."),
    )
    thickness_microns = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("thickness (µm)"),
        help_text=_("Lamination thickness in microns (e.g. 12, 25, 50)."),
    )
    is_single_sided_only = models.BooleanField(
        default=False,
        verbose_name=_("one-side only"),
        help_text=_("If true, this finishing can only be applied to one side."),
    )
    charge_unit = models.CharField(
        max_length=20,
        choices=ChargeUnit.choices,
        default=ChargeUnit.PER_PIECE,
        verbose_name=_("charge unit"),
        help_text=_("How this finishing is charged. For lamination, use per sheet."),
    )
    billing_basis = models.CharField(
        max_length=30,
        choices=FinishingBillingBasis.choices,
        default=FinishingBillingBasis.PER_PIECE,
        verbose_name=_("billing basis"),
        help_text=_("Billing basis used by pricing. For lamination, use per sheet."),
    )
    side_mode = models.CharField(
        max_length=30,
        choices=FinishingSideMode.choices,
        default=FinishingSideMode.IGNORE_SIDES,
        verbose_name=_("side mode"),
        help_text=_("Whether the rate changes based on one side or both sides."),
    )
    price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name=_("price"),
        help_text=_("Base rate. For lamination, this is the one-side rate per sheet."),
    )
    double_side_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("both-side rate"),
        help_text=_("Optional rate when lamination is applied to both sides. Leave blank to use 2× the one-side rate."),
    )
    setup_fee = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("setup fee"),
        help_text=_("Optional one-time setup fee."),
    )
    min_qty = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("min quantity"),
        help_text=_("Minimum quantity for this rate."),
    )
    minimum_charge = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("minimum charge"),
        help_text=_("Optional minimum charge after rule calculation."),
    )
    applies_to_product_types = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("applies to product types"),
        help_text=_("Optional list of product/category/pricing mode keys."),
    )
    display_unit_label = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name=_("display unit label"),
        help_text=_("Optional UI label like 'per sheet'."),
    )
    help_text = models.TextField(
        blank=True,
        default="",
        verbose_name=_("help text"),
        help_text=_("Optional customer-facing pricing explanation."),
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_("is active"),
        help_text=_("Whether this rate is active."),
    )

    class Meta:
        ordering = ["shop", "name"]
        verbose_name = _("finishing rate")
        verbose_name_plural = _("finishing rates")
        constraints = [
            models.UniqueConstraint(
                models.F("shop"),
                models.F("slug"),
                models.F("charge_unit"),
                models.F("billing_basis"),
                models.F("side_mode"),
                models.functions.Coalesce("thickness_microns", models.Value(-1)),
                models.F("is_single_sided_only"),
                models.functions.Coalesce("min_qty", models.Value(-1)),
                name="unique_finishing_rate_identity",
            ),
        ]
    def __str__(self):
        return f"{self.name} ({self.shop.name})"

    def is_lamination_rule(self) -> bool:
        category_name = ""
        name = (self.name or "").strip().lower()
        slug = (self.slug or "").strip().lower()
        return bool(
            self.thickness_microns
            or "lamination" in category_name
            or "lamination" in name
            or "lamination" in slug
        )

    def uses_side_selected_sheet_pricing(self) -> bool:
        return (
            self.billing_basis == FinishingBillingBasis.PER_SHEET
            and self.side_mode == FinishingSideMode.PER_SELECTED_SIDE
        )

    def clean(self):
        super().clean()

        errors = {}
        per_side_sheet_unit = self.charge_unit == ChargeUnit.PER_SIDE_PER_SHEET
        side_selected_sheet_pricing = self.uses_side_selected_sheet_pricing()
        flat_basis_values = {
            FinishingBillingBasis.FLAT_PER_JOB,
            FinishingBillingBasis.FLAT_PER_GROUP,
            FinishingBillingBasis.FLAT_PER_LINE,
        }

        if per_side_sheet_unit and self.billing_basis != FinishingBillingBasis.PER_SHEET:
            errors["billing_basis"] = _("Per-side-per-sheet finishings must use per_sheet billing.")

        if per_side_sheet_unit and self.side_mode != FinishingSideMode.PER_SELECTED_SIDE:
            errors["side_mode"] = _("Per-side-per-sheet finishings must bill per selected side.")

        if self.billing_basis == FinishingBillingBasis.PER_PIECE and self.side_mode != FinishingSideMode.IGNORE_SIDES:
            errors["side_mode"] = _("Per-piece finishings must ignore sides.")

        if self.billing_basis in flat_basis_values and self.side_mode != FinishingSideMode.IGNORE_SIDES:
            errors["side_mode"] = _("Flat finishings must ignore sides.")

        if self.billing_basis in flat_basis_values and self.charge_unit not in {ChargeUnit.FLAT, ChargeUnit.PER_SIDE}:
            errors["charge_unit"] = _("Flat finishings must use a flat-compatible charge unit.")

        if self.billing_basis == FinishingBillingBasis.PER_SHEET and self.charge_unit == ChargeUnit.PER_PIECE:
            errors["charge_unit"] = _("Per-sheet finishings cannot use per-piece charge_unit.")

        if self.double_side_price and not side_selected_sheet_pricing:
            errors["double_side_price"] = _("Double-side price is only valid for per-sheet finishings that support side selection.")

        if self.is_lamination_rule():
            if self.billing_basis != FinishingBillingBasis.PER_SHEET:
                errors["billing_basis"] = _("Lamination must use per_sheet billing.")
            if self.side_mode != FinishingSideMode.PER_SELECTED_SIDE:
                errors["side_mode"] = _("Lamination must use per_selected_side side_mode.")
            if self.charge_unit not in {ChargeUnit.PER_SHEET, ChargeUnit.PER_SIDE_PER_SHEET}:
                errors["charge_unit"] = _("Lamination must use per_sheet charge_unit. Legacy PER_SIDE_PER_SHEET is still supported.")

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        if self.is_lamination_rule() and self.charge_unit == ChargeUnit.PER_SIDE_PER_SHEET:
            # TODO: remove legacy PER_SIDE_PER_SHEET entirely after existing rows are migrated.
            self.charge_unit = ChargeUnit.PER_SHEET
        if not self.billing_basis:
            self.billing_basis = {
                ChargeUnit.PER_PIECE: FinishingBillingBasis.PER_PIECE,
                ChargeUnit.PER_SHEET: FinishingBillingBasis.PER_SHEET,
                ChargeUnit.PER_SIDE_PER_SHEET: FinishingBillingBasis.PER_SHEET,
                ChargeUnit.FLAT: FinishingBillingBasis.FLAT_PER_JOB,
            }.get(self.charge_unit, FinishingBillingBasis.PER_PIECE)
        if not self.side_mode:
            self.side_mode = (
                FinishingSideMode.PER_SELECTED_SIDE
                if self.charge_unit == ChargeUnit.PER_SIDE_PER_SHEET or self.is_lamination_rule()
                else FinishingSideMode.IGNORE_SIDES
            )
        if self.is_lamination_rule() and not self.help_text:
            self.help_text = "Charged per sheet. Choose one side or both sides."
        if not self.display_unit_label or self.display_unit_label == "per sheet per side":
            if self.billing_basis == FinishingBillingBasis.PER_SHEET and self.side_mode == FinishingSideMode.PER_SELECTED_SIDE:
                self.display_unit_label = "per sheet"
            elif self.billing_basis == FinishingBillingBasis.PER_SHEET:
                self.display_unit_label = "per sheet"
            elif self.billing_basis == FinishingBillingBasis.PER_PIECE:
                self.display_unit_label = "per piece"
        super().save(*args, **kwargs)


class VolumeDiscount(TimeStampedModel):
    """Bulk/volume discount for a shop (e.g. 10% off for 500+ items)."""

    shop = models.ForeignKey(
        Shop,
        on_delete=models.CASCADE,
        related_name="volume_discounts",
        verbose_name=_("shop"),
        help_text=_("Shop that owns this discount."),
    )
    name = models.CharField(
        max_length=255,
        verbose_name=_("name"),
        help_text=_("Display name (e.g. Bulk 500+, High Volume)."),
    )
    min_quantity = models.PositiveIntegerField(
        verbose_name=_("min quantity"),
        help_text=_("Minimum quantity to qualify for this discount."),
    )
    discount_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        verbose_name=_("discount percent"),
        help_text=_("Discount percentage (e.g. 10 for 10% off)."),
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_("is active"),
        help_text=_("Whether this discount is available."),
    )

    class Meta:
        ordering = ["shop", "min_quantity"]
        verbose_name = _("volume discount")
        verbose_name_plural = _("volume discounts")

    def __str__(self):
        return f"{self.name} ({self.shop.name}): {self.discount_percent}% off @ {self.min_quantity}+"


# --- speed tiers and odd-hours pricing (prompt 6) -------------------------
# All four tables are admin-editable. No multiplier or holiday is hardcoded in
# the pricing service; it reads these rows.
class SpeedTier(models.Model):
    """Standard / Faster / Fastest. Multiplier applies to production only."""

    key = models.SlugField(max_length=40, unique=True)
    label = models.CharField(max_length=80)
    multiplier = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("1.000"))
    # {"business_card": 24, "flyer": 12, "default": 24} — target hours.
    target_turnaround_hours = models.JSONField(default=dict, blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = _("speed tier")
        verbose_name_plural = _("speed tiers")

    def __str__(self):
        return f"{self.label} ({self.multiplier}x)"

    def clean(self):
        super().clean()
        if self.multiplier < 1:
            raise ValidationError({"multiplier": _("Speed multiplier must be at least 1.")})

    def target_hours_for(self, product_category: str | None) -> int | None:
        targets = self.target_turnaround_hours if isinstance(self.target_turnaround_hours, dict) else {}
        for key in (product_category, "default"):
            value = targets.get(key) if key else None
            if value not in (None, ""):
                try:
                    return max(1, int(value))
                except (TypeError, ValueError):
                    continue
        return None


class TimeWindowRule(models.Model):
    """A configurable odd-hours window and its production-only multiplier."""

    key = models.SlugField(max_length=40, unique=True)
    label = models.CharField(max_length=120)
    multiplier = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("1.00"))
    # ISO weekdays: Monday=1..Sunday=7. Empty means every day.
    weekdays = models.JSONField(default=list, blank=True)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    covers_public_holidays = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["multiplier", "id"]
        verbose_name = _("time window rule")
        verbose_name_plural = _("time window rules")

    def __str__(self):
        return f"{self.label} ({self.multiplier}x)"

    def clean(self):
        super().clean()
        if self.multiplier < 1:
            raise ValidationError({"multiplier": _("Time window multiplier must be at least 1.")})


class PublicHoliday(models.Model):
    """Admin-editable public holiday calendar (never hardcoded)."""

    date = models.DateField(unique=True)
    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["date"]
        verbose_name = _("public holiday")
        verbose_name_plural = _("public holidays")

    def __str__(self):
        return f"{self.date} — {self.name}"


class ShopSpeedTierOptIn(models.Model):
    """A printer opts into each speed tier it can actually meet.

    ``is_active`` is the printer's switch: switching a tier off removes it from
    every response instead of greying it out. ``target_hours`` is an optional
    per-shop override of the turnaround hours used for that tier; when it is
    empty the hours are derived from the shop's standard turnaround.
    """

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="speed_tier_optins")
    tier = models.ForeignKey(SpeedTier, on_delete=models.CASCADE, related_name="shop_optins")
    is_active = models.BooleanField(default=True)
    target_hours = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name=_("turnaround override (business hours)"),
        help_text=_("Optional override of this tier's turnaround. Empty derives it from the shop's standard."),
    )

    class Meta:
        ordering = ["shop", "tier__sort_order"]
        verbose_name = _("shop speed tier opt-in")
        verbose_name_plural = _("shop speed tier opt-ins")
        constraints = [
            models.UniqueConstraint(fields=["shop", "tier"], name="unique_shop_speed_tier_optin"),
        ]

    def __str__(self):
        return f"{self.shop.name} — {self.tier.label}"


class ShopTimeWindowOptIn(models.Model):
    """A printer opts into the odd-hours windows it is willing to work."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="time_window_optins")
    rule = models.ForeignKey(TimeWindowRule, on_delete=models.CASCADE, related_name="shop_optins")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["shop", "rule__multiplier"]
        verbose_name = _("shop time window opt-in")
        verbose_name_plural = _("shop time window opt-ins")
        constraints = [
            models.UniqueConstraint(fields=["shop", "rule"], name="unique_shop_time_window_optin"),
        ]

    def __str__(self):
        return f"{self.shop.name} — {self.rule.label}"


class EstimatePolicy(models.Model):
    """How many completed jobs are needed before measured times are shown."""

    name = models.CharField(max_length=120, default="Default Estimate Policy")
    minimum_measured_jobs = models.PositiveIntegerField(default=5)
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        verbose_name = _("estimate policy")
        verbose_name_plural = _("estimate policies")

    def __str__(self):
        return f"{self.name} (min {self.minimum_measured_jobs} jobs)"
