"""seed_demo_accounts - create the canonical prototype demo accounts for printy_ui.

Mirrors the demo logins offered on the printy_ui sign-in screen:

    Buyer   ava@studionorth.co.ke   (client)
    Manager dale@printy.ke          (partner)
    Printer jon@northpress.co.ke    (production)
    Admin   admin@printy.ke         (super_admin)

All accounts use the shared demo password (default: "Printy-Demo-2026"),
which satisfies the same password policy the public sign-up endpoint enforces
(at least 8 characters, not wholly numeric, not a common password, and not too
similar to any demo account's email or name). Accounts mark their EmailAddress
as verified (so sign-in works even with ACCOUNT_EMAIL_VERIFICATION=mandatory)
and are idempotent: an existing user is never deleted or re-seeded with a new
password.

Because these are accounts with well-known credentials (including a
super_admin), the command refuses to run when DEBUG is off unless the operator
explicitly passes --allow-production.

Usage:
    python manage.py seed_demo_accounts
    python manage.py seed_demo_accounts --password=Printy-Demo-2026
    python manage.py seed_demo_accounts --allow-production   # staging only
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from accounts.services.password_policy import password_policy_errors
from accounts.services.roles import assign_role

DEMO_PASSWORD = "Printy-Demo-2026"

DEMO_ACCOUNTS = [
    {
        "email": "ava@studionorth.co.ke",
        "name": "Ava Lindqvist",
        "role": "client",
    },
    {
        "email": "dale@printy.ke",
        "name": "Dale Carnegie",
        "role": "partner",
    },
    {
        "email": "jon@northpress.co.ke",
        "name": "Jon Weber",
        "role": "production",
    },
    {
        "email": "admin@printy.ke",
        "name": "Printy Operations",
        "role": "super_admin",
    },
]


class Command(BaseCommand):
    help = (
        "Create the printy_ui prototype demo accounts (verified, default "
        f"password '{DEMO_PASSWORD}'). Refuses to run with DEBUG=False unless "
        "--allow-production is passed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--password",
            default=DEMO_PASSWORD,
            help=(
                "Password assigned to demo accounts that do not already exist. "
                "Must satisfy the same password policy as public sign-up."
            ),
        )
        parser.add_argument(
            "--allow-production",
            action="store_true",
            help="Allow seeding well-known demo credentials when DEBUG=False (staging only).",
        )

    def handle(self, *args, **options):
        from allauth.account.models import EmailAddress

        if not settings.DEBUG and not options["allow_production"]:
            raise CommandError(
                "Refusing to seed demo accounts (including a super_admin with a "
                "well-known password) while DEBUG=False. Pass --allow-production "
                "only for a staging/demo environment."
            )

        User = get_user_model()
        password = options["password"]
        policy_errors: list[str] = []
        for spec in DEMO_ACCOUNTS:
            for message in password_policy_errors(password, email=spec["email"], name=spec["name"]):
                entry = f"{spec['email']}: {message}"
                if entry not in policy_errors:
                    policy_errors.append(entry)
        if policy_errors:
            raise CommandError(
                "The demo password does not satisfy the password policy: "
                + " ".join(policy_errors)
            )

        created_count = 0
        existing_count = 0

        for spec in DEMO_ACCOUNTS:
            email = spec["email"].strip().lower()
            user, created = User.objects.get_or_create(
                email=email,
                defaults={"name": spec["name"]},
            )
            if created:
                user.set_password(password)
            user.is_active = True
            if spec["role"] == "super_admin":
                user.is_staff = True
                user.is_superuser = True
            user.save()

            EmailAddress.objects.update_or_create(
                user=user,
                email=email,
                defaults={"primary": True, "verified": True},
            )

            assign_role(user, spec["role"], source="seed_demo_accounts")

            if created:
                created_count += 1
                self.stdout.write(
                    self.style.SUCCESS(f"created {email} ({spec['role']})")
                )
            else:
                existing_count += 1
                self.stdout.write(
                    f"already exists {email} (role synced, password unchanged)"
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. {created_count} demo account(s) created, "
                f"{existing_count} already existed."
            )
        )
