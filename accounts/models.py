"""
User model for Printy API.
Email as USERNAME_FIELD for allauth compatibility.
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from common.models import TimeStampedModel

from .validators import validate_manager_photo


def _canonical_role_for_storage(value: str | None) -> str | None:
    mapping = {
        "super_admin": "super_admin",
        "admin": "super_admin",
        "superuser": "super_admin",
        "staff": "super_admin",
        "client": "client",
        "customer": "client",
        "buyer": "client",
        "partner": "partner",
        "broker": "partner",
        "production": "production",
        "shop_owner": "production",
        "printer": "production",
        "production_shop": "production",
    }
    if not value:
        return None
    return mapping.get(str(value).strip().lower())


class UserManager(BaseUserManager):
    """Custom manager for email-based auth with phone-first client support."""

    def create_user(self, email=None, password=None, **extra_fields):
        phone = str(extra_fields.pop("phone", "") or "").strip()
        phone_verified = bool(extra_fields.pop("phone_verified", False))
        if not email and not phone:
            raise ValueError("Users must have an email address or a phone number")
        if email:
            email = self.normalize_email(email).lower()
        else:
            email = None
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        if phone:
            from accounts.services.phone import set_profile_phone

            set_profile_phone(user, phone, verified=phone_verified)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("role", "super_admin")
        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")
        return self.create_user(email, password, **extra_fields)


class User(AbstractUser, TimeStampedModel):
    """
    Custom user with email as primary identifier.
    Alias: AUTH_USER_MODEL = "accounts.User" (same as CustomUser for compatibility).
    """

    class Role(models.TextChoices):
        SUPER_ADMIN = "super_admin", "Super Admin"
        ADMIN = "admin", "Admin"
        CLIENT = "client", "Client"
        PARTNER = "partner", "Partner"
        PRODUCTION = "production", "Production"
        BROKER = "broker", "Broker"
        SHOP_OWNER = "shop_owner", "Shop Owner"
        PRINTER = "printer", "Printer"
        STAFF = "staff", "Staff"

    username = models.CharField(max_length=150, blank=True, null=True)
    email = models.EmailField(null=True, blank=True, unique=True)
    name = models.CharField(max_length=255, blank=True, default="")
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.CLIENT,
        help_text="Primary account role used by the dashboard UI.",
    )
    partner_profile_enabled = models.BooleanField(
        default=False,
        help_text="Enables future partner/broker capabilities without changing the primary dashboard role yet.",
    )
    capability_overrides = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Optional additive capability overrides. Keys mirror capability names such as "
            "can_manage_clients or can_source_jobs."
        ),
    )
    preferred_language = models.CharField(
        max_length=10,
        blank=True,
        default="en",
        help_text="Preferred language code (en, sw). Used for authenticated requests.",
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    objects = UserManager()

    class Meta:
        verbose_name = "User"
        verbose_name_plural = "Users"

    def __str__(self):
        return self.email or self.name or self.username or f"user-{self.pk}"

    @property
    def is_client_role(self) -> bool:
        return self.role == self.Role.CLIENT

    @property
    def is_broker_role(self) -> bool:
        return self.role in {self.Role.BROKER, self.Role.PARTNER}

    @property
    def is_shop_owner_role(self) -> bool:
        return self.role in {self.Role.SHOP_OWNER, self.Role.PRODUCTION, self.Role.PRINTER}

    @property
    def is_staff_role(self) -> bool:
        return self.role == self.Role.STAFF

    @property
    def is_hybrid_partner_account(self) -> bool:
        return bool(self.partner_profile_enabled and self.role in {self.Role.SHOP_OWNER, self.Role.PRODUCTION, self.Role.PRINTER, self.Role.STAFF, self.Role.BROKER, self.Role.PARTNER})


class UserProfile(TimeStampedModel):
    """Extended profile fields for dashboard account management."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    bio = models.TextField(blank=True, default="")
    avatar = models.CharField(max_length=500, blank=True, default="")
    phone = models.CharField(max_length=32, blank=True, default="")
    phone_normalized = models.CharField(
        max_length=16,
        blank=True,
        default="",
        db_index=True,
        help_text="E.164-style Kenyan MSISDN (2547XXXXXXXX) used for phone-first accounts.",
    )
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    # Referral loop: ``referral_code`` is this account's own shareable code
    # (minted lazily on first read by ``accounts.services.referrals``);
    # ``referred_by`` records who invited them, set once at sign-up and
    # never changed. Attribution only — this does not itself grant rewards.
    referral_code = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="Own referral code shared with friends (e.g. in a WhatsApp link).",
    )
    referred_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="referrals",
        verbose_name="referred by",
        help_text="The account whose referral code brought this user to Printy.",
    )
    address = models.CharField(max_length=255, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    is_system_account = models.BooleanField(default=False)
    # LAW: client origin. A manager who creates a client owns that relationship from
    # then on; NULL means the client came through the marketplace (no manager).
    origin_manager = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="originated_client_profiles",
        verbose_name="origin manager",
        help_text=(
            "The manager who created this client. Set once at creation and never "
            "changed; empty means the client is marketplace-sourced."
        ),
    )
    broker_profile_active = models.BooleanField(
        default=True,
        help_text="Manual admin flag for whether this profile can act as an active broker/partner.",
    )
    # LAW 14: the homepage shows a manager only when Printy has manually verified them,
    # they opted in with a photo, and their public profile is complete. These are the
    # missing public-listing fields; they never affect fee decisions.
    manager_verified = models.BooleanField(
        default=False,
        help_text="Manually verified by Printy staff. Required before a manager can appear on the public homepage.",
    )
    manager_public_opt_in = models.BooleanField(
        default=False,
        help_text="The manager agreed to be shown publicly. Ignored unless a photo and a speciality line are set.",
    )
    manager_speciality = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text="One-line speciality shown on the public homepage, e.g. 'Same-day booklets in Nairobi CBD'.",
    )
    # Public recommendation surface. ``public_id`` is the only identifier a
    # buyer ever sees; internal user/profile primary keys stay server-side.
    public_id = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        help_text="Stable public identifier used by the recommendation and lock APIs.",
    )
    public_display_name = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text="Name clients see. Falls back to the account name when empty.",
    )
    manager_business_name = models.CharField(
        max_length=160,
        blank=True,
        default="",
        help_text="Optional business name shown on the manager's public profile.",
    )
    manager_specialties = models.JSONField(
        default=list,
        blank=True,
        help_text="Product types this manager prints, e.g. ['Business cards', 'Booklets'].",
    )
    manager_areas = models.JSONField(
        default=list,
        blank=True,
        help_text="Areas served by this manager.",
    )
    manager_delivery_options = models.JSONField(
        default=list,
        blank=True,
        help_text="Delivery options offered by this manager.",
    )
    manager_languages = models.JSONField(
        default=list,
        blank=True,
        help_text="Languages spoken by this manager.",
    )
    manager_years_in_print = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Years the manager has worked in print.",
    )
    manager_turnaround_hours = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Typical turnaround in hours shown on the public profile.",
    )
    manager_turnaround_is_estimate = models.BooleanField(
        default=True,
        help_text="Whether the public turnaround is an estimate rather than a promise.",
    )
    manager_availability = models.CharField(
        max_length=24,
        blank=True,
        default="available",
        help_text="Public availability label, e.g. available or busy.",
    )
    manager_whatsapp = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="WhatsApp number shown only to locked clients.",
    )
    manager_photo = models.ImageField(
        upload_to="manager_photos/",
        blank=True,
        null=True,
        validators=[validate_manager_photo],
        help_text="Validated JPEG/PNG/WebP portrait shown on the public recommendation card.",
    )
    manager_verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When staff last verified this manager. Set and cleared by the admin verification toggle.",
    )
    accepts_new_jobs = models.BooleanField(
        default=True,
        help_text="A manager can pause new-job recommendations without losing verified status.",
    )
    max_concurrent_jobs = models.PositiveSmallIntegerField(
        default=3,
        help_text="Active-job capacity. A manager at this load is excluded from recommendations.",
    )
    last_assigned_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a managed job was last assigned to this manager. Used for fair rotation.",
    )
    default_markup_rate = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal("0.0000"))

    class Meta:
        verbose_name = "User profile"
        verbose_name_plural = "User profiles"
        constraints = [
            models.UniqueConstraint(
                fields=["phone_normalized"],
                condition=Q(phone_verified_at__isnull=False) & ~Q(phone_normalized=""),
                name="accounts_profile_verified_phone_unique",
            ),
        ]

    def __str__(self):
        return f"Profile for {self.user.email or self.phone or self.user_id}"

    def save(self, *args, **kwargs):
        """Refuse any change to an already-set origin manager.

        LAW 2: origin_manager is immutable after creation. That covers both
        re-originating to another manager and clearing it back to NULL, so a job's
        stored fee decision can never be contradicted later. Setting it the first
        time (NULL -> manager) is the one allowed transition: that is the moment
        the manager creates the client.
        """
        update_fields = kwargs.get("update_fields")
        guards_field = update_fields is None or "origin_manager" in update_fields
        if guards_field and self.pk and not self._state.adding:
            stored = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("origin_manager_id", flat=True)
                .first()
            )
            if stored is not None and stored != self.origin_manager_id:
                raise ValidationError(
                    {
                        "origin_manager": (
                            "A client's origin manager is set once when the client is "
                            "created and cannot be changed or cleared."
                        )
                    }
                )
        super().save(*args, **kwargs)

    @property
    def is_public_profile(self) -> bool:
        """LAW 14: opt-in plus a photo plus a one-line speciality make the profile public.

        Derived rather than stored: a separate boolean could drift out of sync with the
        fields it is supposed to describe, and a half-filled public profile is worse for
        the homepage than no profile at all.
        """
        has_photo = bool(self.manager_photo) or bool(str(self.avatar or "").strip())
        return bool(
            self.manager_public_opt_in
            and has_photo
            and str(self.manager_speciality or "").strip()
        )

    def is_originated_by(self, manager) -> bool:
        """True when ``manager`` is this client's origin manager (LAW 4)."""
        manager_id = getattr(manager, "pk", None)
        if manager_id is None or self.origin_manager_id is None:
            return False
        return self.origin_manager_id == manager_id


