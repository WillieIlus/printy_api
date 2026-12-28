"""Row 7: password policy is enforced consistently and the demo seed complies."""

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.management.commands.seed_demo_accounts import DEMO_ACCOUNTS, DEMO_PASSWORD
from accounts.models import User
from accounts.services.client_invites import claim_client_invite, create_client_invite
from accounts.services.password_policy import password_policy_errors


@override_settings(
    ACCOUNT_EMAIL_VERIFICATION="none",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class RegistrationPasswordPolicyTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def _register(self, email, password, name="Test User"):
        return self.client.post(
            "/api/auth/register/",
            {"email": email, "password": password, "name": name, "role": "client"},
            format="json",
        )

    def test_short_password_is_rejected(self):
        response = self._register("short-pw@test.ke", "Ab1-cd")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("password", response.json()["field_errors"])
        self.assertFalse(User.objects.filter(email="short-pw@test.ke").exists())

    def test_common_password_is_rejected(self):
        response = self._register("common-pw@test.ke", "password")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("too common", " ".join(response.json()["field_errors"]["password"]).lower())
        self.assertFalse(User.objects.filter(email="common-pw@test.ke").exists())

    def test_numeric_only_password_is_rejected(self):
        response = self._register("numeric-pw@test.ke", "92837465")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("entirely numeric", " ".join(response.json()["field_errors"]["password"]).lower())

    def test_password_too_similar_to_email_is_rejected(self):
        # The old demo password "printy123" is 8 chars but too similar to this email.
        response = self._register("dale@printy.ke", "printy123", name="Dale Carnegie")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("too similar", " ".join(response.json()["field_errors"]["password"]).lower())

    def test_password_too_similar_to_display_name_is_rejected(self):
        response = self._register("new-buyer@test.ke", "AminaWanjiku1", name="Amina Wanjiku")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("too similar", " ".join(response.json()["field_errors"]["password"]).lower())

    def test_compliant_password_registers(self):
        response = self._register("strong-pw@test.ke", "Quiet-Harbor-42", name="Njeri Kamau")
        self.assertEqual(response.status_code, 201, response.content)
        user = User.objects.get(email="strong-pw@test.ke")
        self.assertTrue(user.check_password("Quiet-Harbor-42"))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ClientInvitePasswordPolicyTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(
            email="invite-manager@test.ke",
            password="Manager-Desk-77",
            role=User.Role.PARTNER,
        )

    def _invite(self, token_seed="pw"):
        invite, _ = create_client_invite(
            created_by=self.manager,
            name="Amina Wanjiku",
            phone="+254712345678",
            email="amina@example.com",
        )
        self.assertIsNotNone(invite)
        return invite

    def test_claim_rejects_password_that_fails_policy(self):
        invite = self._invite()
        with self.assertRaises(ValueError) as ctx:
            claim_client_invite(token=invite.token, password="password", name="Amina Wanjiku")
        self.assertIn("too common", str(ctx.exception).lower())
        invite.refresh_from_db()
        self.assertEqual(invite.status, invite.Status.PENDING)

    def test_claim_accepts_compliant_password(self):
        invite = self._invite()
        claimed, user = claim_client_invite(
            token=invite.token, password="Quiet-Harbor-42", name="Amina Wanjiku"
        )
        self.assertEqual(claimed.status, claimed.Status.CLAIMED)
        self.assertTrue(user.check_password("Quiet-Harbor-42"))


@override_settings(DEBUG=True, PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DemoSeedPasswordTests(TestCase):
    def test_default_demo_password_satisfies_policy_for_every_account(self):
        for spec in DEMO_ACCOUNTS:
            with self.subTest(email=spec["email"]):
                errors = password_policy_errors(
                    DEMO_PASSWORD, email=spec["email"], name=spec["name"]
                )
                self.assertEqual(errors, [])

    def test_seed_creates_accounts_with_compliant_default_password(self):
        call_command("seed_demo_accounts", verbosity=0)
        for spec in DEMO_ACCOUNTS:
            user = User.objects.get(email=spec["email"])
            self.assertTrue(user.check_password(DEMO_PASSWORD), spec["email"])
            self.assertTrue(user.is_active)
        admin = User.objects.get(email="admin@printy.ke")
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)

    def test_seed_keeps_existing_password_unchanged(self):
        existing = User.objects.create_user(
            email="ava@studionorth.co.ke", password="Existing-Pass-99"
        )
        call_command("seed_demo_accounts", verbosity=0)
        existing.refresh_from_db()
        self.assertTrue(existing.check_password("Existing-Pass-99"))

    def test_seed_refuses_password_that_breaks_policy(self):
        # Old 6-char "printy" is too short; "printy123" is too similar to
        # dale@printy.ke and admin@printy.ke.
        for bad in ("printy", "printy123", "password", "92837465"):
            with self.subTest(password=bad):
                with self.assertRaises(CommandError):
                    call_command("seed_demo_accounts", password=bad, verbosity=0)
        self.assertFalse(User.objects.filter(email="admin@printy.ke").exists())

    @override_settings(DEBUG=False)
    def test_seed_refuses_production_without_explicit_flag(self):
        with self.assertRaises(CommandError):
            call_command("seed_demo_accounts", verbosity=0)
        self.assertFalse(User.objects.filter(email="admin@printy.ke").exists())

    @override_settings(DEBUG=False)
    def test_seed_allows_staging_with_explicit_flag(self):
        call_command("seed_demo_accounts", allow_production=True, verbosity=0)
        self.assertTrue(User.objects.filter(email="admin@printy.ke").exists())
