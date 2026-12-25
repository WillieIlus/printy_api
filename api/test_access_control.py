"""Access-matrix regressions (role audit).

Pins who can see/do what across guest, buyer, manager, printer, admin:

* a payment is visible only to its payer, staff, or the manager actually
  running its job/quote — never to any manager by role alone, and never to
  printers or other buyers (previously any broker/manager could fetch any
  payment by id, receipt and checkout ids included);
* admin payment detail serializes relations as ids (was a 500);
* a wrong-manager partner job detail is a 404, not a 500;
* buyer-facing quote snapshots never carry margin *type/value* or
  production cost keys;
* shops see a generic artwork filename in listings and downloads (the
  client's original filename can carry their identity); buyers keep it.
"""

import tempfile
from decimal import Decimal
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.utils.functional import SimpleLazyObject
from rest_framework.test import APIClient

from accounts.models import User, UserProfile
from jobs.models import JobAssignment, JobFile, ManagedJob
from payments.models import Payment
from quotes.choices import QuoteOfferStatus, QuoteStatus
from quotes.models import Quote, QuoteRequest
from shops.models import Shop


def _all_keys(obj, found=None):
    found = set() if found is None else found
    if isinstance(obj, dict):
        for key, value in obj.items():
            found.add(str(key))
            _all_keys(value, found)
    elif isinstance(obj, list):
        for item in obj:
            _all_keys(item, found)
    return found


