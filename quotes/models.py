"""
Quote models: QuoteRequest (customer request), Quote (shop response), QuoteItem (line items).

Domain separation:
- QuoteRequest: customer's request for a quote (draft → submitted → quoted → accepted/closed)
- Quote: shop's priced offer (sent → accepted/declined/expired; supports revisions)
- QuoteItem: line items with specs; prices filled when linked to Quote
"""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from common.models import TimeStampedModel
from core.querysets import QuoteRequestQuerySet, QuoteItemQuerySet
from shops.models import Shop
from .choices import CalculatorDraftContext, CalculatorDraftIntent, CalculatorDraftStatus, QuoteStatus, QuoteOfferStatus


class QuoteRequest(TimeStampedModel):
    """
    Customer's request for a quote. Created by buyer; visible to buyer and shop.
    Lifecycle: draft → submitted → [viewed] → quoted → accepted | closed | cancelled.
    """

    DRAFT = QuoteStatus.DRAFT
    SUBMITTED = QuoteStatus.SUBMITTED
    VIEWED = QuoteStatus.VIEWED
    QUOTED = QuoteStatus.QUOTED
    ACCEPTED = QuoteStatus.ACCEPTED
    CLOSED = QuoteStatus.CLOSED
    CANCELLED = QuoteStatus.CANCELLED
    STATUS_CHOICES = QuoteStatus.choices
    MANAGER_SELECTION_CLIENT_SELECTED = "client_selected"
    MANAGER_SELECTION_PRINTY_AUTO = "printy_auto"

    objects = QuoteRequestQuerySet.as_manager()
    shop = models.ForeignKey(
        Shop,
        on_delete=models.CASCADE,
        related_name="quote_requests",
        null=True,
        blank=True,
        verbose_name=_("shop"),
        help_text=_("DEPRECATED internal routing field. Batch 7 will replace client request shop routing."),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_requests",
        verbose_name=_("created by"),
        help_text=_("User who created this quote request."),
    )
    assigned_manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_quote_requests",
        verbose_name=_("assigned manager"),
        help_text=_("Print Manager / Partner assigned to coordinate this request before production shop selection."),
    )
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quotes_requested_for_me",
        verbose_name=_("on behalf of"),
        help_text=_("End client this request was created for when a partner submits on their behalf."),
    )
    created_by_manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_requests_created_for_clients",
        verbose_name=_("created by manager"),
        help_text=_(
            "Law 10.5: the manager who created this request on behalf of the "
            "client. Null for buyer-created requests."
        ),
    )
    customer_name = models.CharField(
        max_length=255,
        default="",
        verbose_name=_("customer name"),
        help_text=_("Name of the customer."),
    )
    customer_email = models.EmailField(
        blank=True,
        verbose_name=_("customer email"),
        help_text=_("Email address of the customer."),
    )
    customer_phone = models.CharField(
        max_length=50,
        blank=True,
        default="",
        verbose_name=_("customer phone"),
        help_text=_("Phone number of the customer."),
    )
    # Traffic source captured at creation (first-touch attribution). Blank
    # means unknown/not supplied - never backfilled from a later visit.
    utm_source = models.CharField(
        max_length=120,
        blank=True,
        default="",
        db_index=True,
        verbose_name=_("utm source"),
        help_text=_("Traffic source (utm_source) captured when this quote request was created."),
    )
    utm_medium = models.CharField(
        max_length=120,
        blank=True,
        default="",
        db_index=True,
        verbose_name=_("utm medium"),
        help_text=_("Traffic medium (utm_medium) captured when this quote request was created."),
    )
    utm_campaign = models.CharField(
        max_length=120,
        blank=True,
        default="",
        db_index=True,
        verbose_name=_("utm campaign"),
        help_text=_("Traffic campaign (utm_campaign) captured when this quote request was created."),
    )
    first_visit_referrer = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        verbose_name=_("first visit referrer"),
        help_text=_("Referring page on the customer's first visit, captured when this quote request was created."),
    )
    status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default=DRAFT,
        verbose_name=_("status"),
        help_text=_("Customer request lifecycle: draft → submitted → quoted → accepted/closed."),
    )
    notes = models.TextField(
        blank=True,
        default="",
        verbose_name=_("notes"),
        help_text=_("Additional notes for the quote."),
    )
    expected_manager_response_by = models.DateTimeField(null=True, blank=True)
    manager_responded_at = models.DateTimeField(null=True, blank=True)
    manager_response_note = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("manager response note"),
        help_text=_("Internal manager response note for intake requests."),
    )
    manager_response_state = models.CharField(max_length=40, blank=True, default="pending")
    manager_viewed_at = models.DateTimeField(null=True, blank=True)
    sent_to_manager_at = models.DateTimeField(null=True, blank=True)
    delivery_address = models.TextField(
        blank=True,
        default="",
        verbose_name=_("delivery address"),
        help_text=_("Full address for delivery (street, building, etc.)."),
    )
    PICKUP = "pickup"
    DELIVERY = "delivery"
    DELIVERY_PREFERENCE_CHOICES = [
        (PICKUP, _("Pickup")),
        (DELIVERY, _("Delivery")),
    ]
    delivery_preference = models.CharField(
        max_length=20,
        choices=DELIVERY_PREFERENCE_CHOICES,
        blank=True,
        default="",
        verbose_name=_("delivery preference"),
        help_text=_("Customer preference: pickup at shop or delivery."),
    )
    request_reference = models.CharField(
        max_length=50,
        blank=True,
        default="",
        db_index=True,
        verbose_name=_("request reference"),
        help_text=_(
            "Canonical Job Ticket reference (JT-...). Former QR-... values are "
            "preserved as aliases in JobTicketReferenceAlias and keep resolving "
            "to this ticket."
        ),
    )
    source_draft = models.ForeignKey(
        "CalculatorDraft",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generated_requests",
        verbose_name=_("source draft"),
        help_text=_("Draft that generated this request, if any."),
    )
    request_snapshot = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("request snapshot"),
        help_text=_("Frozen request payload used when the customer submitted the request."),
    )
    price_updated = models.BooleanField(
        default=False,
        verbose_name=_("price updated"),
        help_text=_(
            "True when a manager adjustment changed the buyer total/per-piece and the "
            "buyer must acknowledge the change before payment can start (law 2.3)."
        ),
    )
    price_updated_old_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("price updated old total"),
    )
    price_updated_new_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("price updated new total"),
    )
    price_acknowledged_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("price acknowledged at"),
    )
    price_acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="acknowledged_quote_price_updates",
        verbose_name=_("price acknowledged by"),
    )
    # --- speed / odd hours (prompt 6) ------------------------------------
    speed_tier = models.CharField(
        max_length=40,
        blank=True,
        default="",
        verbose_name=_("speed tier"),
        help_text=_("Selected speed tier key. Empty means the default standard tier."),
    )
    time_window_rule = models.CharField(
        max_length=40,
        blank=True,
        default="",
        verbose_name=_("time window rule"),
        help_text=_("Odd-hours rule applied to the selected speed option."),
    )
    speed_multiplier = models.DecimalField(
        max_digits=6,
        decimal_places=3,
        default=Decimal("1.000"),
        verbose_name=_("speed multiplier"),
        help_text=_("The single higher-of multiplier applied to production cost."),
    )
    production_uplift = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name=_("production uplift"),
        help_text=_("Rush uplift paid in full to the printer."),
    )
    rush_premium = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        verbose_name=_("rush premium"),
        help_text=_("Premium refundable/holdable if the rush promise is missed."),
    )
    rush_premium_status = models.CharField(
        max_length=40,
        blank=True,
        default="",
        verbose_name=_("rush premium status"),
    )
    speed_snapshot = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("speed snapshot"),
        help_text=_("Frozen speed option: tier, window, multiplier, uplift and ready time."),
    )

    # --- timeliness / due date (law Part 4, 6.2/6.5) ----------------------
    due_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("due date"),
        help_text=_("Due date computed from the SLA config when the quote is accepted (law 6.2)."),
    )
    date_updated = models.BooleanField(
        default=False,
        verbose_name=_("date updated"),
        help_text=_(
            "True when a manager change moved the due date and the buyer must acknowledge "
            "the new date, mirroring price_updated (law 6.5)."
        ),
    )
    date_updated_old = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("date updated old"),
    )
    date_updated_new = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("date updated new"),
    )
    date_acknowledged_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("date acknowledged at"),
    )
    date_acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="acknowledged_quote_date_updates",
        verbose_name=_("date acknowledged by"),
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("quote request")
        verbose_name_plural = _("quote requests")
        indexes = [
            models.Index(fields=["shop", "status"], name="quotes_shop_status_idx"),
            models.Index(fields=["shop", "-created_at"], name="quotes_shop_created_idx"),
        ]

    def __str__(self):
        return f"Request #{self.id} - {self.customer_name} ({self.status})"

    def save(self, *args, **kwargs):
        """Persist, then guarantee a stored canonical ``JT-...`` reference.

        Every creation path must leave a resolvable stored reference: the
        ticket endpoint, admin search and the public track resolver all read
        ``request_reference``, and a blank stored value (e.g. a draft created
        through ``QuoteRequestCustomerCreateSerializer``) made a freshly
        created ticket unfindable by its stored reference. The reference
        derives from the row id + creation date, so it is unique by PK and
        idempotent. A non-blank stored value (canonical ``JT-...`` or a
        preserved legacy ``QR-...``) is never overwritten here.
        """
        super().save(*args, **kwargs)
        if self.pk and not str(self.request_reference or "").strip():
            from quotes.ticket_references import build_ticket_reference

            self.request_reference = build_ticket_reference(
                self.pk, when=self.created_at
            )
            # Queryset update: bypasses save() (no recursion) and persists
            # even when the caller saved with a narrow ``update_fields``.
            type(self).objects.filter(pk=self.pk).update(
                request_reference=self.request_reference
            )

    @property
    def manager_selection_mode(self):
        snapshot = self.request_snapshot if isinstance(self.request_snapshot, dict) else {}
        assignment = snapshot.get("assignment") if isinstance(snapshot.get("assignment"), dict) else {}
        return (
            assignment.get("manager_selection_mode")
            or snapshot.get("manager_selection_mode")
            or (self.MANAGER_SELECTION_CLIENT_SELECTED if self.assigned_manager_id else "")
        )

    @property
    def ticket_reference(self) -> str:
        """Canonical customer-facing Job Ticket reference (``JT-...``).

        Derived from the stored reference/id without writing; legacy ``QR-...``
        values stay resolvable through :class:`JobTicketReferenceAlias`.
        """
        from quotes.ticket_references import public_reference_for_request

        return public_reference_for_request(self)

    @property
    def ticket_id(self) -> str:
        """Alias of :attr:`ticket_reference` (the public ticket identifier)."""
        return self.ticket_reference

    @property
    def legacy_references(self) -> list[str]:
        """Former public references (``QR-...``) preserved as aliases."""
        from quotes.ticket_references import ticket_aliases_for_request

        return ticket_aliases_for_request(self)

    def get_latest_quote(self):
        """Return the most recent sent/accepted Quote, or None."""
        return self.quotes.filter(
            status__in=[Quote.SENT, Quote.REVISED, Quote.ACCEPTED]
        ).order_by("-sent_at", "-created_at").first()

    def get_latest_response(self):
        return self.quotes.exclude(status=Quote.PENDING).order_by("-created_at", "-id").first()


