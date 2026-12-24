from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group
from django.contrib.sites.models import Site
from django.utils import timezone

try:
    from allauth.account.models import EmailAddress
    from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
except Exception:
    EmailAddress = SocialAccount = SocialApp = SocialToken = None

try:
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
except Exception:
    BlacklistedToken = OutstandingToken = None

from .models import ManagerLock, User, UserProfile


for model in [
    Site,
    Group,
    SocialAccount,
    SocialApp,
    SocialToken,
    EmailAddress,
    BlacklistedToken,
    OutstandingToken,
]:
    if model is None:
        continue
    try:
        admin.site.unregister(model)
    except admin.sites.NotRegistered:
        pass


if EmailAddress is not None:
    class EmailAddressInline(admin.TabularInline):
        model = EmailAddress
        extra = 0
        fields = ("email", "primary", "verified")


    @admin.register(EmailAddress)
    class EmailAddressAdmin(admin.ModelAdmin):
        list_display = ("email", "user", "primary", "verified")
        list_filter = ("verified", "primary")
        search_fields = ("email", "user__email", "user__name")
        list_select_related = ("user",)
        autocomplete_fields = ("user",)
        actions = ("mark_verified", "mark_unverified")

        @admin.action(description="Mark selected email addresses as verified")
        def mark_verified(self, request, queryset):
            queryset.update(verified=True)

        @admin.action(description="Mark selected email addresses as unverified")
        def mark_unverified(self, request, queryset):
            queryset.update(verified=False)


