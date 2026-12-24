"""Chat contacts, presence, and who the client's quote messages go to."""

from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from accounts.presence import ONLINE_SECONDS, _key
from api.workflow_serializers import QuoteResponseReadSerializer
from jobs.choices import ManagedJobStatus
from jobs.models import JobEvent, ManagedJob
from notifications.models import Notification
from pricing.services.platform_fee_policy import create_quote_financial_split
from quotes.choices import QuoteOfferStatus
from quotes.models import Quote, QuoteRequest, QuoteRequestMessage
from services.pricing.spec_title import _finishing_label
from shops.models import Shop


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChatContactsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.buyer = User.objects.create_user(
            email="chat-client@example.com", password="pass", role=User.Role.CLIENT, name="Wanjiku Buyer"
        )
        self.manager = User.objects.create_user(
            email="chat-manager@example.com", password="pass", role=User.Role.PARTNER, name="Amina Manager"
        )
        UserProfile.objects.update_or_create(
            user=self.manager,
            defaults={"manager_verified": True, "broker_profile_active": True, "avatar": "avatars/amina.png"},
        )
        UserProfile.objects.update_or_create(user=self.buyer, defaults={"avatar": "avatars/wanjiku.png"})
        self.printer = User.objects.create_user(
            email="chat-printer@example.com", password="pass", role=User.Role.PRODUCTION, name="Press Owner"
        )
        self.outsider = User.objects.create_user(
            email="chat-outsider@example.com", password="pass", role=User.Role.CLIENT, name="Other Buyer"
        )
        self.shop = Shop.objects.create(owner=self.printer, name="Mwangaza Press", slug="chat-press", is_active=True)
        self.quote_request = QuoteRequest.objects.create(
            created_by=self.buyer,
            assigned_manager=self.manager,
            status="quoted",
            customer_name="Wanjiku Buyer",
            customer_email="chat-client@example.com",
            request_snapshot={"request_details": {"speed": "faster", "delivery_location": "Westlands"}},
        )
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.manager,
            status=QuoteOfferStatus.SENT,
            total=Decimal("1200.00"),
            sent_at=timezone.now(),
        )

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        client.defaults["HTTP_HOST"] = "localhost"
        return client

    def contacts(self, user):
        response = self.api(user).get("/api/me/contacts/")
        self.assertEqual(response.status_code, 200)
        return response.data["contacts"]

    def reply(self, text="Could we do 800 cards instead?"):
        return self.api(self.buyer).post(
            f"/api/client/responses/{self.quote.id}/reply/",
            {"message_type": "client_change_request", "message": text},
            format="json",
        )

    def test_signed_out_is_refused(self):
        self.assertIn(APIClient().get("/api/me/contacts/", HTTP_HOST="localhost").status_code, (401, 403))

    def test_polling_marks_a_person_online_and_silence_marks_them_away(self):
        key = f"quote:{self.quote_request.id}"
        self.assertFalse(self.contacts(self.buyer)[key]["online"])
        self.assertIsNone(self.contacts(self.buyer)[key]["last_seen_at"])
        self.assertEqual(self.api(self.manager).get("/api/me/changes/").status_code, 200)
        self.assertTrue(self.contacts(self.buyer)[key]["online"])
        cache.set(_key(self.manager.pk), (timezone.now() - timedelta(seconds=ONLINE_SECONDS + 5)).isoformat())
        contact = self.contacts(self.buyer)[key]
        self.assertFalse(contact["online"])
        self.assertIsNotNone(contact["last_seen_at"])

    def test_manager_sees_first_name_and_no_photo_until_the_client_pays(self):
        contact = self.contacts(self.manager)[f"quote:{self.quote_request.id}"]
        self.assertEqual(contact["name"], "Wanjiku")
        self.assertEqual(contact["avatar_url"], "")
        ManagedJob.objects.create(
            title="Cards",
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            source_quote_request=self.quote_request,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
            payment_status="confirmed",
        )
        contact = self.contacts(self.manager)[f"quote:{self.quote_request.id}"]
        self.assertEqual(contact["name"], "Wanjiku Buyer")
        self.assertIn("wanjiku.png", contact["avatar_url"])

    def test_printer_and_client_never_see_each_other(self):
        job = ManagedJob.objects.create(
            title="Cards",
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            status=ManagedJobStatus.PAYMENT_CONFIRMED,
        )
        self.assertEqual({row["name"] for row in self.contacts(self.printer).values()}, {"Amina Manager"})
        self.assertEqual({row["name"] for row in self.contacts(self.buyer).values()}, {"Amina Manager"})
        self.assertIn(f"job:{job.id}:printer", self.contacts(self.manager))
        self.assertEqual(self.contacts(self.outsider), {})

    def test_change_request_reaches_the_manager_and_not_the_shop(self):
        self.assertEqual(self.reply().status_code, 201)
        message = QuoteRequestMessage.objects.get(conversation_type="client_change_request")
        self.assertEqual(message.recipient, self.manager)
        note = Notification.objects.get(user=self.manager, notification_type=Notification.BUYER_CLARIFICATION_SENT)
        self.assertEqual((note.object_type, note.object_id), ("quote_request", self.quote_request.id))
        self.assertFalse(Notification.objects.filter(user=self.printer).exists())

    def test_change_request_still_reaches_the_shop_without_a_manager(self):
        QuoteRequest.objects.filter(pk=self.quote_request.pk).update(assigned_manager=None)
        self.assertEqual(self.reply().status_code, 201)
        self.assertTrue(Notification.objects.filter(user=self.printer).exists())

    def test_conversation_survives_a_new_price_and_stays_private(self):
        self.reply("Could we do 800 cards instead?")
        self.quote.client_quote_status = "superseded"
        self.quote.status = QuoteOfferStatus.REVISED
        self.quote.save()
        newer = Quote.objects.create(
            quote_request=self.quote_request, shop=self.shop, created_by=self.manager,
            status=QuoteOfferStatus.SENT, total=Decimal("1400.00"), sent_at=timezone.now(), revision_number=2,
        )

        def texts(user):
            context = {"request": type("Request", (), {"user": user})()}
            return [row["message"] for row in QuoteResponseReadSerializer(newer, context=context).data["conversation"]]

        self.assertEqual(texts(self.buyer), ["Could we do 800 cards instead?"])
        self.assertEqual(texts(self.manager), ["Could we do 800 cards instead?"])
        self.assertEqual(texts(self.printer), [])

    def test_withdrawing_a_managed_request_works_and_tells_the_manager(self):
        self.quote_request.shop = None
        self.quote_request.save()
        client = self.api(self.buyer)
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(f"/api/quote-requests/{self.quote_request.id}/cancel/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.quote_request.refresh_from_db()
        self.assertEqual(self.quote_request.status, "cancelled")
        self.assertTrue(
            Notification.objects.filter(user=self.manager, template_key="quote_request_cancelled").exists()
        )
        row = self.api(self.manager).get(f"/api/dashboard/partner/quotes/{self.quote_request.id}/").data["quote"]
        self.assertEqual((row["status"], row["status_label"]), ("cancelled", "Withdrawn"))

    def test_unread_quote_messages_are_counted_and_cleared(self):
        key = f"quote:{self.quote_request.id}"
        self.reply()
        self.reply("And matt lamination?")
        self.assertEqual(self.contacts(self.manager)[key]["unread"], 2)
        self.assertEqual(self.contacts(self.buyer)[key]["unread"], 0)
        url = f"/api/quote-requests/{self.quote_request.id}/messages/read/"
        self.assertEqual(self.api(self.outsider).post(url).data, {"marked_read": 0})
        self.assertEqual(self.api(self.manager).post(url).data, {"marked_read": 2})
        self.assertEqual(self.contacts(self.manager)[key]["unread"], 0)

    def test_accepting_does_not_tell_the_shop_the_client_price(self):
        create_quote_financial_split(
            quote=self.quote, production_cost=Decimal("960.00"), broker_client_price=Decimal("1200.00")
        )
        response = self.api(self.buyer).post(f"/api/client/responses/{self.quote.id}/accept/")
        self.assertEqual(response.status_code, 200, response.data)
        accepted = QuoteRequestMessage.objects.filter(
            message_type=QuoteRequestMessage.MessageType.QUOTE_ACCEPTED, direction="inbound"
        )
        self.assertEqual([row.recipient for row in accepted], [self.manager])

    def test_manager_sees_the_speed_and_delivery_area_the_client_asked_for(self):
        url = f"/api/dashboard/partner/quotes/{self.quote_request.id}/"
        self.assertEqual(
            self.api(self.manager).get(url).data["quote"]["client_request"],
            {"speed": "faster", "delivery_location": "Westlands", "notes": "", "quantity": None},
        )

    def test_decline_reaches_the_manager_and_not_the_shop(self):
        response = self.api(self.buyer).post(
            f"/api/client/responses/{self.quote.id}/reject/", {"reason": "too_expensive", "message": "Too much"}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        message = QuoteRequestMessage.objects.get(message_type=QuoteRequestMessage.MessageType.QUOTE_REJECTED)
        self.assertEqual(message.recipient, self.manager)
        self.assertFalse(QuoteRequestMessage.objects.filter(recipient=self.printer).exists())

    def test_job_history_never_names_the_printer_to_the_client(self):
        job = ManagedJob.objects.create(
            title="Cards", client=self.buyer, broker=self.manager, assigned_shop=self.shop,
            status=ManagedJobStatus.IN_PRODUCTION, payment_status="confirmed",
        )
        for actor in (self.printer, self.manager):
            JobEvent.objects.create(managed_job=job, event="printing_started", actor=actor, actor_role="printer" if actor == self.printer else "manager")
        response = self.api(self.buyer).get(f"/api/managed-jobs/{job.id}/card/")
        self.assertEqual(response.status_code, 200)
        names = {item["actor"]["name"] for item in response.data["jobs"][0]["thread"]}
        self.assertNotIn("Press Owner", names)
        self.assertIn("Amina Manager", names)


class FinishingLabelTests(TestCase):
    def test_no_finishing_is_left_out_of_the_label(self):
        self.assertEqual(_finishing_label("none", "business_card"), "")
        self.assertEqual(_finishing_label(["none", "matt_lamination"], "business_card"), "matt lamination")