class JobTicketReferenceAlias(TimeStampedModel):
    """A former public reference for a Job Ticket, preserved forever.

    Canonical references are ``JT-...`` (stored on
    ``QuoteRequest.request_reference``); every legacy ``QR-...`` value issued
    before the rename lives here so old links, SMS, email and printed parcels
    keep resolving to exactly the same ticket. ``reference_key`` is the
    upper-cased reference used for case-insensitive lookup.
    """

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="reference_aliases",
        verbose_name=_("job ticket"),
        help_text=_("The Job Ticket this former reference still resolves to."),
    )
    reference = models.CharField(
        max_length=50,
        verbose_name=_("alias reference"),
        help_text=_("Former public reference (e.g. QR-20260101-0001) preserved as an alias."),
    )
    reference_key = models.CharField(
        max_length=50,
        unique=True,
        verbose_name=_("alias reference key"),
        help_text=_("Upper-cased alias reference used for case-insensitive lookup."),
    )

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = _("job ticket reference alias")
        verbose_name_plural = _("job ticket reference aliases")
        indexes = [
            models.Index(fields=["quote_request"], name="jt_alias_request_idx"),
        ]

    def save(self, *args, **kwargs):
        self.reference = (self.reference or "").strip()
        self.reference_key = (self.reference_key or self.reference or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.reference} -> job ticket #{self.quote_request_id}"


class Quote(TimeStampedModel):
    """
    Shop's priced offer in response to a QuoteRequest. Created by shop; visible to shop and customer.
    Supports revisions: one QuoteRequest can have multiple Quotes (latest is active).
    Lifecycle: sent → accepted | declined | expired | revised.
    """

    PENDING = "pending"
    MODIFIED = "modified"
    SENT = "sent"
    REVISED = "revised"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    DECLINED = "declined"
    EXPIRED = "expired"
    STATUS_CHOICES = [
        (PENDING, "Pending"),
        (MODIFIED, "Modified"),
        (SENT, "Sent"),
        (REVISED, "Revised"),
        (ACCEPTED, "Accepted"),
        (REJECTED, "Rejected"),
        (DECLINED, "Declined"),
        (EXPIRED, "Expired"),
    ]

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="quotes",
        verbose_name=_("quote request"),
        help_text=_("Quote request this offer responds to."),
    )
    shop = models.ForeignKey(
        Shop,
        on_delete=models.CASCADE,
        related_name="quotes",
        verbose_name=_("shop"),
        help_text=_("Shop that sent this quote."),
    )
    production_option = models.ForeignKey(
        "quotes.ProductionOption",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="quotes",
        help_text=_("The sourced production option this quote was built from."),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quotes",
        verbose_name=_("created by"),
        help_text=_("Shop user who created/sent this quote."),
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=PENDING,
        verbose_name=_("status"),
        help_text=_("Shop offer lifecycle: sent → accepted/declined/expired/revised."),
    )
    total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("total"),
        help_text=_("Total price of the quote."),
    )
    sent_to_client_at = models.DateTimeField(null=True, blank=True)
    sent_to_client_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="client_facing_quotes",
    )
    client_quote_status = models.CharField(max_length=32, blank=True, default="")
    pricing_locked_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("pricing locked at"),
        help_text=_("When pricing was locked."),
    )
    sent_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("sent at"),
        help_text=_("When the quote was sent to the customer."),
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("expires at"),
        help_text=_("When the client-facing quote expires."),
    )
    whatsapp_message = models.TextField(
        blank=True,
        default="",
        verbose_name=_("whatsapp message"),
        help_text=_("Message sent via WhatsApp when quote was sent."),
    )
    note = models.TextField(
        blank=True,
        default="",
        verbose_name=_("note"),
        help_text=_("Shop's note to customer (e.g. conditions, clarifications)."),
    )
    turnaround_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("turnaround (days)"),
        help_text=_("Expected turnaround in days (e.g. ready in 3 days)."),
    )
    turnaround_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("turnaround (hours)"),
        help_text=_("Expected turnaround in working hours."),
    )
    estimated_ready_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("estimated ready at"),
        help_text=_("Projected ready datetime based on working hours."),
    )
    human_ready_text = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("human ready text"),
        help_text=_("Human-friendly ready promise shown to customers."),
    )
    turnaround_label = models.CharField(
        max_length=50,
        blank=True,
        default="",
        verbose_name=_("turnaround label"),
        help_text=_("Centralized turnaround label such as Same day or Standard."),
    )
    revision_number = models.PositiveIntegerField(
        default=1,
        verbose_name=_("revision number"),
        help_text=_("Revision count for this quote request (1 = first, 2 = first revision, etc.)."),
    )
    quote_reference = models.CharField(
        max_length=50,
        blank=True,
        default="",
        verbose_name=_("quote reference"),
        help_text=_("Stable shop response reference."),
    )
    response_snapshot = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("response snapshot"),
        help_text=_("Frozen response payload for PDF/share rendering."),
    )
    revised_pricing_snapshot = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("revised pricing snapshot"),
        help_text=_("Frozen revised pricing payload for this response."),
    )
    accepted_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("accepted at"),
        help_text=_("When the client accepted this quote."),
    )
    rejected_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("rejected at"),
        help_text=_("When the client rejected or did not select this quote."),
    )
    rejection_reason = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("rejection reason"),
        help_text=_("Short client rejection reason or not-selected reason."),
    )
    rejection_message = models.TextField(
        blank=True,
        default="",
        verbose_name=_("rejection message"),
        help_text=_("Optional detailed rejection message from the client."),
    )

    class Meta:
        ordering = ["-sent_at", "-created_at"]
        verbose_name = _("shop quote")
        verbose_name_plural = _("shop quotes")
        indexes = [
            models.Index(fields=["shop", "status"], name="quote_shop_status_idx"),
            models.Index(fields=["quote_request", "-created_at"], name="quote_req_created_idx"),
        ]

    def __str__(self):
        return f"Quote #{self.id} for Request #{self.quote_request_id} ({self.status})"

    def is_terminal_status(self) -> bool:
        return self.status in {QuoteOfferStatus.ACCEPTED, QuoteOfferStatus.REJECTED}

    @property
    def is_expired(self) -> bool:
        return bool(self.expires_at and timezone.now() > self.expires_at)

    @property
    def financials(self):
        return getattr(self, "financial_split", None)