class AccessControlTestCase(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.buyer = User.objects.create_user(email="ac-buyer@test.com", password="pass12345", role="client")
        self.other_buyer = User.objects.create_user(email="ac-buyer2@test.com", password="pass12345", role="client")
        self.manager = User.objects.create_user(email="ac-manager@test.com", password="pass12345", role="broker")
        UserProfile.objects.update_or_create(
            user=self.manager, defaults={"manager_verified": True, "broker_profile_active": True}
        )
        self.other_manager = User.objects.create_user(email="ac-manager2@test.com", password="pass12345", role="broker")
        self.owner = User.objects.create_user(email="ac-owner@test.com", password="pass12345", role="shop_owner")
        self.admin = User.objects.create_superuser(email="ac-admin@test.com", password="pass12345")
        self.shop = Shop.objects.create(owner=self.owner, name="Access Shop", slug="access-shop", is_active=True)
        self.quote_request = QuoteRequest.objects.create(
            shop=self.shop,
            created_by=self.buyer,
            assigned_manager=self.manager,
            customer_name="Access Buyer",
            customer_email="ac-buyer@test.com",
            status=QuoteStatus.CLOSED,
            request_snapshot={
                "customer_pricing": {
                    "currency": "KES",
                    "final_client_price": "798",
                    "gross_margin_type": "percent",
                    "gross_margin_value": "42.50",
                    "production_cost": "500.00",
                }
            },
        )
        self.quote = Quote.objects.create(
            quote_request=self.quote_request,
            shop=self.shop,
            created_by=self.owner,
            status=QuoteOfferStatus.ACCEPTED,
            total=Decimal("798.00"),
        )
        self.job = ManagedJob.objects.create(
            title="Access job",
            source_quote_request=self.quote_request,
            source_quote=self.quote,
            client=self.buyer,
            broker=self.manager,
            assigned_shop=self.shop,
            created_by=self.buyer,
            status="assigned",
            payment_status="confirmed",
        )
        self.assignment = JobAssignment.objects.create(
            managed_job=self.job,
            assigned_shop=self.shop,
            source_quote=self.quote,
            status="accepted",
        )
        self.job_payment = Payment.objects.create(
            managed_job=self.job,
            payer=self.buyer,
            amount=Decimal("798.00"),
            expected_amount=Decimal("798.00"),
            status=Payment.STATUS_PAID,
            mpesa_receipt_number="QKACCESS1",
        )
        self.quote_payment = Payment.objects.create(
            quote=self.quote,
            payer=self.buyer,
            amount=Decimal("798.00"),
            expected_amount=Decimal("798.00"),
            status=Payment.STATUS_PROCESSING,
        )

    def _get_as(self, user, url):
        self.api.force_authenticate(user=user)
        return self.api.get(url)

    # --- payments -----------------------------------------------------------

    def test_other_manager_cannot_view_payments_by_id(self):
        for payment in (self.job_payment, self.quote_payment):
            response = self._get_as(self.other_manager, f"/api/payments/{payment.id}/")
            self.assertEqual(response.status_code, 403, payment.id)

    def test_other_manager_cannot_initiate_stk_for_payment(self):
        self.api.force_authenticate(user=self.other_manager)
        response = self.api.post(
            "/api/payments/stk-push/",
            {"payment_id": self.quote_payment.id, "phone_number": "0722000111"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_payer_broker_and_assigned_manager_can_view(self):
        self.assertEqual(self._get_as(self.buyer, f"/api/payments/{self.job_payment.id}/").status_code, 200)
        # Broker of the job:
        self.assertEqual(self._get_as(self.manager, f"/api/payments/{self.job_payment.id}/").status_code, 200)
        # Assigned manager of the quote request:
        self.assertEqual(self._get_as(self.manager, f"/api/payments/{self.quote_payment.id}/").status_code, 200)

    def test_other_buyer_and_printer_cannot_view_payments(self):
        for user in (self.other_buyer, self.owner):
            response = self._get_as(user, f"/api/payments/{self.job_payment.id}/")
            self.assertEqual(response.status_code, 403, user.email)

    def test_admin_payment_detail_serializes_relations_as_ids(self):
        response = self._get_as(self.admin, f"/api/payments/{self.job_payment.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "paid")

    # --- partner job detail --------------------------------------------------

    def test_wrong_manager_partner_job_detail_is_404_not_500(self):
        response = self._get_as(self.other_manager, f"/api/dashboard/partner/jobs/{self.job.id}/")
        self.assertEqual(response.status_code, 404)

    # --- buyer snapshot economics --------------------------------------------

    def test_buyer_quote_detail_hides_margin_and_cost_keys(self):
        response = self._get_as(self.buyer, f"/api/dashboard/client/quotes/{self.quote_request.id}/")
        self.assertEqual(response.status_code, 200)
        keys = _all_keys(response.data)
        for forbidden in ("gross_margin_type", "gross_margin_value", "production_cost"):
            self.assertNotIn(forbidden, keys)

    # --- artwork filenames -----------------------------------------------------

    def _make_file(self):
        return JobFile.objects.create(
            managed_job=self.job,
            assignment=self.assignment,
            uploaded_by=self.buyer,
            file=SimpleUploadedFile("Wanjiru-Logo-Final.pdf", b"%PDF-1.4 artwork", content_type="application/pdf"),
            original_filename="Wanjiru-Logo-Final.pdf",
            file_type="customer_upload",
            visibility="client",
            status="uploaded",
            version=1,
        )

    def test_printer_sees_generic_filename_buyer_sees_original(self):
        self._make_file()
        printer_response = self._get_as(self.owner, f"/api/managed-jobs/{self.job.id}/files/")
        self.assertEqual(printer_response.status_code, 200)
        names = [row["original_filename"] for row in printer_response.data]
        self.assertEqual(names, ["artwork-v1.pdf"])

        buyer_response = self._get_as(self.buyer, f"/api/managed-jobs/{self.job.id}/files/")
        self.assertEqual(buyer_response.status_code, 200)
        buyer_names = [row["original_filename"] for row in buyer_response.data]
        self.assertEqual(buyer_names, ["Wanjiru-Logo-Final.pdf"])

    def test_printer_download_filename_is_generic(self):
        job_file = self._make_file()
        printer_response = self._get_as(self.owner, f"/api/job-files/{job_file.id}/download/")
        self.assertEqual(printer_response.status_code, 200)
        disposition = printer_response.get("Content-Disposition", "")
        self.assertIn("artwork-v1.pdf", disposition)
        self.assertNotIn("Wanjiru", disposition)

        buyer_response = self._get_as(self.buyer, f"/api/job-files/{job_file.id}/download/")
        self.assertEqual(buyer_response.status_code, 200)
        self.assertIn("Wanjiru-Logo-Final.pdf", buyer_response.get("Content-Disposition", ""))

    # --- development media serving (L1) ----------------------------------------

    def test_private_media_requires_authentication_in_dev(self):
        from config.media_views import serve_media

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "quote_requests" / "2026" / "12").mkdir(parents=True)
            (root / "quote_requests" / "2026" / "12" / "artwork.pdf").write_bytes(b"%PDF private")
            (root / "avatars").mkdir()
            (root / "avatars" / "me.png").write_bytes(b"png")
            factory = RequestFactory()
            with override_settings(MEDIA_ROOT=tmp):
                guest = factory.get("/media/quote_requests/2026/12/artwork.pdf")
                guest.user = SimpleLazyObject(lambda: type("U", (), {"is_authenticated": False})())
                self.assertEqual(serve_media(guest, "quote_requests/2026/12/artwork.pdf").status_code, 403)

                authed = factory.get("/media/quote_requests/2026/12/artwork.pdf")
                authed.user = self.buyer
                self.assertEqual(serve_media(authed, "quote_requests/2026/12/artwork.pdf").status_code, 200)

                public = factory.get("/media/avatars/me.png")
                public.user = SimpleLazyObject(lambda: type("U", (), {"is_authenticated": False})())
                self.assertEqual(serve_media(public, "avatars/me.png").status_code, 200)
