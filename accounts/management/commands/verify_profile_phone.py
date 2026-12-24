"""Staff override: mark (or clear) an account's phone verification.

Automatic payouts refuse to send to a manager or shop owner whose
``UserProfile.phone_verified_at`` is empty, and every self-service write of a
phone clears that stamp until the owner proves the number with the OTP flow
(``POST /api/auth/phone/request-code/`` then ``POST /api/auth/phone/verify/``).

Use this command when the person has verified their number another way (a
call-back, a receipt in their name, or a WhatsApp message from that line) and
ops needs the payout to go out now:

    python manage.py verify_profile_phone --email shop@example.com
    python manage.py verify_profile_phone --phone 0712345678
    python manage.py verify_profile_phone --user-id 42 --clear

Every run prints the masked number and the resulting verification state; nothing
is sent to Daraja here, and no other field is touched.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from accounts.models import User, UserProfile
from accounts.services import phone_verification as service
from accounts.services.phone import normalize_phone


class Command(BaseCommand):
    help = "Mark (or clear) the verified-phone stamp on an account, as staff."

    def add_arguments(self, parser):
        parser.add_argument("--email", help="Account email (case-insensitive).")
        parser.add_argument("--user-id", type=int, help="Account primary key.")
        parser.add_argument(
            "--phone",
            help="Normalised or local phone number saved on the profile (must match one account).",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Remove verification instead of setting it.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change without writing anything.",
        )

    def handle(self, *args, **options):
        users = self._resolve_users(options)
        if users.count() > 1:
            emails = ", ".join(sorted(user.email or f"id={user.pk}" for user in users))
            raise CommandError(
                f"{users.count()} accounts match; they share this phone number: {emails}. "
                "Use --email or --user-id instead."
            )
        user = users.first()
        if user is None:
            raise CommandError("No account matches those details.")

        status = service.profile_phone_status(user)
        if not status["normalized"]:
            raise CommandError("That account has no usable phone number saved.")

        verified = not options["clear"]
        self.stdout.write(
            f"account: {user.email or f'id={user.pk}'} | phone: {status['masked']} "
            f"| verified now: {'yes' if status['verified'] else 'no'}"
        )

        if options["dry_run"]:
            action = "verify" if verified else "clear verification on"
            self.stdout.write(self.style.WARNING(f"dry run: would {action} this number"))
            return

        try:
            profile = service.staff_mark_phone_verified(user, verified=verified)
        except service.NoPhoneOnAccount as exc:
            raise CommandError(str(exc)) from exc
        except service.PhoneBelongsToAnotherAccount as exc:
            raise CommandError(str(exc)) from exc

        state = "verified" if profile.phone_verified_at else "unverified"
        self.stdout.write(
            self.style.SUCCESS(
                f"done: {service.mask_phone(profile.phone_normalized)} is now {state}"
            )
        )

    def _resolve_users(self, options):
        user_id = options.get("user_id")
        email = str(options.get("email") or "").strip()
        phone = str(options.get("phone") or "").strip()
        if not any((user_id, email, phone)):
            raise CommandError("Pass one of --email, --user-id or --phone.")

        if user_id:
            return User.objects.filter(pk=user_id)
        if email:
            return User.objects.filter(email__iexact=email)

        try:
            normalized = normalize_phone(phone)
        except Exception as exc:  # DRF ValidationError carries a list of messages
            raise CommandError(f"'{phone}' is not a usable Kenyan phone number.") from exc

        candidates = UserProfile.objects.filter(
            Q(phone_normalized=normalized) | Q(phone=phone)
        ).values_list("user_id", flat=True)
        return User.objects.filter(pk__in=list(candidates))