class ProductionOption(TimeStampedModel):
    """Manager/broker/admin sourced shop production option before a quote is sent."""

    CANDIDATE = "candidate"
    SELECTED = "selected"
    REJECTED = "rejected"
    STATUS_CHOICES = [
        (CANDIDATE, "Candidate"),
        (SELECTED, "Selected"),
        (REJECTED, "Rejected"),
    ]

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="production_options",
    )
    shop = models.ForeignKey(
        Shop,
        on_delete=models.PROTECT,
        related_name="production_options",
    )
    production_cost = models.DecimalField(max_digits=12, decimal_places=2)
    estimated_turnaround_hours = models.PositiveIntegerField(null=True, blank=True)
    capacity_status = models.CharField(max_length=40, blank=True, default="")
    score = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=CANDIDATE)
    pricing_snapshot = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_production_options",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("production option")
        verbose_name_plural = _("production options")

    def __str__(self):
        return f"Production option #{self.id} for request #{self.quote_request_id}"

    def clean(self):
        super().clean()
        if self.production_cost <= 0:
            raise ValidationError({"production_cost": _("Production cost must be greater than zero.")})


class QuoteFinancialSplit(models.Model):
    """Immutable financial snapshot for a quote."""

    quote = models.OneToOneField(
        Quote,
        on_delete=models.CASCADE,
        related_name="financial_split",
    )
    policy_used = models.ForeignKey(
        "pricing.PlatformFeePolicy",
        on_delete=models.PROTECT,
        related_name="quote_splits",
    )
    production_option = models.ForeignKey(
        ProductionOption,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="financial_splits",
    )
    production_cost = models.DecimalField(max_digits=12, decimal_places=2)
    manager_markup = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    production_fee_component = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    markup_fee_component = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    broker_client_price = models.DecimalField(max_digits=12, decimal_places=2)
    gross_margin = models.DecimalField(max_digits=12, decimal_places=2)
    printer_side_fee = models.DecimalField(max_digits=12, decimal_places=2)
    broker_margin_fee = models.DecimalField(max_digits=12, decimal_places=2)
    printy_fee = models.DecimalField(max_digits=12, decimal_places=2)
    fee_waived = models.BooleanField(
        default=False,
        help_text=(
            "Frozen at quote time: the manager-side Printy fee is waived because the "
            "quote's manager is the client's origin manager. Never recomputed."
        ),
    )
    shop_payout = models.DecimalField(max_digits=12, decimal_places=2)
    manager_payout = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    broker_payout = models.DecimalField(max_digits=12, decimal_places=2)
    client_total = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="KES")
    pricing_tier = models.CharField(max_length=40, default="legacy")
    applied_policy_version = models.CharField(max_length=40, default="printy-fees-v1")
    max_allowed_client_price = models.DecimalField(max_digits=12, decimal_places=2)
    applied_markup_multiple = models.DecimalField(max_digits=8, decimal_places=4)
    calculated_at = models.DateTimeField(auto_now_add=True)
    locked = models.BooleanField(default=False)

    class Meta:
        ordering = ["-calculated_at"]
        verbose_name = _("quote financial split")
        verbose_name_plural = _("quote financial splits")

    def __str__(self):
        return f"Financial split for quote #{self.quote_id}"

    def clean(self):
        super().clean()
        errors = {}
        if self.production_cost < 0:
            errors["production_cost"] = _("Production cost cannot be negative.")
        if self.manager_markup < 0:
            errors["manager_markup"] = _("Manager markup cannot be negative.")
        if self.broker_client_price < self.production_cost:
            errors["broker_client_price"] = _("Broker client price cannot be below production cost.")
        if self.broker_client_price > self.max_allowed_client_price:
            errors["broker_client_price"] = _("Broker client price exceeds the policy cap.")
        if self.broker_payout < 0:
            errors["broker_payout"] = _("Broker payout cannot be negative.")
        if self.client_total < self.production_cost:
            errors["client_total"] = _("Client total cannot be below production cost.")
        if (
            self.production_option_id
            and self.quote_id
            and self.production_option.quote_request_id != self.quote.quote_request_id
        ):
            errors["production_option"] = _("Production option must belong to the quote request.")
        if errors:
            raise ValidationError(errors)


