"""Contract tests for active-role list and ticket projections."""

from decimal import Decimal

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from jobs.choices import ManagedJobPaymentStatus, ManagedJobStatus
from jobs.models import ManagedJob
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest, QuoteRequestMessage
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ActiveRoleContractTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = self._user("active-buyer", User.Role.CLIENT)
        self.manager = self._user("active-manager", User.Role.PARTNER)
        self.other_buyer = self._user("active-other-buyer", User.Role.CLIENT)
        self.other_manager = self._user("active-other-manager", User.Role.PARTNER)
        self.hybrid = self._user(
            "active-hybrid",
            User.Role.CLIENT,
            partner_profile_enabled=True,
            name="Hybrid User",
        )
        self.printer = self._user("active-printer", User.Role.PRODUCTION)
        self.admin = self._user(
            "active-admin",
            User.Role.SUPER_ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.shop = Shop.objects.create(
            owner=self.printer,
            name="Active Role Shop",
            slug="active-role-shop",
            is_active=True,
        )

    def _user(self, slug, role, **extra):
        return User.objects.create_user(
            email=f"{slug}@example.com",
            password="pass",
            role=role,
            **extra,
        )

    def _request(self, *, created_by, assigned_manager=None, shop=None, **extra):
        values = {
            "created_by": created_by,
            "assigned_manager": assigned_manager,
            "shop": shop,
            "customer_name": "Active Role Buyer",
            "customer_email": getattr(created_by, "email", ""),
            "status": QuoteStatus.QUOTED,
            "request_snapshot": {},
        }
        values.update(extra)
        return QuoteRequest.objects.create(**values)

    def _job(self, request, *, client, broker, created_by, assigned_shop=None, title="Active Role Job"):
        return ManagedJob.objects.create(
            title=title,
            source_quote_request=request,
            client=client,
            broker=broker,
            created_by=created_by,
            assigned_shop=assigned_shop,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status=ManagedJobPaymentStatus.CONFIRMED,
            client_total=Decimal("1000.00"),
        )

    def _get(self, url, user, role=None):
        self.api.force_authenticate(user=user)
        headers = {"HTTP_X_PRINTY_ACTIVE_ROLE": role} if role else {}
        return self.api.get(url, **headers)

    def test_list_honours_active_role_and_rejects_an_unheld_role(self):
        buyer_request = self._request(
            created_by=self.other_buyer,
            assigned_manager=self.other_manager,
        )
        buyer_job = self._job(
            buyer_request,
            client=self.hybrid,
            broker=self.other_manager,
            created_by=self.other_manager,
            title="Buyer view only",
        )
        manager_request = self._request(
            created_by=self.other_buyer,
            assigned_manager=self.hybrid,
        )
        manager_job = self._job(
            manager_request,
            client=self.other_buyer,
            broker=self.hybrid,
            created_by=self.other_manager,
            title="Manager view only",
        )

        buyer_rows = self._get("/api/managed-jobs/", self.hybrid, "client")
        self.assertEqual(buyer_rows.status_code, 200, buyer_rows.content)
        self.assertEqual(
            {row["id"] for row in buyer_rows.json()},
            {buyer_job.id},
        )

        manager_rows = self._get("/api/managed-jobs/", self.hybrid, "partner")
        self.assertEqual(manager_rows.status_code, 200, manager_rows.content)
        self.assertEqual(
            {row["id"] for row in manager_rows.json()},
            {manager_job.id},
        )

        unheld = self._get("/api/managed-jobs/", self.hybrid, "production")
        self.assertEqual(unheld.status_code, 403, unheld.content)

    def test_every_list_role_has_the_frontend_identity_fields(self):
        request = self._request(
            created_by=self.buyer,
            assigned_manager=self.manager,
            shop=self.shop,
        )
        job = self._job(
            request,
            client=self.buyer,
            broker=self.manager,
            created_by=self.buyer,
            assigned_shop=self.shop,
            title="Identity fields job",
        )

        for user, role in (
            (self.buyer, "client"),
            (self.manager, "partner"),
            (self.printer, "production"),
            (self.admin, "super_admin"),
        ):
            with self.subTest(role=role):
                response = self._get("/api/managed-jobs/", user, role)
                self.assertEqual(response.status_code, 200, response.content)
                row = next(row for row in response.json() if row["id"] == job.id)
                for field in (
                    "id",
                    "code",
                    "ticket_reference",
                    "quote_request_reference",
                    "managed_reference",
                    "job_reference",
                    "title",
                ):
                    self.assertIn(field, row)
                self.assertEqual(row["code"], row["ticket_reference"])
                self.assertTrue(row["code"])
                self.assertEqual(row["title"], job.title)
                self.assertEqual(row["managed_reference"], job.managed_reference)
                self.assertEqual(row["quote_request_reference"], request.request_reference)

    def test_ticket_projection_follows_the_header_and_default_precedence(self):
        request = self._request(
            created_by=self.hybrid,
            assigned_manager=self.hybrid,
        )
        self._job(
            request,
            client=self.hybrid,
            broker=self.hybrid,
            created_by=self.hybrid,
        )
        url = f"/api/tickets/{request.ticket_reference}/"

        for role, expected in (("client", "buyer"), ("partner", "manager")):
            with self.subTest(role=role):
                response = self._get(url, self.hybrid, role)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["viewer_role"], expected)

        default = self._get(url, self.hybrid)
        self.assertEqual(default.status_code, 200, default.content)
        self.assertEqual(default.json()["viewer_role"], "manager")

        invalid = self._get(url, self.hybrid, "not-a-role")
        self.assertEqual(invalid.status_code, 403, invalid.content)

    def test_ticket_role_not_held_for_this_ticket_uses_precedence(self):
        request = self._request(
            created_by=self.hybrid,
            assigned_manager=self.other_manager,
        )
        self._job(
            request,
            client=self.hybrid,
            broker=self.other_manager,
            created_by=self.other_manager,
        )

        # The account holds partner, but this ticket is buyer-only.  That is
        # different from claiming a role the account does not hold at all.
        response = self._get(
            f"/api/tickets/{request.ticket_reference}/",
            self.hybrid,
            "partner",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["viewer_role"], "buyer")

    def test_manager_reply_reaches_the_buyer_ticket_thread(self):
        request = self._request(
            created_by=self.buyer,
            assigned_manager=self.manager,
            on_behalf_of=self.buyer,
            shop=self.shop,
        )
        quote = Quote.objects.create(
            quote_request=request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.ACCEPTED,
            total=Decimal("1000.00"),
        )
        reply = self.api
        reply.force_authenticate(user=self.manager)
        response = reply.post(
            f"/api/shop/responses/{quote.id}/reply/",
            {"message": "Manager reply visible to buyer"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        message = QuoteRequestMessage.objects.get(body="Manager reply visible to buyer")
        self.assertEqual(message.sender_role, QuoteRequestMessage.SenderRole.MANAGER)

        ticket = self._get(
            f"/api/tickets/{request.ticket_reference}/",
            self.buyer,
            "client",
        )
        self.assertEqual(ticket.status_code, 200, ticket.content)
        rows = [
            row
            for row in ticket.json()["thread"]
            if row.get("body") == "Manager reply visible to buyer"
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sender_role"], "manager")
        self.assertEqual(rows[0]["actor"]["role"], "manager")
        self.assertIn(rows[0]["actor"]["name"], {self.manager.name, "Your manager"})

    def test_quote_response_sent_shop_rows_stay_hidden_from_the_buyer(self):
        request = self._request(
            created_by=self.buyer,
            assigned_manager=self.manager,
            shop=self.shop,
        )
        QuoteRequestMessage.objects.create(
            quote_request=request,
            sender=self.manager,
            recipient=self.buyer,
            sender_role=QuoteRequestMessage.SenderRole.SHOP,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            message_type=QuoteRequestMessage.MessageType.QUOTE_RESPONSE_SENT,
            body="quote response must remain hidden",
        )
        QuoteRequestMessage.objects.create(
            quote_request=request,
            sender=self.manager,
            recipient=self.buyer,
            sender_role=QuoteRequestMessage.SenderRole.MANAGER,
            recipient_role=QuoteRequestMessage.RecipientRole.CLIENT,
            body="manager reply remains visible",
        )

        ticket = self._get(
            f"/api/tickets/{request.ticket_reference}/",
            self.buyer,
            "client",
        )
        self.assertEqual(ticket.status_code, 200, ticket.content)
        bodies = {row.get("body") for row in ticket.json()["thread"]}
        self.assertNotIn("quote response must remain hidden", bodies)
        self.assertIn("manager reply remains visible", bodies)
