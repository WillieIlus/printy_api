"""Tests for the historical manager-reply role backfill."""

import importlib

from django.apps import apps as django_apps
from django.test import TestCase

from accounts.models import User
from quotes.choices import QuoteStatus
from quotes.models import QuoteRequest, QuoteRequestMessage
from shops.models import Shop


migration = importlib.import_module("quotes.migrations.0017_backfill_manager_replies")


class ManagerReplyBackfillTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(
            email="backfill-buyer@example.com", password="pass", role=User.Role.CLIENT
        )
        self.manager = User.objects.create_user(
            email="backfill-manager@example.com", password="pass", role=User.Role.PARTNER
        )
        self.other_manager = User.objects.create_user(
            email="backfill-other-manager@example.com", password="pass", role=User.Role.PARTNER
        )
        self.printer = User.objects.create_user(
            email="backfill-printer@example.com", password="pass", role=User.Role.PRODUCTION
        )
        self.shop = Shop.objects.create(
            owner=self.printer, name="Backfill Shop", slug="backfill-shop", is_active=True
        )
        self.request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Backfill Buyer",
            status=QuoteStatus.QUOTED,
        )

    def _message(self, request, sender, body, recipient_role="client"):
        return QuoteRequestMessage.objects.create(
            quote_request=request,
            sender=sender,
            recipient=self.buyer,
            sender_role=QuoteRequestMessage.SenderRole.SHOP,
            recipient_role=recipient_role,
            body=body,
        )

    def test_backfill_only_changes_messages_from_the_requests_manager(self):
        manager_reply = self._message(self.request, self.manager, "legacy manager reply")
        shop_reply = self._message(
            self.request,
            self.printer,
            "actual shop reply",
            recipient_role="shop_owner",
        )

        other_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.other_manager,
            customer_name="Other Backfill Buyer",
            status=QuoteStatus.QUOTED,
        )
        unrelated_sender = self._message(
            other_request,
            self.manager,
            "not this request's manager",
        )
        manager_created_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            created_by_manager=self.manager,
            on_behalf_of=self.buyer,
            customer_name="Manager Created Backfill Buyer",
            status=QuoteStatus.QUOTED,
        )
        manager_created_reply = self._message(
            manager_created_request,
            self.manager,
            "manager created request reply",
        )

        migration.backfill_manager_replies(django_apps, None)

        for message in (manager_reply, manager_created_reply):
            message.refresh_from_db()
            self.assertEqual(message.sender_role, QuoteRequestMessage.SenderRole.MANAGER)
        for message in (shop_reply, unrelated_sender):
            message.refresh_from_db()
            self.assertEqual(message.sender_role, QuoteRequestMessage.SenderRole.SHOP)