class QuoteRequestMessage(TimeStampedModel):
    """
    Transitional model kept because it is the single persistent message store
    used by the live client/shop inboxes. Do NOT create a second message model.

    Stage-scoped managed-job messages reuse this table through ``managed_job``,
    ``stage`` and ``visibility``; legacy quote messages leave those fields empty.
    """

    class SenderRole(models.TextChoices):
        CLIENT = "client", "Client"
        SHOP = "shop", "Shop"
        MANAGER = "manager", "Manager"
        PRINTER = "printer", "Printer"
        SYSTEM = "system", "System"

    class MessageKind(models.TextChoices):
        STATUS = "status", "Status update"
        QUESTION = "question", "Question"
        REPLY = "reply", "Reply"
        REJECTION = "rejection", "Rejection"
        QUOTE = "quote", "Quote"
        NOTE = "note", "Note"

    class RecipientRole(models.TextChoices):
        CLIENT = "client", "Client"
        SHOP_OWNER = "shop_owner", "Shop owner"
        MANAGER = "manager", "Manager"
        PRINTER = "printer", "Printer"
        ADMIN = "admin", "Admin"
        SYSTEM = "system", "System"

    class JobVisibility(models.TextChoices):
        CLIENT_MANAGER = "client_manager", "Client ↔ manager"
        MANAGER_PRINTER = "manager_printer", "Manager ↔ printer"

    class MessageType(models.TextChoices):
        QUOTE_REQUEST_CREATED = "quote_request_created", "Quote request created"
        QUOTE_RESPONSE_SENT = "quote_response_sent", "Quote response sent"
        QUOTE_QUESTION = "quote_question", "Quote question"
        QUOTE_ACCEPTED = "quote_accepted", "Quote accepted"
        QUOTE_REJECTED = "quote_rejected", "Quote rejected"
        QUOTE_CONVERSATION = "quote_conversation", "Quote conversation"
        SYSTEM_NOTICE = "system_notice", "System notice"
        EMAIL_DELIVERY_FAILED = "email_delivery_failed", "Email delivery failed"

    class ConversationType(models.TextChoices):
        CLIENT_QUESTION = "client_question", "Client question"
        CLIENT_COUNTER_OFFER = "client_counter_offer", "Client counter offer"
        CLIENT_CHANGE_REQUEST = "client_change_request", "Client change request"
        CLIENT_FILE_UPDATE = "client_file_update", "Client file update"
        SHOP_REPLY = "shop_reply", "Shop reply"
        SYSTEM_UPDATE = "system_update", "System update"

    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"

    class EmailStatus(models.TextChoices):
        NOT_SENT = "not_sent", "Not sent"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        BOUNCED = "bounced", "Bounced"

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="messages",
        verbose_name=_("quote request"),
        help_text=_("Quote request this thread message belongs to."),
    )
    quote = models.ForeignKey(
        "Quote",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
        verbose_name=_("shop quote"),
        help_text=_("Optional linked quote revision for this message."),
    )
    managed_job = models.ForeignKey(
        "jobs.ManagedJob",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="stage_messages",
        verbose_name=_("managed job"),
        help_text=_("Managed job this stage-scoped message belongs to."),
    )
    stage = models.CharField(
        max_length=32,
        blank=True,
        default="",
        verbose_name=_("job stage"),
        help_text=_("Canonical managed-job stage key this message belongs to."),
    )
    visibility = models.CharField(
        max_length=24,
        choices=JobVisibility.choices,
        blank=True,
        default="",
        verbose_name=_("job visibility"),
        help_text=_("Which job conversation this message belongs to."),
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_request_messages",
        verbose_name=_("sender"),
        help_text=_("User who sent this message."),
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="received_quote_request_messages",
        verbose_name=_("recipient"),
        help_text=_("User who should see this inbox message."),
    )
    shop = models.ForeignKey(
        Shop,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_request_messages",
        verbose_name=_("shop"),
        help_text=_("Shop this message belongs to."),
    )
    recipient_email = models.EmailField(
        blank=True,
        verbose_name=_("recipient email"),
        help_text=_("Email copy recipient, if applicable."),
    )
    sender_role = models.CharField(
        max_length=20,
        choices=SenderRole.choices,
        default=SenderRole.SYSTEM,
        verbose_name=_("sender role"),
        help_text=_("Whether this message came from the client, shop, or system."),
    )
    recipient_role = models.CharField(
        max_length=20,
        choices=RecipientRole.choices,
        default=RecipientRole.SYSTEM,
        verbose_name=_("recipient role"),
        help_text=_("Who this message is intended for."),
    )
    message_kind = models.CharField(
        max_length=20,
        choices=MessageKind.choices,
        default=MessageKind.NOTE,
        verbose_name=_("message kind"),
        help_text=_("Thread message classification for UI timelines."),
    )
    message_type = models.CharField(
        max_length=40,
        choices=MessageType.choices,
        default=MessageType.SYSTEM_NOTICE,
        verbose_name=_("message type"),
        help_text=_("Normalized message event type for inbox/outbox."),
    )
    direction = models.CharField(
        max_length=20,
        choices=Direction.choices,
        default=Direction.INBOUND,
        verbose_name=_("direction"),
        help_text=_("Inbox/outbox direction for the receiving user."),
    )
    subject = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("subject"),
        help_text=_("Short subject line for message lists."),
    )
    body = models.TextField(
        blank=True,
        default="",
        verbose_name=_("body"),
        help_text=_("Visible thread message body."),
    )
    conversation_type = models.CharField(
        max_length=40,
        choices=ConversationType.choices,
        blank=True,
        default="",
        verbose_name=_("conversation type"),
        help_text=_("Structured quote conversation type for negotiation and follow-up messages."),
    )
    proposed_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("proposed price"),
        help_text=_("Optional proposed price in a conversation message."),
    )
    proposed_turnaround = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("proposed turnaround"),
        help_text=_("Optional proposed turnaround text in a conversation message."),
    )
    proposed_quantity = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("proposed quantity"),
        help_text=_("Optional proposed quantity in a conversation message."),
    )
    proposed_material = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("proposed material"),
        help_text=_("Optional proposed material in a conversation message."),
    )
    proposed_gsm = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name=_("proposed gsm"),
        help_text=_("Optional proposed gsm in a conversation message."),
    )
    proposed_size = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("proposed size"),
        help_text=_("Optional proposed size in a conversation message."),
    )
    proposed_finishing = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("proposed finishing"),
        help_text=_("Optional proposed finishing selections in a conversation message."),
    )
    read_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("read at"),
        help_text=_("When the recipient opened this message."),
    )
    sent_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("sent at"),
        help_text=_("When the message event was emitted."),
    )
    email_sent = models.BooleanField(
        default=False,
        verbose_name=_("email sent"),
        help_text=_("Whether an email copy was sent successfully."),
    )
    email_status = models.CharField(
        max_length=20,
        choices=EmailStatus.choices,
        default=EmailStatus.NOT_SENT,
        verbose_name=_("email status"),
        help_text=_("Delivery state for the optional email copy."),
    )
    email_error = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("email error"),
        help_text=_("Safe delivery error summary."),
    )
    metadata = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("metadata"),
        help_text=_("Optional structured metadata for timeline rendering."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        ordering = ["created_at", "id"]
        verbose_name = _("quote request message")
        verbose_name_plural = _("quote request messages")
        indexes = [
            models.Index(fields=["recipient", "read_at"], name="qmsg_recipient_read_idx"),
            models.Index(fields=["quote_request", "direction"], name="qmsg_request_direction_idx"),
            models.Index(fields=["shop", "recipient_role"], name="qmsg_shop_role_idx"),
        ]

    def __str__(self):
        return f"{self.get_sender_role_display()} message for request #{self.quote_request_id}"


class EmailOutbox(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        PERMANENTLY_FAILED = "permanently_failed", "Permanently failed"

    MAX_ATTEMPTS = 5

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_outbox_entries",
        verbose_name=_("recipient"),
    )
    recipient_email = models.EmailField(verbose_name=_("recipient email"))
    subject = models.CharField(max_length=255, verbose_name=_("subject"))
    body = models.TextField(blank=True, default="", verbose_name=_("text body"))
    html_body = models.TextField(blank=True, default="", verbose_name=_("html body"))
    text_template = models.CharField(max_length=255, blank=True, default="", verbose_name=_("text template"))
    html_template = models.CharField(max_length=255, blank=True, default="", verbose_name=_("html template"))
    context = models.JSONField(default=dict, blank=True, verbose_name=_("template context"))
    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_outbox_entries",
        verbose_name=_("quote request"),
    )
    quote = models.ForeignKey(
        "Quote",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_outbox_entries",
        verbose_name=_("quote"),
    )
    message = models.ForeignKey(
        QuoteRequestMessage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_outbox_entries",
        verbose_name=_("quote message"),
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
        verbose_name=_("status"),
    )
    attempts_count = models.PositiveSmallIntegerField(default=0, verbose_name=_("attempts count"))
    last_error = models.CharField(max_length=255, blank=True, default="", verbose_name=_("last error"))
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name=_("sent at"))

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = _("email outbox entry")
        verbose_name_plural = _("email outbox entries")
        indexes = [
            models.Index(fields=["status", "attempts_count", "created_at"], name="email_outbox_ready_idx"),
            models.Index(fields=["message"], name="email_outbox_message_idx"),
        ]

    def __str__(self):
        return f"Email to {self.recipient_email} ({self.status})"


class ManagerAssignmentDelivery(TimeStampedModel):
    """Delivery log for manager assignment alerts (law 42-44).

    One row per channel (email/SMS) per assignment, idempotent on
    ``idempotency_key``. Stores no message body and no client contact
    details - the recipient is the manager's own email/phone. Email rows
    link the EmailOutbox entry that carries the message; SMS rows record
    the provider outcome directly.
    """

    class Channel(models.TextChoices):
        EMAIL = "email", _("Email")
        SMS = "sms", _("SMS")

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="assignment_deliveries",
        verbose_name=_("quote request"),
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="manager_assignment_deliveries",
        verbose_name=_("manager"),
    )
    channel = models.CharField(
        max_length=16,
        choices=Channel.choices,
        verbose_name=_("channel"),
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
        verbose_name=_("status"),
    )
    provider = models.CharField(max_length=64, blank=True, default="", verbose_name=_("provider"))
    recipient = models.CharField(max_length=255, blank=True, default="", verbose_name=_("recipient"))
    provider_message_id = models.CharField(
        max_length=128, blank=True, default="", verbose_name=_("provider message id")
    )
    error = models.CharField(max_length=255, blank=True, default="", verbose_name=_("error"))
    email_outbox = models.ForeignKey(
        EmailOutbox,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assignment_deliveries",
        verbose_name=_("email outbox entry"),
    )
    idempotency_key = models.CharField(
        max_length=128, unique=True, verbose_name=_("idempotency key")
    )
    attempted_at = models.DateTimeField(null=True, blank=True, verbose_name=_("attempted at"))
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name=_("sent at"))

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = _("manager assignment delivery")
        verbose_name_plural = _("manager assignment deliveries")
        indexes = [
            models.Index(fields=["quote_request", "channel"], name="mgr_assign_deliv_qr_chan_idx"),
            models.Index(fields=["manager", "status"], name="mgr_assign_deliv_status_idx"),
        ]

    def __str__(self):
        return f"{self.channel} to manager {self.manager_id} for request {self.quote_request_id} ({self.status})"


