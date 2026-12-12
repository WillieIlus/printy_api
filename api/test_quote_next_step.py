"""Quote rows expose the same owner/next-action shape as job rows."""
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from jobs.quote_next_step import resolve_quote_next_step
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import ManagerCalculatorQuote, Quote, QuoteRequest
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class QuoteNextStepTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(
            email="quote-next-buyer@example.test",
            password="pass12345",
            role=User.Role.CLIENT,
            name="Quote Buyer",
        )
        self.manager = User.objects.create_user(
            email="quote-next-manager@example.test",
            password="pass12345",
            role=User.Role.PARTNER,
            partner_profile_enabled=True,
            name="Quote Manager",
        )
        self.shop = Shop.objects.create(
            owner=User.objects.create_user(
                email="quote-next-shop@example.test",
                password="pass12345",
                role=User.Role.PRODUCTION,
            ),
            name="Quote Next Press",
            slug="quote-next-press",
            is_active=True,
        )

    def _request(self, *, status=QuoteStatus.SUBMITTED, quote_status=None, sent_at=None):
        quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Quote Buyer",
            customer_email=self.buyer.email,
            status=status,
        )
        quote = None
        if quote_status is not None:
            quote = Quote.objects.create(
                quote_request=quote_request,
                shop=self.shop,
                created_by=self.manager,
                status=quote_status,
                total=Decimal("1500.00"),
                sent_at=sent_at or timezone.now(),
            )
        return quote_request, quote

    def _auth(self, user):
        self.api.force_authenticate(user=user)
        return self.api

    def test_unresponded_quote_belongs_to_the_manager(self):
        quote_request, _ = self._request()
        manager_step = resolve_quote_next_step(
            quote_request=quote_request, viewer_role="manager"
        )
        self.assertEqual(manager_step["owner_role"], "manager")
        self.assertTrue(manager_step["is_mine"])
        self.assertEqual(manager_step["next_action"]["label"], "Prepare and send the quote")
        self.assertEqual(
            manager_step["next_action"]["target"],
            f"/app/manager/quotes/{quote_request.id}",
        )

        buyer_step = resolve_quote_next_step(
            quote_request=quote_request, viewer_role="buyer"
        )
        self.assertEqual(buyer_step["owner_role"], "manager")
        self.assertFalse(buyer_step["is_mine"])

    def test_sent_quote_belongs_to_the_buyer(self):
        quote_request, _ = self._request(
            status=QuoteStatus.QUOTED, quote_status=QuoteOfferStatus.SENT
        )
        buyer_step = resolve_quote_next_step(
            quote_request=quote_request, viewer_role="buyer"
        )
        self.assertEqual(buyer_step["owner_role"], "buyer")
        self.assertTrue(buyer_step["is_mine"])
        self.assertEqual(buyer_step["next_action"]["label"], "Review the quote")
        self.assertEqual(
            buyer_step["next_action"]["target"],
            f"/app/buyer/orders/{quote_request.id}?type=request",
        )

        manager_step = resolve_quote_next_step(
            quote_request=quote_request, viewer_role="manager"
        )
        self.assertEqual(manager_step["owner_role"], "buyer")
        self.assertFalse(manager_step["is_mine"])
        self.assertEqual(manager_step["next_action"]["label"], "Waiting on the client")

    def test_accepted_but_unpaid_quote_asks_the_buyer_to_pay(self):
        quote_request, _ = self._request(
            status=QuoteStatus.ACCEPTED, quote_status=QuoteOfferStatus.ACCEPTED
        )
        buyer_step = resolve_quote_next_step(
            quote_request=quote_request, viewer_role="buyer"
        )
        self.assertEqual(buyer_step["owner_role"], "buyer")
        self.assertTrue(buyer_step["is_mine"])
        self.assertEqual(buyer_step["next_action"]["label"], "Pay to start")

        manager_step = resolve_quote_next_step(
            quote_request=quote_request, viewer_role="manager"
        )
        self.assertFalse(manager_step["is_mine"])
        self.assertEqual(manager_step["next_action"]["label"], "Waiting on payment")

    def test_buyer_quote_feed_carries_next_step(self):
        quote_request, _ = self._request(
            status=QuoteStatus.ACCEPTED, quote_status=QuoteOfferStatus.ACCEPTED
        )
        response = self._auth(self.buyer).get("/api/calculator/buyer-quotes/")
        self.assertEqual(response.status_code, 200)
        rows = [row for row in response.json() if row.get("item_type") == "quote_request"]
        row = next(row for row in rows if row["quote_request"]["id"] == quote_request.id)
        self.assertEqual(row["next_step"]["owner_role"], "buyer")
        self.assertTrue(row["next_step"]["is_mine"])
        self.assertEqual(row["next_step"]["next_action"]["label"], "Pay to start")

    def test_manager_board_and_dashboard_use_the_same_waiting_definition(self):
        self._request(status=QuoteStatus.SUBMITTED)
        self._request(status=QuoteStatus.QUOTED, quote_status=QuoteOfferStatus.SENT)
        self._request(status=QuoteStatus.ACCEPTED, quote_status=QuoteOfferStatus.ACCEPTED)

        board = self._auth(self.manager).get("/api/dashboard/partner/quotes/")
        self.assertEqual(board.status_code, 200)
        rows = board.json()["results"]
        waiting_on_manager = [
            row for row in rows if row["next_step"]["is_mine"]
        ]
        waiting_on_client = [
            row for row in rows if row["next_step"]["owner_role"] == "buyer"
        ]
        unresponded = [row for row in rows if row["section"] == "unresponded"]
        self.assertEqual(len(waiting_on_manager), 1)
        self.assertEqual(len(waiting_on_client), 2)
        self.assertEqual(len(unresponded), len(waiting_on_manager))

        counts = self._auth(self.manager).get("/api/dashboard/counts/")
        self.assertEqual(counts.status_code, 200)
        self.assertEqual(counts.json()["counts"]["new_requests"], len(waiting_on_manager))
        self.assertEqual(
            counts.json()["counts"]["quotes_awaiting_client"], len(waiting_on_client)
        )

    def test_calculator_quote_carries_next_step(self):
        ManagerCalculatorQuote.objects.create(
            manager=self.manager,
            client_name="Calculator Client",
            status=ManagerCalculatorQuote.Status.DRAFT,
        )
        response = self._auth(self.manager).get("/api/manager-quotes/")
        self.assertEqual(response.status_code, 200)
        row = response.json()["results"][0]
        self.assertEqual(row["next_step"]["owner_role"], "manager")
        self.assertTrue(row["next_step"]["is_mine"])
        self.assertEqual(row["next_step"]["next_action"]["label"], "Send the quote")
