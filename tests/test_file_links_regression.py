"""Regression tests for file links, private-file URL policy and renderers.

Covers Fix 1:
- production default renderer is JSON only (browsable kept in DEBUG);
- JobFile / QuoteRequestAttachment / GuestArtworkPreview errors stay JSON
  even when the browser sends Accept: text/html;
- public image URLs are absolute; private files never emit /media/ URLs;
- deprecated QuoteAttachment / QuoteItemAttachment read serializers expose no file URL.
"""
from __future__ import annotations

import io
import tempfile
from decimal import Decimal

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import ManagerLock, User, UserProfile
from catalog.choices import PricingMode, ProductKind, ProductStatus
from catalog.models import Product, ProductImage
from config.settings import _default_renderer_classes
from jobs.messaging import job_files_for
from jobs.models import JobFile, ManagedJob
from quotes.models import (
    Quote,
    QuoteAttachment,
    QuoteRequest,
    QuoteRequestAttachment,
)
from quotes.pending_artwork import create_pending_artwork_upload
from quotes.request_brief import build_quote_request_brief
from api.quote_serializers import (
    QuoteAttachmentSerializer,
    QuoteItemAttachmentSerializer as QuoteItemReadAttachmentSerializer,
)
from api.serializers import QuoteItemAttachmentSerializer as ApiQuoteItemAttachmentSerializer
from shops.models import Shop
from workflow.views import WorkflowBrowsableAPIRenderer, WorkflowJobViewSet