class ManagerCalculatorQuote(TimeStampedModel):
    """A manager-priced calculator quote sent to a client (law 45-48).

    The money is stored separately (printer price / markup / Printy fee /
    client price); the underlying Quote + QuoteFinancialSplit carry the
    same numbers through the existing escrow/payment flow. The public
    token is stored only as a SHA-256 hash - the plaintext is returned
    once at send time. Editing a sent quote creates a new version row;
    the old row is superseded and its token answers "updated".
    """

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        SENT = "sent", _("Sent")
        VIEWED = "viewed", _("Viewed")
        ACCEPTED = "accepted", _("Accepted")
        PAID = "paid", _("Paid")
        EXPIRED = "expired", _("Expired")
        SUPERSEDED = "superseded", _("Superseded")
        VOIDED = "voided", _("Voided")

    class MarkupKind(models.TextChoices):
        PERCENT = "percent", _("Percent")
        FIXED = "fixed", _("Fixed amount")

    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="manager_calculator_quotes",
        verbose_name=_("manager"),
    )
    shop = models.ForeignKey(
        Shop,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manager_calculator_quotes",
        verbose_name=_("shop"),
    )
    quote_request = models.OneToOneField(
        QuoteRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manager_calculator_quote",
        verbose_name=_("quote request"),
    )
    quote = models.OneToOneField(
        "Quote",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manager_calculator_quote",
        verbose_name=_("quote"),
    )
    client_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manager_calculator_quotes_received",
        verbose_name=_("client"),
    )
    client_name = models.CharField(max_length=255, blank=True, default="", verbose_name=_("client name"))
    client_phone_normalized = models.CharField(
        max_length=16, blank=True, default="", db_index=True, verbose_name=_("client phone (normalized)")
    )
    client_email = models.EmailField(blank=True, default="", db_index=True, verbose_name=_("client email"))
    note = models.TextField(blank=True, default="", verbose_name=_("note"))
    ready_by = models.DateTimeField(null=True, blank=True, verbose_name=_("ready by"))
    spec_snapshot = models.JSONField(default=dict, blank=True, verbose_name=_("spec snapshot"))
    pricing_snapshot = models.JSONField(default=dict, blank=True, verbose_name=_("pricing snapshot"))
    printer_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    markup_kind = models.CharField(
        max_length=16, choices=MarkupKind.choices, default=MarkupKind.PERCENT, verbose_name=_("markup kind")
    )
    markup_value = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    markup_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    printy_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    client_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    fee_waived = models.BooleanField(default=False)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.DRAFT, db_index=True, verbose_name=_("status")
    )
    token_hash = models.CharField(max_length=64, blank=True, default="", unique=True, verbose_name=_("token hash"))
    version = models.PositiveSmallIntegerField(default=1)
    previous_version = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="next_versions",
        verbose_name=_("previous version"),
    )
    expires_at = models.DateTimeField(null=True, blank=True, verbose_name=_("expires at"))
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name=_("sent at"))
    viewed_at = models.DateTimeField(null=True, blank=True, verbose_name=_("viewed at"))
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name=_("accepted at"))
    paid_at = models.DateTimeField(null=True, blank=True, verbose_name=_("paid at"))
    expired_at = models.DateTimeField(null=True, blank=True, verbose_name=_("expired at"))
    superseded_at = models.DateTimeField(null=True, blank=True, verbose_name=_("superseded at"))

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = _("manager calculator quote")
        verbose_name_plural = _("manager calculator quotes")
        indexes = [
            models.Index(fields=["manager", "status"], name="mgr_calc_quote_mgr_status_idx"),
            models.Index(fields=["client_phone_normalized"], name="mgr_calc_quote_phone_idx"),
        ]

    def __str__(self):
        return f"Calculator quote #{self.id} ({self.status}) for manager {self.manager_id}"


class ManagerCalculatorQuoteAuditLog(TimeStampedModel):
    """Append-only audit trail for manager calculator quotes (law 48)."""

    quote = models.ForeignKey(
        ManagerCalculatorQuote,
        on_delete=models.CASCADE,
        related_name="audit_logs",
        verbose_name=_("quote"),
    )
    event = models.CharField(max_length=32, db_index=True, verbose_name=_("event"))
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manager_calculator_quote_audit_logs",
        verbose_name=_("actor"),
    )
    metadata = models.JSONField(default=dict, blank=True, verbose_name=_("metadata"))

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = _("manager calculator quote audit log")
        verbose_name_plural = _("manager calculator quote audit logs")

    def __str__(self):
        return f"{self.event} on calculator quote {self.quote_id}"


class QuoteItem(TimeStampedModel):
    """Single item in a quote. Stores direct FK refs to chosen resources.
    Supports PRODUCT (catalog) and CUSTOM (client-specified) items."""

    ITEM_TYPE_CHOICES = [
        ("PRODUCT", "Product"),
        ("CUSTOM", "Custom"),
    ]
    PRICING_MODE_CHOICES = [
        ("SHEET", "Sheet"),
        ("LARGE_FORMAT", "Large Format"),
    ]
    SIDES_CHOICES = [
        ("SIMPLEX", "Simplex"),
        ("DUPLEX", "Duplex"),
    ]
    COLOR_MODE_CHOICES = [
        ("BW", "Black & White"),
        ("COLOR", "Color"),
    ]

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name=_("quote request"),
        help_text=_("Quote request this item belongs to."),
    )
    quote = models.ForeignKey(
        "Quote",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="items",
        verbose_name=_("shop quote"),
        help_text=_("Shop quote this item is priced in (set when shop prices)."),
    )
    item_type = models.CharField(
        max_length=20,
        choices=ITEM_TYPE_CHOICES,
        default="PRODUCT",
        verbose_name=_("item type"),
        help_text=_("PRODUCT = catalog product; CUSTOM = client-specified."),
    )
    title = models.CharField(
        max_length=120,
        blank=True,
        default="",
        verbose_name=_("title"),
        help_text=_("Display title; required for CUSTOM items."),
    )
    spec_text = models.TextField(
        blank=True,
        default="",
        verbose_name=_("spec text"),
        help_text=_("Free-text spec from client (e.g. dimensions, qty)."),
    )
    has_artwork = models.BooleanField(
        default=False,
        verbose_name=_("has artwork"),
        help_text=_("If true, design service defaults off (client provides art)."),
    )
    product = models.ForeignKey(
        "catalog.Product",
        on_delete=models.SET_NULL,
        related_name="quote_items",
        null=True,
        blank=True,
        verbose_name=_("product"),
        help_text=_("Product for this quote item (required for PRODUCT type)."),
    )
    quantity = models.PositiveIntegerField(
        default=1,
        verbose_name=_("quantity"),
        help_text=_("Quantity ordered."),
    )
    pricing_mode = models.CharField(
        max_length=20,
        choices=PRICING_MODE_CHOICES,
        blank=True,
        default="",
        verbose_name=_("pricing mode"),
        help_text=_("Sheet or large format pricing."),
    )

    # SHEET: paper required
    paper = models.ForeignKey(
        "inventory.Paper",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_items",
        verbose_name=_("paper"),
        help_text=_("Paper for sheet printing (required for SHEET mode)."),
    )
    # LARGE_FORMAT: material + dims required
    chosen_width_mm = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("chosen width (mm)"),
        help_text=_("Chosen width in millimeters for large format."),
    )
    chosen_height_mm = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("chosen height (mm)"),
        help_text=_("Chosen height in millimeters for large format."),
    )

    sides = models.CharField(
        max_length=10,
        choices=SIDES_CHOICES,
        blank=True,
        default="",
        verbose_name=_("sides"),
        help_text=_("Simplex (1-sided) or duplex (2-sided)."),
    )
    color_mode = models.CharField(
        max_length=10,
        choices=COLOR_MODE_CHOICES,
        blank=True,
        default="",
        verbose_name=_("color mode"),
        help_text=_("Black & white or color."),
    )
    machine = models.ForeignKey(
        "inventory.Machine",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_items",
        verbose_name=_("machine"),
        help_text=_("Machine to use for printing."),
    )

    special_instructions = models.TextField(
        blank=True,
        default="",
        verbose_name=_("special instructions"),
        help_text=_("Special instructions for this item."),
    )
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("unit price"),
        help_text=_(
            "Calculated: line_total/quantity. SHEET: paper + PrintingRate; LARGE_FORMAT: material×area. "
            "If 0, fill QuoteItem.paper (+ machine+sides+color) or material+chosen_width+height."
        ),
    )
    line_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("line total"),
        help_text=_(
            "Calculated on save. SHEET: paper.selling_price×sheets + PrintingRate×sheets + finishing. "
            "LARGE_FORMAT: material.selling_price×area_sqm + finishing."
        ),
    )
    pricing_snapshot = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("pricing snapshot"),
        help_text=_(
            "Full pricing breakdown at computation time. Stores imposition_count, sheets_needed, "
            "area_m2, paper_cost, print_cost, finishing_total, services_total, and line items."
        ),
    )
    pricing_locked_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("pricing locked at"),
        help_text=_("When this item was priced."),
    )
    item_spec_snapshot = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("item spec snapshot"),
        help_text=_(
            "Frozen snapshot of buyer choices at add-to-quote time. "
            "Never mutates the source product template."
        ),
    )
    needs_review = models.BooleanField(
        default=False,
        verbose_name=_("needs review"),
        help_text=_(
            "True when pricing cannot be calculated (missing setup). "
            "Item is saved; seller reviews and prices manually."
        ),
    )

    # ------------------------------------------------------------------
    # Booklet summary fields (null-safe; flat jobs leave these blank)
    # ------------------------------------------------------------------
    input_pages = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("input pages"),
        help_text=_("Raw page count as entered by the buyer (before normalisation)."),
    )
    normalized_pages = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("normalized pages"),
        help_text=_(
            "Page count rounded up to the nearest booklet_page_multiple. "
            "Stored so pricing components can reference it without re-computing."
        ),
    )
    binding_type = models.CharField(
        max_length=20,
        choices=[
            ("SADDLE_STITCH", "Saddle Stitch"),
            ("PERFECT_BIND", "Perfect Bind"),
        ],
        blank=True,
        default="",
        verbose_name=_("binding type"),
        help_text=_("Binding method chosen for this booklet item. Blank for flat jobs."),
    )

    class Meta:
        ordering = ["pk"]
        verbose_name = _("quote item")
        verbose_name_plural = _("quote items")

    @property
    def has_booklet_structure(self) -> bool:
        """True when this item carries booklet page data (cover + insert components expected)."""
        return self.normalized_pages is not None

    def __str__(self):
        if self.item_type == "PRODUCT" and self.product_id:
            name = self.product.name
        elif self.title:
            name = self.title
        else:
            name = "Item"
        return f"{name} x{self.quantity}"