@admin.register(User)
class UserAdmin(UserAdmin):
    list_display = ["email", "name", "role", "email_verified", "is_staff", "is_active", "date_joined"]
    list_filter = ["role", "is_staff", "is_active"]
    search_fields = ["email", "name", "first_name", "last_name"]
    ordering = ["email"]
    inlines = [EmailAddressInline] if EmailAddress is not None else []
    fieldsets = (
        (
            "Account credentials",
            {"fields": ("email", "password")},
        ),
        (
            "Personal",
            {
                "fields": (
                    "name",
                    ("first_name", "last_name"),
                    ("role", "preferred_language"),
                )
            },
        ),
        (
            "Permissions",
            {
                "fields": (
                    ("is_active", "is_staff"),
                    "is_superuser",
                )
            },
        ),
        ("Important dates", {"fields": (("last_login", "date_joined"),)}),
    )
    add_fieldsets = (
        (
            "Account credentials",
            {
                "classes": ("wide",),
                "fields": ("email", "password1", "password2"),
            },
        ),
        (
            "Personal",
            {
                "fields": (
                    "name",
                    ("first_name", "last_name"),
                    ("role", "preferred_language"),
                )
            },
        ),
        (
            "Permissions",
            {
                "fields": (
                    ("is_active", "is_staff"),
                    "is_superuser",
                )
            },
        ),
    )

    @admin.display(boolean=True, description="Email verified")
    def email_verified(self, obj):
        if EmailAddress is None:
            return False
        return EmailAddress.objects.filter(user=obj, email__iexact=obj.email, primary=True, verified=True).exists()


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = [
        "user",
        "public_display_name",
        "phone",
        "city",
        "country",
        "broker_profile_active",
        "manager_verified",
        "manager_verified_at",
        "accepts_new_jobs",
        "max_concurrent_jobs",
        "manager_public_opt_in",
        "manager_speciality",
        "is_system_account",
        "default_markup_rate",
        "updated_at",
    ]
    list_filter = [
        "broker_profile_active",
        "manager_verified",
        "accepts_new_jobs",
        "manager_public_opt_in",
        "is_system_account",
        "country",
    ]
    search_fields = ["user__email", "user__name", "public_display_name", "phone", "city", "country"]
    list_select_related = ["user", "origin_manager"]
    # LAW 2: a client's origin manager is set once when the client is created and
    # is never editable afterwards, so the admin shows it read-only. The public
    # id, verification timestamp and rotation stamp are derived/staff-only.
    readonly_fields = [
        "origin_manager",
        "public_id",
        "manager_verified_at",
        "last_assigned_at",
        "phone_normalized",
        "phone_verified_at",
    ]
    actions = [
        "activate_broker_profiles",
        "deactivate_broker_profiles",
        "mark_phone_verified",
        "clear_phone_verification",
    ]
    fieldsets = (
        (
            "Account and contact",
            {
                "fields": (
                    ("user", "phone"),
                    ("phone_normalized", "phone_verified_at"),
                    "bio",
                    "avatar",
                    ("address", "city"),
                    ("state", "country"),
                    "postal_code",
                )
            },
        ),
        (
            "Public profile",
            {
                "fields": (
                    ("public_display_name", "public_id"),
                    ("manager_business_name", "manager_speciality"),
                    ("manager_areas", "manager_specialties"),
                    ("manager_delivery_options", "manager_languages"),
                    ("manager_availability", "manager_whatsapp"),
                    "manager_photo",
                )
            },
        ),
        (
            "Manager verification and capacity",
            {
                "fields": (
                    ("broker_profile_active", "manager_verified"),
                    ("manager_verified_at", "is_system_account"),
                    "origin_manager",
                    ("manager_public_opt_in", "accepts_new_jobs"),
                    ("max_concurrent_jobs", "last_assigned_at"),
                    ("manager_years_in_print", "manager_turnaround_hours"),
                    "manager_turnaround_is_estimate",
                    "default_markup_rate",
                )
            },
        ),
    )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        phone_field = form.base_fields.get("phone")
        if phone_field is not None:
            from django.core.exceptions import ValidationError as DjangoValidationError
            from rest_framework import serializers as drf_serializers

            from accounts.services.phone import normalize_phone

            def _validate_phone(value):
                try:
                    normalize_phone(value)
                except drf_serializers.ValidationError as exc:
                    raise DjangoValidationError(str(exc.detail[0]))

            phone_field.validators.append(_validate_phone)
        return form

    def save_model(self, request, obj, form, change):
        """Keep the verification timestamp in step with the staff toggle."""
        if obj.manager_verified:
            if obj.manager_verified_at is None:
                obj.manager_verified_at = timezone.now()
        else:
            obj.manager_verified_at = None
        super().save_model(request, obj, form, change)
        if "phone" in getattr(form, "changed_data", ()):
            # Audit #3: route admin phone edits through the canonical writer so
            # phone_normalized stays in step and a new number loses verification.
            # phone_normalized / phone_verified_at are read-only in this form, so
            # the stored normalised value is still the previous number here.
            from accounts.services.phone import set_profile_phone

            set_profile_phone(obj.user, obj.phone, verified=False)
            obj.refresh_from_db()

    @admin.action(description="Activate selected broker/partner profiles")
    def activate_broker_profiles(self, request, queryset):
        queryset.update(broker_profile_active=True)

    @admin.action(description="Deactivate selected broker/partner profiles")
    def deactivate_broker_profiles(self, request, queryset):
        queryset.update(broker_profile_active=False)

    # `phone_verified_at` is read-only in this form, and every self-service
    # write resets it, so staff need an explicit override for people who verify
    # their M-Pesa number over a phone call. Without it, automatic payouts for
    # that account stay pending with `recipient_phone_unverified` forever.
    @admin.action(
        description="Phone: mark selected numbers as verified (staff override after a call-back)"
    )
    def mark_phone_verified(self, request, queryset):
        from accounts.services import phone_verification as service

        verified = no_phone = conflict = 0
        for profile in queryset.select_related("user"):
            try:
                service.staff_mark_phone_verified(profile.user, verified=True)
                verified += 1
            except service.NoPhoneOnAccount:
                no_phone += 1
            except service.PhoneBelongsToAnotherAccount as exc:
                conflict += 1
                self.message_user(
                    request, f"{profile.user}: {exc}", level=messages.ERROR
                )
        if verified:
            self.message_user(
                request, f"{verified} phone number(s) marked verified.", level=messages.SUCCESS
            )
        if no_phone:
            self.message_user(
                request, f"{no_phone} profile(s) skipped: no phone number saved.", level=messages.WARNING
            )
        if conflict:
            self.message_user(
                request,
                f"{conflict} profile(s) skipped: the number is verified on another account.",
                level=messages.WARNING,
            )

    @admin.action(description="Phone: clear verification on selected numbers")
    def clear_phone_verification(self, request, queryset):
        from accounts.services import phone_verification as service

        cleared = no_phone = 0
        for profile in queryset.select_related("user"):
            try:
                service.staff_mark_phone_verified(profile.user, verified=False)
                cleared += 1
            except service.NoPhoneOnAccount:
                no_phone += 1
        if cleared:
            self.message_user(
                request, f"Verification cleared on {cleared} phone number(s).", level=messages.SUCCESS
            )
        if no_phone:
            self.message_user(
                request, f"{no_phone} profile(s) skipped: no phone number saved.", level=messages.WARNING
            )


@admin.register(ManagerLock)
class ManagerLockAdmin(admin.ModelAdmin):
    list_display = ["buyer", "manager", "created_at"]
    list_filter = ["created_at"]
    search_fields = ["buyer__email", "buyer__name", "manager__email", "manager__name"]
    list_select_related = ["buyer", "manager"]
    autocomplete_fields = ["buyer", "manager"]
    readonly_fields = ["created_at", "updated_at"]