def _image_bytes(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 80, 30)).save(buf, format=fmt)
    return buf.getvalue()


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FileLinksRegressionTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.mkdtemp(prefix="printy_file_links_media_")
        self.override = override_settings(MEDIA_ROOT=self.media_dir, MEDIA_URL="/media/")
        self.override.enable()
        self.addCleanup(self.override.disable)

        self.buyer = User.objects.create_user(
            email="fl-buyer@example.test", password="pass", role=User.Role.CLIENT, name="Fl Buyer"
        )
        self.other_buyer = User.objects.create_user(
            email="fl-other-buyer@example.test", password="pass", role=User.Role.CLIENT, name="Fl Other"
        )
        self.manager = User.objects.create_user(
            email="fl-manager@example.test", password="pass", role=User.Role.PARTNER, name="Fl Manager"
        )
        manager_profile, _ = UserProfile.objects.get_or_create(user=self.manager)
        manager_profile.manager_verified = True
        manager_profile.broker_profile_active = True
        manager_profile.manager_public_opt_in = True
        manager_profile.manager_speciality = "Cards"
        manager_profile.avatar = "/media/avatars/3/manager.png"
        manager_profile.save()

        self.printer = User.objects.create_user(
            email="fl-printer@example.test", password="pass", role=User.Role.PRODUCTION, name="Fl Printer"
        )
        printer_profile, _ = UserProfile.objects.get_or_create(user=self.printer)
        printer_profile.avatar = "/media/avatars/7/shop.png"
        printer_profile.save()

        self.admin = User.objects.create_superuser(
            email="fl-admin@example.test", password="pass", name="Fl Admin"
        )
        self.shop = Shop.objects.create(
            owner=self.printer,
            name="Fl Print Shop",
            slug="fl-print-shop",
            is_active=True,
            is_public=True,
        )
        self.quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Fl Buyer",
            customer_email=self.buyer.email,
            status="submitted",
        )
        self.attachment = QuoteRequestAttachment.objects.create(
            quote_request=self.quote_request,
            file=SimpleUploadedFile("fl-artwork.pdf", b"%PDF-1.4 fl artwork"),
            name="fl-artwork.pdf",
        )
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.manager,
            status="sent",
            total=Decimal("1000.00"),
        )
        self.quote_attachment = QuoteAttachment.objects.create(
            quote=self.quote,
            file=SimpleUploadedFile("fl-quote.pdf", b"%PDF-1.4 fl quote attachment"),
            name="fl-quote.pdf",
        )
        self.job = ManagedJob.objects.create(
            title="Fl job",
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            source_quote_request=self.quote_request,
            source_quote=self.quote,
            status="assigned",
            payment_status="confirmed",
        )
        self.job_file = JobFile.objects.create(
            managed_job=self.job,
            file=SimpleUploadedFile("fl-job.pdf", b"%PDF-1.4 fl job file"),
            original_filename="fl-job.pdf",
            file_type="artwork",
            visibility="client",
        )

    def _client(self, user=None):
        api = APIClient()
        if user is not None:
            api.force_authenticate(user=user)
        return api

    def _assert_json_not_html(self, response, expected_status):
        self.assertEqual(response.status_code, expected_status, getattr(response, "content", b"")[:300])
        self.assertIn("application/json", response.get("Content-Type", "").lower())
        self.assertNotIn("text/html", response.get("Content-Type", "").lower())
        body = response.content.decode("utf-8", "replace").lower()
        self.assertNotIn("<html", body)
        self.assertNotIn("rest_framework", body)

    # --- renderers ---------------------------------------------------------

    def test_production_default_renderers_are_json_only_browsable_only_in_debug(self):
        prod = _default_renderer_classes(False)
        debug = _default_renderer_classes(True)
        self.assertEqual(prod, ["rest_framework.renderers.JSONRenderer"])
        self.assertIn("rest_framework.renderers.BrowsableAPIRenderer", debug)
        with override_settings(DEBUG=False):
            renderers = WorkflowJobViewSet().get_renderers()
            self.assertEqual([type(r) for r in renderers], [JSONRenderer])
        with override_settings(DEBUG=True):
            types = [type(r) for r in WorkflowJobViewSet().get_renderers()]
            self.assertIn(WorkflowBrowsableAPIRenderer, types)

    # --- download endpoints: file or JSON 401/403/404, never HTML ----------

    def test_job_file_download_roles_and_html_accept(self):
        url = f"/api/job-files/{self.job_file.id}/download/"
        for user in (self.buyer, self.manager, self.printer):
            ok = self._client(user).get(url, HTTP_ACCEPT="text/html")
            self.assertEqual(ok.status_code, 200)
            self.assertIn("application/pdf", ok.get("Content-Type", "").lower())
            self.assertEqual(b"".join(ok.streaming_content), b"%PDF-1.4 fl job file")
        for user in (self.other_buyer, None):
            denied = self._client(user).get(url, HTTP_ACCEPT="text/html")
            self._assert_json_not_html(denied, 403 if user else 401)
        missing = self._client(self.buyer).get("/api/job-files/999999/download/", HTTP_ACCEPT="text/html")
        self._assert_json_not_html(missing, 404)

    def test_quote_request_attachment_download_roles_and_html_accept(self):
        url = f"/api/quote-request-attachments/{self.attachment.id}/download/"
        for user in (self.buyer, self.manager, self.admin):
            ok = self._client(user).get(url, HTTP_ACCEPT="text/html")
            self.assertEqual(ok.status_code, 200)
            self.assertIn("application/pdf", ok.get("Content-Type", "").lower())
            self.assertEqual(b"".join(ok.streaming_content), b"%PDF-1.4 fl artwork")
        for user, expected in ((self.other_buyer, 403), (None, 401)):
            denied = self._client(user).get(url, HTTP_ACCEPT="text/html")
            self._assert_json_not_html(denied, expected)
        missing = self._client(self.buyer).get(
            "/api/quote-request-attachments/999999/download/", HTTP_ACCEPT="text/html"
        )
        self._assert_json_not_html(missing, 404)

    def test_guest_artwork_preview_success_and_errors_never_html(self):
        upload = create_pending_artwork_upload(
            uploaded_file=SimpleUploadedFile("fl-preview.png", _image_bytes("PNG"), content_type="image/png"),
            session_key="fl-session",
        )
        guest = self._client()
        preview_url = f"/api/calculator/artwork-upload/{upload.token}/preview/"
        ok = guest.get(preview_url, HTTP_ACCEPT="text/html")
        self.assertEqual(ok.status_code, 200)
        self.assertIn("image/png", ok.get("Content-Type", "").lower())
        self.assertEqual(b"".join(ok.streaming_content), _image_bytes("PNG"))

        missing = guest.get(
            "/api/calculator/artwork-upload/does-not-exist/preview/", HTTP_ACCEPT="text/html"
        )
        self._assert_json_not_html(missing, 404)

        upload.expires_at = upload.expires_at.replace(year=2000)
        upload.save(update_fields=["expires_at"])
        expired = guest.get(preview_url, HTTP_ACCEPT="text/html")
        self._assert_json_not_html(expired, 410)

    # --- private files never emit /media/ URLs -----------------------------

    def test_request_brief_artwork_uses_authenticated_download_endpoint(self):
        rf = APIRequestFactory()
        request = rf.get("/")
        brief = build_quote_request_brief(
            self.quote_request,
            include_buyer_contact=True,
            viewer_role="buyer",
            request=request,
        )
        url = brief["artwork_files"][0]["url"]
        self.assertIn(f"/api/quote-request-attachments/{self.attachment.id}/download/", url)
        self.assertTrue(url.startswith("http://testserver/"))
        self.assertNotIn("/media/", url)

        response = self._client(self.buyer).get(f"/api/quote-requests/{self.quote_request.id}/brief/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("/media/", response.json()["artwork_files"][0]["url"])
        self.assertIn("/api/quote-request-attachments/", response.json()["artwork_files"][0]["url"])

    def test_job_messages_files_use_download_endpoint_and_hide_deprecated_urls(self):
        rf = APIRequestFactory()
        request = rf.get("/")
        rows = job_files_for(self.job, "client", request=request)
        by_name = {row["name"]: row for row in rows}
        self.assertIn("fl-artwork.pdf", by_name)
        self.assertIn(f"/api/quote-request-attachments/{self.attachment.id}/download/", by_name["fl-artwork.pdf"]["url"])
        self.assertNotIn("/media/", by_name["fl-artwork.pdf"]["url"])
        # Deprecated QuoteAttachment is still represented by name/id but never a file URL.
        if "fl-quote.pdf" in by_name:
            self.assertEqual(by_name["fl-quote.pdf"]["url"], "")
        for row in rows:
            self.assertNotIn("/media/", row["url"])

    def test_deprecated_attachment_serializers_do_not_expose_file_field(self):
        self.assertNotIn("file", QuoteAttachmentSerializer().fields)
        self.assertNotIn("file", QuoteItemReadAttachmentSerializer().fields)
        self.assertNotIn("file", ApiQuoteItemAttachmentSerializer().fields)
        self.assertEqual(set(QuoteAttachmentSerializer(self.quote_attachment).data.keys()), {"id", "name", "created_at"})

    # --- public image URLs are absolute ------------------------------------

    def test_featured_manager_photo_is_absolute(self):
        for index in range(3):
            user = User.objects.create(
                email=f"fl-featured-{index}@example.test",
                role=User.Role.PARTNER,
                name=f"Featured {index}",
                first_name=f"Featured{index}",
            )
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.manager_verified = True
            profile.manager_public_opt_in = True
            profile.manager_speciality = "Cards"
            profile.avatar = f"manager_photos/featured-{index}.jpg"
            profile.save()
        response = self._client().get("/api/public/print-managers/featured/")
        self.assertEqual(response.status_code, 200)
        rows = response.json()["results"]
        self.assertGreaterEqual(len(rows), 3)
        for row in rows:
            self.assertTrue(row["photo"].startswith("http://testserver/media/"), row)
            self.assertNotIn("/media/media/", row["photo"])
        self.assertTrue(
            any(row["photo"].startswith("http://testserver/media/manager_photos/") for row in rows)
        )

    def test_profile_manager_photo_and_avatar_are_absolute(self):
        profile = self.manager.profile
        profile.manager_photo.save("fl-headshot.png", ContentFile(_image_bytes("PNG")), save=True)
        profile.avatar = f"/media/avatars/{self.manager.id}/pic.png"
        profile.save(update_fields=["avatar", "updated_at"])
        response = self._client(self.manager).get("/api/profiles/me/")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["manager_photo"].startswith("http://testserver/media/manager_photos/"), body["manager_photo"])
        self.assertTrue(body["avatar"].startswith("http://testserver/media/avatars/"), body["avatar"])

        user_me = self._client(self.manager).get("/api/users/me/")
        self.assertEqual(user_me.status_code, 200)
        self.assertTrue(user_me.json()["avatar"].startswith("http://testserver/media/avatars/"))

    def test_my_managers_photo_and_shop_logo_are_absolute(self):
        ManagerLock.objects.create(buyer=self.buyer, manager=self.manager)
        my_managers = self._client(self.buyer).get("/api/client-portal/my-managers/")
        self.assertEqual(my_managers.status_code, 200)
        row = next(r for r in my_managers.json()["results"] if r["id"] == self.manager.id)
        self.assertEqual(row["photo"], f"http://testserver/media/avatars/3/manager.png")

        shops = self._client(self.manager).get("/api/public/shops/")
        self.assertEqual(shops.status_code, 200)
        shop_rows = shops.json().get("results", shops.json())
        shop_row = next(r for r in shop_rows if r["slug"] == self.shop.slug)
        self.assertEqual(shop_row["logo"], f"http://testserver/media/avatars/7/shop.png")

    def test_product_image_urls_are_absolute(self):
        product = Product.objects.create(
            name="Fl Product",
            slug="fl_product",
            pricing_mode=PricingMode.SHEET,
            product_kind=ProductKind.FLAT,
            status=ProductStatus.PUBLISHED,
            is_active=True,
            is_public=True,
            default_finished_width_mm=90,
            default_finished_height_mm=55,
            min_quantity=100,
        )
        ProductImage.objects.create(
            product=product,
            image=ContentFile(_image_bytes("PNG"), name="fl_product.png"),
            is_primary=True,
        )
        response = self._client().get("/api/public/products/")
        self.assertEqual(response.status_code, 200)
        rows = response.json()["products"]
        row = next(p for p in rows if p["slug"] == "fl_product")
        self.assertTrue(row["images"][0]["image"].startswith("http://testserver/media/products/"), row)
        self.assertTrue(row["primary_image"].startswith("http://testserver/media/products/"), row)

        options = self._client().get(f"/api/public/products/{product.id}/options/")
        self.assertEqual(options.status_code, 200)
        self.assertTrue(options.json()["images"][0]["image"].startswith("http://testserver/media/products/"))
        self.assertTrue(options.json()["primary_image"].startswith("http://testserver/media/products/"))