class QuoteItemFinishing(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    quote_item = models.ForeignKey(
        QuoteItem,
        on_delete=models.CASCADE,
        related_name="finishings",
        verbose_name=_("quote item"),
        help_text=_("Quote item this finishing applies to."),
    )
    finishing_rate = models.ForeignKey(
        "pricing.FinishingRate",
        on_delete=models.CASCADE,
        related_name="quote_item_finishings",
        verbose_name=_("finishing rate"),
        help_text=_("Finishing rate for this item."),
    )
    coverage_qty = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        null=True,
        blank=True,
        verbose_name=_("coverage quantity"),
        help_text=_("Quantity of finishing applied."),
    )
    price_override = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("price override"),
        help_text=_("Optional override for the finishing price."),
    )
    apply_to_sides = models.CharField(
        max_length=10,
        choices=[
            ("SINGLE", "Single-sided"),
            ("DOUBLE", "Double-sided"),
            ("BOTH", "Both (follows print)"),
        ],
        default="BOTH",
        blank=True,
        verbose_name=_("apply to sides"),
        help_text=_("Single-sided, double-sided, or both (uses print sides)."),
    )
    selected_side = models.CharField(
        max_length=10,
        choices=[
            ("front", "Front"),
            ("back", "Back"),
            ("both", "Both"),
        ],
        default="both",
        verbose_name=_("selected side"),
        help_text=_("Explicit selected finishing side for preview and pricing."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        verbose_name = _("quote item finishing")
        verbose_name_plural = _("quote item finishings")
        constraints = [
            models.UniqueConstraint(
                fields=["quote_item", "finishing_rate"],
                name="unique_quote_item_finishing",
            )
        ]

    def __str__(self):
        return f"{self.quote_item} - {self.finishing_rate.name}"


class CalculatorDraft(TimeStampedModel):
    """Saved calculator draft owned by a client before shop requests are sent."""

    INTAKE_MODE_DIRECT_SHOP = "direct_shop"

    class Status(models.TextChoices):
        DRAFT = CalculatorDraftStatus.DRAFT, "Draft"
        SENT = CalculatorDraftStatus.SENT, "Sent"
        ARCHIVED = CalculatorDraftStatus.ARCHIVED, "Archived"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="calculator_drafts_v2",
    )
    guest_session_key = models.CharField(max_length=64, blank=True, default="", db_index=True)
    selected_product = models.ForeignKey(
        "catalog.Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="saved_calculator_drafts",
    )
    source_job = models.ForeignKey(
        "jobs.ManagedJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reorder_calculator_drafts",
    )
    direct_intake_shop = models.ForeignKey(
        Shop,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="direct_intake_calculator_drafts",
    )
    intake_mode = models.CharField(max_length=32, blank=True, default="", db_index=True)
    title = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    calculator_context = models.CharField(
        max_length=32,
        choices=CalculatorDraftContext.choices,
        default=CalculatorDraftContext.PUBLIC_GUEST,
    )
    intent = models.CharField(
        max_length=32,
        choices=CalculatorDraftIntent.choices,
        default=CalculatorDraftIntent.PUBLIC_PREVIEW,
    )
    draft_reference = models.CharField(max_length=50, blank=True, default="")
    custom_product_snapshot = models.JSONField(null=True, blank=True)
    calculator_inputs_snapshot = models.JSONField()
    pricing_snapshot = models.JSONField(default=dict, blank=True)
    request_details_snapshot = models.JSONField(null=True, blank=True)
    artwork_token = models.CharField(max_length=64, blank=True, default="")
    artwork_filename = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-updated_at", "-created_at"]
        verbose_name = _("quote draft")
        verbose_name_plural = _("quote drafts")

    def __str__(self):
        return self.title or self.draft_reference or f"Draft #{self.pk}"

    def can_send(self) -> bool:
        return self.status == CalculatorDraftStatus.DRAFT


class QuoteItemComponent(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    COMPONENT_TYPE_CHOICES = [
        ("BODY", _("Body")),
        ("COVER", _("Cover")),
        ("INSERT", _("Insert")),
    ]

    quote_item = models.ForeignKey(
        QuoteItem,
        on_delete=models.CASCADE,
        related_name="components",
        verbose_name=_("quote item"),
        help_text=_("Quote item this component belongs to."),
    )
    component_type = models.CharField(
        max_length=20,
        choices=COMPONENT_TYPE_CHOICES,
        default="BODY",
        verbose_name=_("component type"),
        help_text=_("BODY = single-part; COVER/INSERT = booklet parts."),
    )
    display_order = models.PositiveIntegerField(
        default=0,
        verbose_name=_("display order"),
        help_text=_("Order for display (lower = first)."),
    )
    paper = models.ForeignKey(
        "inventory.Paper",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_item_components",
        verbose_name=_("paper"),
        help_text=_("Paper for SHEET mode."),
    )
    chosen_width_mm = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("chosen width (mm)"),
    )
    chosen_height_mm = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("chosen height (mm)"),
    )
    sides = models.CharField(
        max_length=10,
        choices=QuoteItem.SIDES_CHOICES,
        blank=True,
        default="",
        verbose_name=_("sides"),
    )
    color_mode = models.CharField(
        max_length=10,
        choices=QuoteItem.COLOR_MODE_CHOICES,
        blank=True,
        default="",
        verbose_name=_("color mode"),
    )
    pages = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("pages"),
        help_text=_(
            "Page count for this component. "
            "COVER = typically 4; INSERT = normalized_pages − 4. "
            "Null for flat (BODY) components."
        ),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        ordering = ["quote_item", "display_order", "pk"]
        verbose_name = _("quote item component")
        verbose_name_plural = _("quote item components")

    def __str__(self):
        return f"{self.quote_item} – {self.get_component_type_display()}"