class ManagerWorkPhoto(TimeStampedModel):
    """A manager's public work sample shown on the profile card."""

    KIND_HEADSHOT = "headshot"
    KIND_SAMPLE = "work"
    KIND_CHOICES = [
        (KIND_HEADSHOT, "Headshot"),
        (KIND_SAMPLE, "Work photo"),
    ]

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="manager_work_photos",
        verbose_name="manager",
    )
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default=KIND_SAMPLE)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_APPROVED)
    image = models.ImageField(
        upload_to="manager_photos/work/",
        validators=[validate_manager_photo],
    )
    caption = models.CharField(max_length=160, blank=True, default="")
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.kind} for {self.user_id}"


class ManagerLock(TimeStampedModel):
    """A buyer's explicit lock on a recommended manager.

    The lock is a preference, not an assignment: it never moves money and never
    reserves capacity. The server enforces a small cap so the list stays a
    shortlist rather than a wish list.
    """

    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="manager_locks",
        verbose_name="buyer",
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="locked_by_buyers",
        verbose_name="manager",
    )

    class Meta:
        verbose_name = "Manager lock"
        verbose_name_plural = "Manager locks"
        constraints = [
            models.UniqueConstraint(
                fields=["buyer", "manager"],
                name="accounts_managerlock_unique_pair",
            ),
        ]
        indexes = [
            models.Index(fields=["buyer", "created_at"], name="manager_lock_buyer_created_idx"),
        ]

    def __str__(self):
        return f"{self.buyer_id} locks {self.manager_id}"


class ClientInvite(TimeStampedModel):
    """A manager-created, phone-first client invitation.

    The manager captures the client's phone number (from a call or WhatsApp
    chat) and Printy stores a single-use claim token. The manager relays the
    claim link to the client, who sets their own password to create the client
    account. The manager never sets or learns the password, so creating an
    invite is never account takeover and never counts as client consent or
    quote acceptance.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed"
        EXPIRED = "expired", "Expired"
        REVOKED = "revoked", "Revoked"

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="client_invites_created",
    )
    client_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="client_invites_claimed",
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(null=True, blank=True)
    phone = models.CharField(max_length=32, blank=True, default="")
    phone_normalized = models.CharField(max_length=16, blank=True, default="", db_index=True)
    company = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    token = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Client invite"
        verbose_name_plural = "Client invites"
        constraints = [
            models.UniqueConstraint(
                fields=["phone_normalized"],
                condition=Q(status="pending") & ~Q(phone_normalized=""),
                name="accounts_clientinvite_pending_phone_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["created_by", "status"]),
        ]

    def __str__(self):
        return f"Client invite {self.phone_normalized or self.phone} ({self.status})"

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= timezone.now()