class QuoteRequestService(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="services",
        verbose_name=_("quote request"),
        help_text=_("Quote request this service applies to."),
    )
    is_selected = models.BooleanField(
        default=False,
        verbose_name=_("is selected"),
        help_text=_("Pickup=false, Delivery=true."),
    )
    distance_km = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("distance (km)"),
        help_text=_("Distance for TIERED_DISTANCE. Seller can set later."),
    )
    price_override = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("price override"),
        help_text=_("Seller override (e.g. negotiated delivery)."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        verbose_name = _("quote request service")
        verbose_name_plural = _("quote request services")

    def __str__(self):
        return f"Service for {self.quote_request}"


class QuoteShareLink(TimeStampedModel):
    """Shareable link for a shop quote. Token is unguessable; optional expiry."""

    quote = models.ForeignKey(
        Quote,
        on_delete=models.CASCADE,
        related_name="share_links",
        verbose_name=_("shop quote"),
        help_text=_("Shop quote this share link points to."),
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        verbose_name=_("token"),
        help_text=_("URL-safe random token for public access."),
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("expires at"),
        help_text=_("Optional expiry. Null = no expiry."),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_share_links",
        verbose_name=_("created by"),
        help_text=_("User who created this share link."),
    )

    class Meta:
        verbose_name = _("quote share link")
        verbose_name_plural = _("quote share links")

    def __str__(self):
        return f"Share #{self.id} → Quote #{self.quote_id}"


class QuoteRequestAttachment(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="attachments",
        verbose_name=_("quote request"),
    )
    file = models.FileField(
        upload_to="quote_requests/%Y/%m/",
        verbose_name=_("file"),
        help_text=_("Uploaded file (artwork, spec, etc.)."),
    )
    name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("name"),
        help_text=_("Optional display name for the file."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        verbose_name = _("quote request attachment")
        verbose_name_plural = _("quote request attachments")

    def __str__(self):
        return self.name or self.file.name


def pending_artwork_upload_to(instance, filename):
    session_key = getattr(instance, "session_key", "") or "guest"
    return f"pending_artwork/{session_key}/{filename}"


class PendingArtworkUpload(TimeStampedModel):
    """Temporary guest artwork upload linked by unguessable token."""

    token = models.CharField(max_length=64, unique=True, db_index=True)
    session_key = models.CharField(max_length=64, db_index=True)
    file = models.FileField(upload_to=pending_artwork_upload_to, verbose_name=_("file"))
    original_filename = models.CharField(max_length=255, blank=True, default="")
    file_size = models.BigIntegerField(default=0)
    content_type = models.CharField(max_length=100, blank=True, default="")
    expires_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True, blank=True)
    claimed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_pending_artwork",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("pending artwork upload")
        verbose_name_plural = _("pending artwork uploads")
        indexes = [
            models.Index(fields=["session_key", "expires_at"], name="pending_art_exp_idx"),
        ]

    def __str__(self):
        return self.original_filename or self.token


class QuoteAttachment(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    quote = models.ForeignKey(
        Quote,
        on_delete=models.CASCADE,
        related_name="attachments",
        verbose_name=_("shop quote"),
    )
    file = models.FileField(
        upload_to="quotes/%Y/%m/",
        verbose_name=_("file"),
        help_text=_("Uploaded file (proof, revised spec, etc.)."),
    )
    name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("name"),
        help_text=_("Optional display name for the file."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        verbose_name = _("shop quote attachment")
        verbose_name_plural = _("shop quote attachments")

    def __str__(self):
        return self.name or self.file.name


class QuoteItemAttachment(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    quote_item = models.ForeignKey(
        QuoteItem,
        on_delete=models.CASCADE,
        related_name="attachments",
        verbose_name=_("quote item"),
    )
    file = models.ImageField(
        upload_to="quote_item_attachments/%Y/%m/",
        verbose_name=_("file"),
        help_text=_("Uploaded reference image for this quote item."),
    )
    name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("name"),
        help_text=_("Optional display name for the image."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        verbose_name = _("quote item attachment")
        verbose_name_plural = _("quote item attachments")

    def __str__(self):
        return self.name or self.file.name


class QuoteItemService(TimeStampedModel):
    """
    DEPRECATED: transitional model kept only to satisfy legacy code.
    Scheduled for removal in Batch 4.
    Do NOT add new fields, FKs, or features to this model.
    """

    quote_item = models.ForeignKey(
        QuoteItem,
        on_delete=models.CASCADE,
        related_name="services",
        verbose_name=_("quote item"),
        help_text=_("Quote item this service applies to."),
    )
    is_selected = models.BooleanField(
        default=False,
        verbose_name=_("is selected"),
        help_text=_("I need design help."),
    )
    price_override = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("price override"),
        help_text=_("Seller override (negotiable)."),
    )
    note = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("note"),
        help_text=_("Optional note."),
    )

    class Meta:
        # Transitional: exits as marked in the class docstring.
        verbose_name = _("quote item service")
        verbose_name_plural = _("quote item services")

    def __str__(self):
        return f"Service for {self.quote_item}"


class QuoteOverrideField(models.TextChoices):
    """Fields a manager/production actor may override on a quote request."""

    SPOILAGE = "spoilage", "Spoilage"
    PAPER_SUBSTITUTION = "paper_substitution", "Paper substitution"
    MARKUP = "markup", "Markup"
    SHEET_COUNT = "sheet_count", "Sheet count"


# Override fields that change the price the buyer sees. When one of these is
# recorded on an unsent quote the buyer view is flagged price_updated (law 2.3).
BUYER_PRICE_OVERRIDE_FIELDS = frozenset(
    {QuoteOverrideField.MARKUP, QuoteOverrideField.PAPER_SUBSTITUTION}
)


class QuoteOverride(TimeStampedModel):
    """Stored override record on the job (law 2.1).

    Every manager adjustment (spoilage, paper substitution, markup, sheet count)
    is recorded here with who, when, field, old value and new value. Role views
    are recomputed from the canonical result plus these overrides; no view keeps
    its own price or sheet copy (law 2.2).
    """

    objects = models.Manager()

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="price_overrides",
        verbose_name=_("quote request"),
        help_text=_("The job this override applies to."),
    )
    field = models.CharField(
        max_length=40,
        choices=QuoteOverrideField.choices,
        verbose_name=_("field"),
    )
    old_value = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("old value"),
    )
    new_value = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("new value"),
    )
    reason = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("reason"),
    )
    effective_at = models.DateTimeField(
        default=timezone.now,
        verbose_name=_("effective at"),
        help_text=_("When the override took effect (the \"when\" of law 2.1)."),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_overrides",
        verbose_name=_("created by"),
        help_text=_("Who made the override (the \"who\" of law 2.1)."),
    )

    class Meta:
        ordering = ["-effective_at", "-id"]
        verbose_name = _("quote override")
        verbose_name_plural = _("quote overrides")
        indexes = [
            models.Index(fields=["quote_request", "field"], name="quote_override_req_field_idx"),
        ]

    def __str__(self):
        return f"Override {self.field}={self.new_value!r} on request #{self.quote_request_id}"


class QuoteVersionOutcome(models.TextChoices):
    """Lifecycle outcome of a stored quote version (law 3.4 / 4 / 10.2).

    A version is opened when it is offered and later closed with exactly one
    terminal outcome so historical outcomes (accepted, rejected, expired or
    superseded) are never lost when pricing rules change later.
    """

    OPEN = "open", _("Open")
    ACCEPTED = "accepted", _("Accepted")
    LOST = "lost", _("Rejected / lost")
    EXPIRED = "expired", _("Expired")
    SUPERSEDED = "superseded", _("Superseded")


class AppendOnlyQuerySet(models.QuerySet):
    """Refuse bulk mutation so a stored history can never be rewritten."""

    def update(self, *args, **kwargs):  # pragma: no cover - guard
        raise ValidationError(
            "Stored history is append-only; update is forbidden (law 10.2)."
        )

    def delete(self, *args, **kwargs):  # pragma: no cover - guard
        raise ValidationError(
            "Stored history is append-only; delete is forbidden (law 10.2)."
        )


class QuoteVersionQuerySet(AppendOnlyQuerySet):
    """Quote versions are immutable except for their terminal outcome."""


class QuoteVersion(TimeStampedModel):
    """Immutable version snapshot of a quote (law 3.4 / 10.2).

    A sent quote is locked. Editing a sent quote creates a new QuoteVersion
    rather than silently mutating the one the buyer already saw; the buyer must
    approve a new version before payment on the changed price.

    The captured ``snapshot`` and every term below are write-once; only the
    ``outcome`` may move from ``open`` to its terminal value.
    """

    IMMUTABLE_FIELDS = (
        "quote_request_id",
        "quote_id",
        "version_number",
        "total",
        "per_piece",
        "snapshot",
        "spec_fingerprint",
        "pricing_rule_version",
        "reason",
        "created_by_id",
        "printer_id",
        "printer_quoted_price",
        "manager_margin",
        "fees",
        "buyer_price",
        "due_date",
        "rate_card_version",
    )

    objects = QuoteVersionQuerySet.as_manager()

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.PROTECT,
        related_name="versions",
        verbose_name=_("quote request"),
    )
    quote = models.ForeignKey(
        "Quote",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="versions",
        verbose_name=_("quote"),
    )
    version_number = models.PositiveIntegerField(
        default=1,
        verbose_name=_("version number"),
    )
    total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("total"),
    )
    per_piece = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("per piece"),
    )
    snapshot = models.JSONField(
        null=True,
        blank=True,
        verbose_name=_("snapshot"),
    )
    reason = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("reason"),
    )
    printer = models.ForeignKey(
        Shop,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_versions",
        verbose_name=_("printer"),
        help_text=_("Shop that would produce this version (law 10.2(a))."),
    )
    printer_quoted_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("printer quoted price"),
        help_text=_("Printer's rate-card price before fees and markup (law 7.10a/10.2(a))."),
    )
    manager_margin = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("manager margin"),
        help_text=_("Manager markup in this version (law 10.2(a))."),
    )
    fees = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("fees"),
        help_text=_("Printy fee in this version (law 10.2(a))."),
    )
    buyer_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_("buyer price"),
        help_text=_("Price the buyer is offered in this version (law 10.2(a))."),
    )
    due_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("due date"),
        help_text=_("Due date in force for this version (law 10.2(a))."),
    )
    outcome = models.CharField(
        max_length=20,
        choices=QuoteVersionOutcome.choices,
        default=QuoteVersionOutcome.OPEN,
        verbose_name=_("outcome"),
        help_text=_("Terminal outcome once this version is accepted, lost or expired (law 3.4/4)."),
    )
    spec_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name=_("specification fingerprint"),
        help_text=_("Hash of the quoted product/spec/quantity set at offer time (law 10.2)."),
    )
    pricing_rule_version = models.CharField(
        max_length=160,
        blank=True,
        default="",
        verbose_name=_("pricing rule version"),
        help_text=_("Identifying version of the pricing engine and fee policy in force (law 1.1/10.2)."),
    )
    rate_card_version = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name=_("rate card version"),
        help_text=_("Identifying version of the printer rate card in force (law 11.6)."),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_versions",
        verbose_name=_("created by"),
    )

    class Meta:
        ordering = ["-version_number", "-id"]
        verbose_name = _("quote version")
        verbose_name_plural = _("quote versions")
        constraints = [
            models.UniqueConstraint(
                fields=["quote_request", "version_number"],
                name="quote_version_unique_number_per_request",
            )
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).values(*self.IMMUTABLE_FIELDS).first()
            if previous is not None:
                for field in self.IMMUTABLE_FIELDS:
                    if getattr(self, field) != previous[field]:
                        raise ValidationError(
                            "Quote version snapshots are immutable; only outcome may change (law 3.4)."
                        )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):  # noqa: D401
        raise ValidationError(
            "Quote versions are append-only and cannot be deleted (law 10.2)."
        )

    def __str__(self):
        return f"Version {self.version_number} of request #{self.quote_request_id}"


class PriceTransaction(models.Model):
    """Verified money actually paid (law 10.2(b)).

    Rows are created only by :mod:`quotes.transactions` from a canonical
    ``Payment`` whose provider confirmation has been verified. The price paid
    and the confirmation time are copied from that payment and can never be
    updated or deleted.
    """

    objects = AppendOnlyQuerySet.as_manager()

    payment = models.OneToOneField(
        "payments.Payment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="price_transaction",
        verbose_name=_("verified payment"),
        help_text=_("Payment row this confirmation came from; the ledger row survives its removal."),
    )
    quote_version = models.ForeignKey(
        QuoteVersion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="price_transactions",
        verbose_name=_("quote version"),
        help_text=_("Accepted version this payment settles."),
    )
    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="price_transactions",
        verbose_name=_("quote request"),
    )
    managed_job = models.ForeignKey(
        "jobs.ManagedJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="price_transactions",
        verbose_name=_("managed job"),
    )
    printer = models.ForeignKey(
        Shop,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="price_transactions",
        verbose_name=_("printer"),
    )
    spec_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name=_("specification fingerprint"),
    )
    price_paid = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name=_("price paid"),
    )
    currency = models.CharField(max_length=3, default="KES", verbose_name=_("currency"))
    confirmed_payment_at = models.DateTimeField(
        verbose_name=_("confirmed payment at"),
        help_text=_("Provider confirmation time, never the payment-initiation time."),
    )
    provider_reference = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name=_("provider reference"),
    )
    payer_phone = models.CharField(
        max_length=20,
        blank=True,
        default="",
        verbose_name=_("payer phone"),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("created at"))

    class Meta:
        ordering = ["-confirmed_payment_at", "-id"]
        verbose_name = _("price transaction")
        verbose_name_plural = _("price transactions")
        indexes = [
            models.Index(fields=["spec_fingerprint"], name="price_tx_spec_idx"),
            models.Index(fields=["printer", "confirmed_payment_at"], name="price_tx_printer_idx"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError(
                "Price transactions are append-only; create a correcting record instead (law 10.2)."
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):  # noqa: D401
        raise ValidationError("Price transactions cannot be deleted (law 10.2).")

    def __str__(self):
        return f"Transaction #{self.pk or 'new'} {self.price_paid} {self.currency}"


class QuoteDateRevisionQuerySet(models.QuerySet):
    """Append-only: rejects mutation of due-date revisions (law 6.3/6.5)."""

    def update(self, *args, **kwargs):  # pragma: no cover - guard
        raise ValidationError("Date revisions are append-only; update is forbidden (law 6.3).")

    def delete(self, *args, **kwargs):  # pragma: no cover - guard
        raise ValidationError("Date revisions cannot be deleted (append-only, law 6.3).")


class QuoteDateRevision(models.Model):
    """Append-only record of a due-date move (law 6.5).

    Every revision records who, when, reason and cause (manager, printer, buyer
    or external) so moving the date can never hide lateness.
    """

    CAUSE_MANAGER = "manager"
    CAUSE_PRINTER = "printer"
    CAUSE_BUYER = "buyer"
    CAUSE_EXTERNAL = "external"
    CAUSE_CHOICES = [
        (CAUSE_MANAGER, _("Manager")),
        (CAUSE_PRINTER, _("Printer")),
        (CAUSE_BUYER, _("Buyer")),
        (CAUSE_EXTERNAL, _("External")),
    ]

    objects = QuoteDateRevisionQuerySet.as_manager()

    quote_request = models.ForeignKey(
        QuoteRequest,
        on_delete=models.CASCADE,
        related_name="date_revisions",
        verbose_name=_("quote request"),
    )
    old_date = models.DateTimeField(null=True, blank=True, verbose_name=_("old date"))
    new_date = models.DateTimeField(null=True, blank=True, verbose_name=_("new date"))
    cause = models.CharField(max_length=16, choices=CAUSE_CHOICES, default=CAUSE_MANAGER, verbose_name=_("cause"))
    reason = models.CharField(max_length=255, blank=True, default="", verbose_name=_("reason"))
    override = models.ForeignKey(
        QuoteOverride,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="date_revisions",
        verbose_name=_("override"),
        help_text=_("The manager override that moved the date, when there is one."),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_date_revisions",
        verbose_name=_("created by"),
    )
    created_at = models.DateTimeField(default=timezone.now, verbose_name=_("created at (UTC)"))

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = _("quote date revision")
        verbose_name_plural = _("quote date revisions")
        indexes = [
            models.Index(fields=["quote_request", "created_at"], name="quote_date_rev_req_created_idx"),
        ]

    def __str__(self):
        return f"Date revision on request #{self.quote_request_id}: {self.old_date} -> {self.new_date}"

    def save(self, *args, **kwargs):  # noqa: D401
        if self.pk is not None and QuoteDateRevision.objects.filter(pk=self.pk).exists():
            raise ValidationError("Date revisions are append-only; create a new revision (law 6.3).")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):  # noqa: D401
        raise ValidationError("Date revisions cannot be deleted (append-only, law 6.3).")
