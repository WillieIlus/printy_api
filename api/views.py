"""
DRF viewsets and API views.
"""
import math
import uuid

from django.shortcuts import get_object_or_404
from django.http import HttpResponse, JsonResponse
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db.models import Q

from common.geo import haversine_km
from common.media import absolute_media_url
from rest_framework import generics, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.views import APIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.serializers import ModelSerializer

from api.manager_quote_views import _PublicQuoteThrottle
from api.permissions import PrintManagerMarketplaceAccess
from common.renderers import ForceJSONNegotiationForActionsMixin
from accounts.models import ManagerWorkPhoto, User, UserProfile
from accounts.serializers import UserSerializer
from accounts.services.roles import CANONICAL_PARTNER_ROLE, resolve_user_roles
from accounts.services.roles import promote_to_shop_owner
from accounts.validators import validate_manager_photo
from catalog.models import Product
from inventory.models import Machine, Paper
from pricing.models import FinishingRate, PrintingRate, VolumeDiscount
from quotes.choices import QuoteStatus
from quotes.models import QuoteItem, QuoteItemAttachment, QuoteItemFinishing, QuoteRequest, QuoteShareLink, Quote
from quotes.services_match_shops import find_shops_for_spec
from quotes.services import build_preview_price_response, calculate_quote_item
from quotes.draft_files import ensure_calculator_draft_file, ensure_calculator_draft_file_for_request
from quotes.draft_pdf import pdf_unavailable_payload, render_calculator_draft_pdf
from quotes.whatsapp_formatter import format_quote_for_whatsapp
from quotes.builder_service import send_quote_request_item_to_shop
from shops.models import Shop
from shops.services import can_manage_shop

from .filters import QuoteFilterSet
from .permissions import (
    IsQuoteRequestBuyer,
    IsQuoteRequestItemBuyer,
    IsQuoteRequestSeller,
    IsShopOwner,
    IsStaffUser,
    PublicReadOnly,
)
from .serializers import QuoteCalculatorInputSerializer
from catalog.models import ProductImage
from catalog.services import public_products_queryset, public_shop_products_queryset
from .serializers import (
    MatchShopsInputSerializer,
    MatchShopsResponseSerializer,
    QuoteSharePublicSerializer,
    CatalogProductSerializer,
    CatalogProductWithShopSerializer,
    FinishingRateSerializer,
    GalleryProductOptionsSerializer,
    MachineSerializer,
    PaperSerializer,
    PrintingRateSerializer,
    ProductImageSerializer,
    ProductImageUploadSerializer,
    ProductListSerializer,
    ProductSerializer,
    ProductWriteSerializer,
    ProfileSerializer,
    PublicShopListSerializer,
    QuoteCreateSerializer,
    QuoteDetailSerializer,
    QuoteItemAddSerializer,
    QuoteItemAttachmentSerializer,
    QuoteItemAttachmentUploadSerializer,
    QuoteItemWithBreakdownSerializer,
    QuoteItemReadSerializer,
    QuoteItemWriteSerializer,
    QuoteCalculatorInputSerializer,
    QuoteRequestCreateSerializer,
    QuoteRequestPatchSerializer,
    QuoteRequestReadSerializer,
    ShopSerializer,
    TweakAndAddSerializer,
    TweakedItemReadSerializer,
    VolumeDiscountSerializer,
)
from .quote_serializers import (
    QuoteRequestCustomerDetailSerializer,
    QuoteRequestCustomerListSerializer,
    QuoteRequestShopDetailSerializer,
    QuoteRequestShopListSerializer,
    QuoteDetailSerializer,
)


# ---------------------------------------------------------------------------
# Public / Buyer
# ---------------------------------------------------------------------------


class PublicShopViewSet(viewsets.ReadOnlyModelViewSet):
    """GET /api/public/shops/ — list active shops. GET /api/public/shops/{slug}/catalog/ — catalog.

    Restricted to printing managers and shop staff: buyers only ever deal with
    printing managers, never with printers or their shops.
    """

    permission_classes = [PrintManagerMarketplaceAccess]
    serializer_class = PublicShopListSerializer
    lookup_field = "slug"
    lookup_url_kwarg = "slug"

    def get_queryset(self):
        return Shop.objects.filter(is_active=True, is_public=True).select_related(
            "owner__profile"
        ).exclude(
            slug__isnull=True
        ).exclude(slug="")

    def get_serializer_class(self):
        if self.action == "catalog":
            return CatalogProductSerializer
        return PublicShopListSerializer

    @action(detail=True, methods=["get"], url_path="catalog")
    def catalog(self, request, slug=None):
        """GET /api/public/shops/{slug}/catalog/ — active public products for this shop.

        The shop is resolved first (so inactive/unknown slugs still 404 and
        listing permissions still apply); the serialized payload then caches
        briefly — catalogs change when a shop edits products, not per-view,
        and anonymous/manager browsing is the hot path.
        """
        shop = self.get_object()
        from django.conf import settings as dj_settings
        from django.core.cache import cache as dj_cache

        ttl = int(getattr(dj_settings, "PRINTY_SHOP_CATALOG_CACHE_SECONDS", 120))
        cache_key = f"public-shop-catalog:{slug}:{request.get_host()}"
        if ttl > 0:
            cached = dj_cache.get(cache_key)
            if cached is not None:
                return Response(cached)
        products = public_shop_products_queryset(shop).select_related("category").prefetch_related(
            "finishing_options__finishing_rate",
            "images",
        )
        products_data = CatalogProductSerializer(
            products, many=True, context={"request": request, "shop": shop}
        ).data
        shop_data = PublicShopListSerializer(shop, context={"request": request}).data
        payload = {"shop": shop_data, "products": products_data}
        if ttl > 0:
            try:
                dj_cache.set(cache_key, payload, ttl)
            except Exception:
                pass
        return Response(payload)

class ShopRateCardView(APIView):
    """
    GET /api/shops/{slug}/rate-card/ — rate card for a shop.
    Returns printing rates, paper prices, and finishing services for a printing
    manager (or shop staff) to build a marked-up rate card. Buyers never see
    raw printer rates.
    """

    permission_classes = [PrintManagerMarketplaceAccess]

    def get(self, request, shop_slug):
        shop = get_object_or_404(Shop, slug=shop_slug, is_active=True)

        # Printing: from PrintingRate via Machine (shop's machines). Default rates first.
        printing = []
        for rate in (
            PrintingRate.objects.filter(machine__shop=shop, is_active=True)
            .select_related("machine")
            .order_by("-is_default", "sheet_size", "color_mode")[:50]
        ):
            duplex_breakdown = rate.get_duplex_price_breakdown()
            printing.append({
                "sheet_size": rate.sheet_size,
                "color_mode": rate.get_color_mode_display() or rate.color_mode,
                "price_per_side": str(rate.single_price),
                "price_double_sided": str(duplex_breakdown["total_per_sheet"]),
                "duplex_surcharge": str(rate.duplex_surcharge),
                "duplex_surcharge_enabled": rate.duplex_surcharge_enabled,
                "duplex_surcharge_min_gsm": rate.duplex_surcharge_min_gsm,
                "duplex_override_used": duplex_breakdown["duplex_override_used"],
                "is_default": rate.is_default,
            })
        # Dedupe by sheet_size+color_mode (keep first)
        seen = set()
        printing_deduped = []
        for p in printing:
            key = (p["sheet_size"], p["color_mode"])
            if key not in seen:
                seen.add(key)
                printing_deduped.append(p)

        # Paper: computed per-sheet price = paper + printing (per sheet size)
        # Buyers see single/double; owners see breakdown (paper + printing)
        from decimal import Decimal
        from pricing.choices import ColorMode

        is_owner = request.user.is_authenticated and getattr(shop, "owner_id", None) == request.user.id

        # Build printing lookup by sheet_size (prefer default rate, then COLOR)
        printing_by_sheet = {}
        for rate in PrintingRate.objects.filter(
            machine__shop=shop, is_active=True
        ).select_related("machine").order_by("-is_default", "sheet_size", "color_mode"):
            key = rate.sheet_size
            if key not in printing_by_sheet:
                printing_by_sheet[key] = rate

        paper = []
        for p in Paper.objects.filter(shop=shop, is_active=True, selling_price__gt=0).order_by("sheet_size", "gsm", "paper_type")[:50]:
            pr = printing_by_sheet.get(p.sheet_size)
            paper_sell = Decimal(str(p.selling_price))
            if pr:
                duplex_breakdown = pr.get_duplex_price_breakdown(paper=p)
                single = paper_sell + pr.single_price
                double = paper_sell + duplex_breakdown["total_per_sheet"]
            else:
                duplex_breakdown = None
                single = paper_sell
                double = paper_sell

            row = {
                "gsm": p.gsm,
                "paper_type": p.get_paper_type_display() or p.paper_type,
                "sheet_size": p.sheet_size,
                "single_price": str(single),
                "double_price": str(double),
                "duplex_surcharge_enabled": pr.duplex_surcharge_enabled if pr else False,
                "duplex_surcharge": str(duplex_breakdown["duplex_surcharge"].quantize(Decimal("0.01"))) if duplex_breakdown else "0.00",
                "duplex_surcharge_min_gsm": pr.duplex_surcharge_min_gsm if pr else None,
            }
            if is_owner and pr:
                row["price_per_sheet"] = str(p.selling_price)
                row["printing_single"] = str(pr.single_price)
                row["printing_double"] = str(duplex_breakdown["total_per_sheet"])
            paper.append(row)

        # Finishing: from FinishingRate
        finishing = []
        for f in FinishingRate.objects.filter(shop=shop, is_active=True).order_by("name")[:50]:
            finishing.append({
                "id": f.id,
                "name": f.name,
                "category": "",
                "price": str(f.price),
                "charge_by": f.display_unit_label or f.get_charge_unit_display() or f.charge_unit,
                "is_default": False,
            })

        return Response({
            "printing": printing_deduped,
            "paper": paper,
            "finishing": finishing,
            "is_owner": is_owner,
        })


class ShopRateCardForCalculatorView(APIView):
    """
    GET /api/shops/{slug}/rate-card-for-calculator/ — demo-compatible rate card.
    Returns templates, papers, printing_rates, finishing_rates, materials for the
    calculator. Restricted to printing managers and shop staff.
    """

    permission_classes = [PrintManagerMarketplaceAccess]

    def get(self, request, shop_slug):
        shop = get_object_or_404(Shop, slug=shop_slug, is_active=True)

        # Templates from active public products.
        products = public_shop_products_queryset(shop).prefetch_related(
            "finishing_options__finishing_rate", "impositions"
        ).select_related("category")[:50]

        templates = []
        for p in products:
            sheet_size = p.default_sheet_size or "SRA3"
            imp = p.impositions.filter(sheet_size=sheet_size, is_default=True).first()
            if not imp:
                imp = p.impositions.filter(sheet_size=sheet_size).first()
            copies = imp.copies_per_sheet if imp else max(1, p.get_copies_per_sheet(sheet_size))

            finishing_opts = [
                {
                    "finishing_rate": opt.finishing_rate_id,
                    "is_default": opt.is_default,                }
                for opt in p.finishing_options.select_related("finishing_rate").all()
                if opt.finishing_rate.is_active
            ]

            templates.append({
                "id": p.id,
                "name": p.name,
                "description": p.description or "",
                "category": p.category.slug if p.category else "general",
                "pricing_mode": p.pricing_mode,
                "default_finished_width_mm": p.default_finished_width_mm or 0,
                "default_finished_height_mm": p.default_finished_height_mm or 0,
                "default_sides": p.default_sides,
                "min_quantity": p.min_quantity or 100,
                "default_sheet_size": sheet_size,
                "copies_per_sheet": copies,
                "min_gsm": p.min_gsm,
                "max_gsm": p.max_gsm,
                "finishing_options": finishing_opts,
                "badge": "Popular" if getattr(p, "is_popular", False) else None,
            })

        # Papers
        papers = []
        for p in Paper.objects.filter(shop=shop, is_active=True, selling_price__gt=0).order_by("sheet_size", "gsm")[:50]:
            pt = p.paper_type
            if hasattr(pt, "value"):
                pt = pt.value
            papers.append({
                "id": p.id,
                "sheet_size": p.sheet_size,
                "gsm": p.gsm,
                "paper_type": str(pt) if pt else "UNCOATED",
                "selling_price": str(p.selling_price),
                "is_active": p.is_active,
            })

        # Printing rates (dedupe by sheet_size+color_mode)
        printing_rates = []
        seen_pr = set()
        for r in PrintingRate.objects.filter(
            machine__shop=shop, is_active=True
        ).order_by("-is_default", "sheet_size", "color_mode")[:50]:
            key = (r.sheet_size, r.color_mode)
            if key not in seen_pr:
                seen_pr.add(key)
                duplex_breakdown = r.get_duplex_price_breakdown()
                printing_rates.append({
                    "id": r.id,
                    "sheet_size": r.sheet_size,
                    "color_mode": r.color_mode,
                    "single_price": str(r.single_price),
                    "double_price": str(duplex_breakdown["total_per_sheet"]) if duplex_breakdown["total_per_sheet"] is not None else None,
                    "duplex_override_price": str(r.double_price) if r.double_price is not None else None,
                    "duplex_surcharge": str(r.duplex_surcharge),
                    "duplex_surcharge_enabled": r.duplex_surcharge_enabled,
                    "duplex_surcharge_min_gsm": r.duplex_surcharge_min_gsm,
                    "is_active": r.is_active,
                })

        # Finishing rates
        finishing_rates = []
        for f in FinishingRate.objects.filter(shop=shop, is_active=True).order_by("name")[:50]:
            finishing_rates.append({
                "id": f.id,
                "name": f.name,
                "charge_unit": f.charge_unit,
                "price": str(f.price),
                "setup_fee": str(f.setup_fee) if f.setup_fee else None,
                "min_qty": f.min_qty,
                "is_active": f.is_active,
            })

        materials = []

        return Response({
            "templates": templates,
            "papers": papers,
            "printing_rates": printing_rates,
            "finishing_rates": finishing_rates,
            "materials": materials,
        })


class PublicAllProductsView(APIView):
    """GET /api/public/products/ — active public catalog products."""

    permission_classes = [AllowAny]

    def get(self, request):
        products = (
            public_products_queryset()
            .select_related("category")
            .prefetch_related(
                "finishing_options__finishing_rate",
                "images",
            )
        )
        data = CatalogProductWithShopSerializer(products, many=True, context={"request": request}).data
        return Response({"products": data})


class ShopsNearbyView(APIView):
    """
    GET /api/shops/nearby/?lat=...&lng=...&radius=10
    Bounding box pre-filter, then Haversine distance. Sorted by distance ascending.
    Optionally filter by exact radius (km). Returns distance_km per shop.
    Restricted to printing managers and shop staff.
    """

    permission_classes = [PrintManagerMarketplaceAccess]

    def get(self, request):
        lat_s = request.query_params.get("lat")
        lng_s = request.query_params.get("lng")
        radius_s = request.query_params.get("radius", "10")

        if lat_s is None or lng_s is None:
            return Response({"results": []})

        try:
            lat = float(lat_s)
            lng = float(lng_s)
            radius_km = float(radius_s)
        except (ValueError, TypeError):
            return Response({"results": []})

        if radius_km <= 0 or radius_km > 500:
            return Response({"results": []})

        if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
            return Response({"results": []})

        lat_delta = radius_km / 111.0
        lng_scale = max(0.01, math.cos(math.radians(lat)))
        lng_delta = radius_km / (111.0 * lng_scale)

        lat_min = lat - lat_delta
        lat_max = lat + lat_delta
        lng_min = lng - lng_delta
        lng_max = lng + lng_delta

        shops = (
            Shop.objects.filter(
                is_active=True,
                latitude__isnull=False,
                longitude__isnull=False,
                latitude__gte=lat_min,
                latitude__lte=lat_max,
                longitude__gte=lng_min,
                longitude__lte=lng_max,
            )
            .exclude(slug__isnull=True)
            .exclude(slug="")
        )

        # Compute Haversine distance, filter by exact radius, sort by distance
        results_with_distance = []
        for shop in shops:
            shop_lat = float(shop.latitude)
            shop_lng = float(shop.longitude)
            dist_km = haversine_km(lat, lng, shop_lat, shop_lng)
            if dist_km <= radius_km:
                results_with_distance.append((shop, round(dist_km, 2)))

        results_with_distance.sort(key=lambda x: x[1])

        data = []
        for shop, dist_km in results_with_distance:
            item = PublicShopListSerializer(shop, context={"request": request}).data
            item["distance_km"] = dist_km
            data.append(item)

        return Response({"results": data})


# ---------------------------------------------------------------------------
# Profile (User as Profile - frontend compatibility)
# ---------------------------------------------------------------------------


class ProfileMeView(APIView):
    """GET/PATCH /api/profiles/me/ — current user as Profile-like structure."""

    permission_classes = [IsAuthenticated]

    def _get_profile(self, user):
        profile, _ = UserProfile.objects.get_or_create(user=user)
        return profile

    def get(self, request):
        serializer = ProfileSerializer(self._get_profile(request.user), context={"request": request})
        return Response(serializer.data)

    def patch(self, request):
        profile = self._get_profile(request.user)
        serializer = ProfileSerializer(profile, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(ProfileSerializer(profile, context={"request": request}).data)


def _sync_avatar_from_manager_photo(profile: UserProfile) -> None:
    """Keep the legacy avatar URL aligned with the public manager headshot.

    The featured-managers list and `is_public_profile` read `avatar`; the guided
    profile uploads `manager_photo`. Without this sync a manager can upload a
    valid public photo and still be invisible.
    """
    if not profile.manager_photo:
        return
    try:
        url = profile.manager_photo.url
    except ValueError:
        return
    if url and profile.avatar != url:
        profile.avatar = url
        profile.save(update_fields=["avatar", "updated_at"])


class ProfileAvatarUploadView(APIView):
    """POST /api/profiles/me/avatar/ - upload the signed-in user's profile image.

    Accepts ``avatar`` for the legacy dashboard avatar and ``manager_photo``
    for the validated public manager portrait. A manager photo goes through the
    same JPEG/PNG/WebP, size and minimum-dimension validator as the staff admin.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        manager_photo = request.FILES.get("manager_photo")
        uploaded_file = manager_photo or request.FILES.get("avatar")

        if not uploaded_file:
            return Response(
                {"avatar": ["Choose an image to upload."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if manager_photo is not None:
            try:
                validate_manager_photo(manager_photo)
            except ValidationError as exc:
                return Response(
                    {"manager_photo": list(exc.messages)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            profile.manager_photo = manager_photo
            profile.save(update_fields=["manager_photo", "updated_at"])
            _sync_avatar_from_manager_photo(profile)
            return Response(ProfileSerializer(profile, context={"request": request}).data, status=status.HTTP_200_OK)

        # Audit #9: extension allowlist, 5MB cap and a magic-byte check. The
        # old code trusted the client's Content-Type and renamed any unknown
        # extension (including .svg/.html) to .jpg, then stored it publicly.
        from common.uploads import AVATAR, validate_upload

        try:
            checked = validate_upload(uploaded_file, AVATAR)
        except ValueError as exc:
            return Response({"avatar": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)

        saved_path = default_storage.save(
            f"avatars/{request.user.id}/{uuid.uuid4().hex}.{checked.extension}",
            uploaded_file,
        )
        profile.avatar = default_storage.url(saved_path)
        profile.save(update_fields=["avatar", "updated_at"])

        return Response(ProfileSerializer(profile, context={"request": request}).data, status=status.HTTP_200_OK)


def _manager_profile_bundle(request, profile: UserProfile) -> dict:
    photos = []
    if profile.manager_photo:
        headshot_url = absolute_media_url(request, profile.manager_photo) or ""
        photos.append(
            {
                "id": "headshot",
                "kind": "headshot",
                "status": "approved",
                "caption": None,
                "altCustom": None,
                "position": 0,
                "thumb": headshot_url,
                "card": headshot_url,
                "full": headshot_url,
            }
        )
    for photo in ManagerWorkPhoto.objects.filter(user=profile.user).order_by("position", "id"):
        url = absolute_media_url(request, photo.image)
        if not url:
            continue
        photos.append(
            {
                "id": str(photo.id),
                "kind": "sample" if photo.kind == ManagerWorkPhoto.KIND_SAMPLE else photo.kind,
                "status": photo.status,
                "caption": photo.caption or None,
                "altCustom": None,
                "position": photo.position,
                "thumb": url,
                "card": url,
                "full": url,
            }
        )

    user = profile.user
    display_name = (
        str(profile.public_display_name or "").strip()
        or str(getattr(user, "name", "") or "").strip()
        or "Print manager"
    )
    profile_payload = {
        "managerId": str(profile.public_id),
        "displayName": display_name,
        "bio": profile.bio or None,
        "businessName": profile.manager_business_name or None,
        "specialties": profile.manager_specialties or [],
        "areas": profile.manager_areas or [],
        "deliveryOptions": profile.manager_delivery_options or [],
        "languages": profile.manager_languages or [],
        "yearsInPrint": profile.manager_years_in_print,
        "turnaroundHours": profile.manager_turnaround_hours,
        "turnaroundIsEstimate": bool(profile.manager_turnaround_is_estimate),
        "availability": profile.manager_availability or "available",
        "phone": profile.phone or None,
        "whatsapp": profile.manager_whatsapp or None,
        "verificationStatus": "verified" if profile.manager_verified else "pending",
        "publicOptIn": bool(profile.manager_public_opt_in),
        "speciality": profile.manager_speciality or "",
        "acceptsNewJobs": bool(profile.accepts_new_jobs),
        "maxConcurrentJobs": int(profile.max_concurrent_jobs or 0),
        "isPublic": bool(
            profile.manager_verified
            and profile.is_public_profile
            and getattr(user, "is_active", False)
        ),
        "pendingHeadshotId": None,
        "approvedHeadshotId": "headshot" if profile.manager_photo else None,
    }
    checks = [
        (bool(profile.manager_photo), "add a profile photo"),
        (bool(profile.bio), "write a short bio"),
        (bool(profile.manager_specialties), "pick what you print"),
        (bool(profile.manager_areas), "say where you deliver"),
        (sum(1 for photo in photos if photo["kind"] == "sample") >= 3, "add work photos to reach 100%"),
        (bool(profile.manager_public_opt_in), "opt in to the public manager list"),
        (bool(str(profile.manager_speciality or "").strip()), "add a one-line public speciality"),
    ]
    done = sum(1 for ok, _ in checks if ok)
    missing = [label for ok, label in checks if not ok]
    progress = {
        "percent": round((done / len(checks)) * 100),
        "missing": missing,
        "nextAction": missing[0] if missing else None,
    }
    return {"profile": profile_payload, "photos": photos, "progress": progress, "publicView": profile_payload}


class ManagerProfileBundleView(APIView):
    """GET/PATCH /api/profiles/me/manager-profile/ — guided manager profile."""

    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _profile(self, user):
        profile, _ = UserProfile.objects.get_or_create(user=user)
        return profile

    def get(self, request):
        return Response(_manager_profile_bundle(request, self._profile(request.user)))

    def patch(self, request):
        profile = self._profile(request.user)
        mapping = {
            "displayName": "public_display_name",
            "bio": "bio",
            "businessName": "manager_business_name",
            "specialties": "manager_specialties",
            "areas": "manager_areas",
            "deliveryOptions": "manager_delivery_options",
            "languages": "manager_languages",
            "yearsInPrint": "manager_years_in_print",
            "turnaroundHours": "manager_turnaround_hours",
            "turnaroundIsEstimate": "manager_turnaround_is_estimate",
            "availability": "manager_availability",
            "whatsapp": "manager_whatsapp",
            "publicOptIn": "manager_public_opt_in",
            "speciality": "manager_speciality",
            "acceptsNewJobs": "accepts_new_jobs",
            "maxConcurrentJobs": "max_concurrent_jobs",
        }
        if "phone" in request.data:
            # Audit #3: phone goes through the canonical writer, never a raw setattr.
            from accounts.services.phone import set_profile_phone

            set_profile_phone(request.user, request.data.get("phone") or "", verified=False)
            profile.refresh_from_db()
        update_fields = []
        for key, field in mapping.items():
            if key in request.data:
                value = request.data.get(key)
                if key in {"specialties", "areas", "deliveryOptions", "languages"}:
                    if isinstance(value, str):
                        value = [part.strip() for part in value.split(",") if part.strip()]
                    elif not isinstance(value, list):
                        value = []
                if key in {"yearsInPrint", "turnaroundHours"} and value in ("", None):
                    value = None
                if key == "turnaroundIsEstimate":
                    value = bool(value)
                if key in {"publicOptIn", "acceptsNewJobs"}:
                    value = value in (True, "true", "True", "1", 1)
                if key == "speciality":
                    value = str(value or "").strip()[:120]
                if key == "maxConcurrentJobs":
                    try:
                        value = max(0, int(value))
                    except (TypeError, ValueError):
                        value = 0
                setattr(profile, field, value)
                update_fields.append(field)
        if update_fields:
            profile.save(update_fields=[*update_fields, "updated_at"])
        return Response(_manager_profile_bundle(request, profile))


class ManagerProfilePhotoUploadView(APIView):
    """POST /api/profiles/me/manager-profile/photos/ — headshot or work sample."""

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        upload = request.FILES.get("file")
        if not upload:
            return Response({"error": "Choose an image to upload."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            validate_manager_photo(upload)
        except ValidationError as exc:
            return Response({"error": "; ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
        kind = str(request.data.get("kind") or "sample")
        if kind == "headshot":
            profile.manager_photo = upload
            profile.save(update_fields=["manager_photo", "updated_at"])
            _sync_avatar_from_manager_photo(profile)
        else:
            count = ManagerWorkPhoto.objects.filter(user=request.user, kind=ManagerWorkPhoto.KIND_SAMPLE).count()
            ManagerWorkPhoto.objects.create(
                user=request.user,
                kind=ManagerWorkPhoto.KIND_SAMPLE,
                status=ManagerWorkPhoto.STATUS_APPROVED,
                image=upload,
                caption=str(request.data.get("caption") or ""),
                position=count,
            )
        return Response(_manager_profile_bundle(request, profile), status=status.HTTP_201_CREATED)


class ProfileCreateView(APIView):
    """POST /api/profiles/ — create profile (returns current user as profile)."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        profile, created = UserProfile.objects.get_or_create(user=request.user)
        serializer = ProfileSerializer(profile, context={"request": request})
        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ProfileDetailView(generics.RetrieveAPIView):
    """GET /api/profiles/{id}/ â€” fetch your own profile."""

    permission_classes = [IsAuthenticated]
    serializer_class = ProfileSerializer

    def get_queryset(self):
        return UserProfile.objects.filter(user=self.request.user)


class UserMeCompatView(generics.RetrieveUpdateAPIView):
    """GET/PATCH /api/users/me/ â€” frontend-compatible alias for current user."""

    permission_classes = [IsAuthenticated]
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user


# ---------------------------------------------------------------------------
# Quote requests (buyer)
# ---------------------------------------------------------------------------


class QuoteRequestViewSet(viewsets.ModelViewSet):
    """
    Buyer: POST /api/quote-requests/ (create draft)
    Buyer: GET /api/quote-requests/ (list own), GET /api/quote-requests/{id}/ (read own)
    Buyer: POST /api/quote-requests/{id}/submit/ (status -> SUBMITTED)
    Seller: POST /api/quote-requests/{id}/price/ (seller calculates, status -> PRICED)
    Seller: POST /api/quote-requests/{id}/send/ (status -> SENT)
    """

    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        from django.db.models import Q
        user = self.request.user
        # Both buyer (created_by) and seller (shop owner) can see quote requests
        return QuoteRequest.objects.filter(
            Q(created_by=user) | Q(shop__owner=user)
        )

    def get_serializer_class(self):
        if self.action == "create":
            return QuoteRequestCreateSerializer
        if self.action in ("update", "partial_update"):
            return QuoteRequestPatchSerializer
        if self.action == "list":
            return QuoteRequestCustomerListSerializer  # Works for both buyer and seller list
        return QuoteRequestReadSerializer  # Detail; get_serializer overrides per-object

    def get_serializer(self, *args, **kwargs):
        if self.action == "retrieve" and args and hasattr(args[0], "created_by_id"):
            obj = args[0]
            if obj.created_by_id == self.request.user.id:
                kwargs.setdefault("context", self.get_serializer_context())
                return QuoteRequestCustomerDetailSerializer(*args, **kwargs)
            kwargs.setdefault("context", self.get_serializer_context())
            return QuoteRequestShopDetailSerializer(*args, **kwargs)
        return super().get_serializer(*args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            QuoteRequestReadSerializer(serializer.instance, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer):
        serializer.save()

    def update(self, request, *args, **kwargs):
        qr = self.get_object()
        if qr.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        if qr.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Only draft quote requests can be updated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().update(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="submit")
    def submit(self, request, pk=None):
        """Buyer: submit draft (status -> SUBMITTED)."""
        qr = self.get_object()
        if qr.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        if qr.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Only draft quote requests can be submitted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        qr.status = QuoteStatus.SUBMITTED
        qr.save(update_fields=["status", "updated_at"])
        return Response(QuoteRequestReadSerializer(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="price")
    def price(self, request, pk=None):
        """Seller: calculate & lock prices, create Quote, set QuoteRequest -> quoted."""
        from django.db import transaction
        from django.utils import timezone
        from quotes.pricing_service import compute_and_store_pricing

        qr = self.get_object()
        if qr.shop.owner_id != request.user.id:
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        if qr.status != QuoteStatus.SUBMITTED:
            return Response(
                {"detail": "Only submitted quote requests can be priced."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            for item in qr.items.all():
                compute_and_store_pricing(item)
            total = sum((i.line_total or 0) for i in qr.items.all())
            now = timezone.now()
            rev = qr.quotes.count() + 1
            quote = Quote.objects.create(
                quote_request=qr,
                shop=qr.shop,
                created_by=request.user,
                status=Quote.SENT,
                total=total,
                sent_at=now,
                pricing_locked_at=now,
                revision_number=rev,
            )
            qr.items.update(quote=quote)
            qr.status = QuoteStatus.QUOTED
            qr.save(update_fields=["status", "updated_at"])
        return Response(QuoteRequestReadSerializer(qr, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="send")
    def send(self, request, pk=None):
        """Seller: ensure Quote sent (no-op if already quoted)."""
        qr = self.get_object()
        if qr.shop.owner_id != request.user.id:
            return Response({"detail": "Not your shop."}, status=status.HTTP_403_FORBIDDEN)
        if qr.status not in (QuoteStatus.SUBMITTED, QuoteStatus.QUOTED):
            return Response(
                {"detail": "Only submitted or quoted requests can be sent."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if qr.status == QuoteStatus.SUBMITTED:
            return self.price(request, pk)
        return Response(QuoteRequestReadSerializer(qr, context={"request": request}).data)


class CalculatorDraftViewSet(ForceJSONNegotiationForActionsMixin, viewsets.ViewSet):
    json_only_actions = frozenset({"download_pdf"})

    """
    GET /api/quote-drafts/active/?shop=<slug> — get or create one active draft per (user, shop).
    GET /api/quote-drafts/{id}/ — retrieve draft (owner only).
    POST /api/quote-drafts/{id}/preview-price/ — preview price for typing reveal.
    POST /api/quote-drafts/{id}/request-quote/ — submit draft (status -> SUBMITTED).
    """

    permission_classes = [IsAuthenticated]

    def list(self, request):
        """GET /api/quote-drafts/ — list user's draft quotes."""
        drafts = QuoteRequest.objects.filter(
            created_by=request.user, status=QuoteStatus.DRAFT
        ).select_related("shop").order_by("-created_at")
        return Response(QuoteRequestReadSerializer(drafts, many=True, context={"request": request}).data)

    @action(detail=False, methods=["get"], url_path="active")
    def active(self, request):
        return Response(
            {"detail": "Shop-scoped quote drafts are disabled. Use /api/calculator/drafts/ for client drafts."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def retrieve(self, request, pk=None):
        """GET /api/quote-drafts/{id}/ — buyer retrieves own draft."""
        draft = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=pk)
        if draft.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        if draft.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Not a draft."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(QuoteRequestReadSerializer(draft, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="preview-price")
    def preview_price(self, request, pk=None):
        """POST /api/quote-drafts/{id}/preview-price/ — preview price for typing reveal."""
        draft = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=pk)
        if draft.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        if draft.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Only draft quotes can be previewed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = build_preview_price_response(draft)
        return Response(data)

    @action(detail=True, methods=["post"], url_path="request-quote")
    def request_quote(self, request, pk=None):
        return Response(
            {"detail": "Client quote-draft shop routing is disabled. Use /api/intake/submit/ for client quote requests."},
            status=status.HTTP_400_BAD_REQUEST,
        )
        """POST /api/quote-drafts/{id}/request-quote/ — submit draft (status -> SUBMITTED)."""
        draft = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=pk)
        if draft.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        if draft.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Only draft quotes can be submitted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        draft.status = QuoteStatus.SUBMITTED
        draft.save(update_fields=["status", "updated_at"])
        return Response(QuoteRequestReadSerializer(draft, context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="download-pdf")
    def download_pdf(self, request, pk=None):
        draft = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=pk)
        if draft.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        try:
            pdf_bytes = render_calculator_draft_pdf(draft)
        except Exception:
            return JsonResponse(pdf_unavailable_payload(), status=status.HTTP_503_SERVICE_UNAVAILABLE)
        if not pdf_bytes:
            return JsonResponse(pdf_unavailable_payload(), status=status.HTTP_503_SERVICE_UNAVAILABLE)
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="quote-draft-shop-{draft.shop.slug}-{draft.id}.pdf"'
        return response


# ---------------------------------------------------------------------------
# Quote calculator (staff-only, live preview)
# ---------------------------------------------------------------------------


class QuoteCalculatorView(APIView):
    """
    POST /api/calculator/quote-item/
    Returns pricing JSON without saving. Staff-only.
    """

    permission_classes = [IsAuthenticated, IsStaffUser]

    def post(self, request):
        serializer = QuoteCalculatorInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        from services.quote_calculator import calculate_quote_item

        result = calculate_quote_item(
            product_id=data["product_id"],
            quantity=data["quantity"],
            width_mm=data.get("width_mm"),
            height_mm=data.get("height_mm"),
            paper_id=data.get("paper_id"),
            grammage=data.get("grammage"),
            paper_type=data.get("paper_type") or None,
            sheet_size=data.get("sheet_size") or None,
            finishing_ids=data.get("finishing_ids") or [],
            machine_id=data.get("machine_id"),
            sides=data.get("sides", "SIMPLEX"),
            color_mode=data.get("color_mode", "COLOR"),
            overhead_percent=data.get("overhead_percent"),
            margin_percent=data.get("margin_percent"),
        )
        return Response(result.to_dict())


# ---------------------------------------------------------------------------
# Public quote share (GET /api/share/<token>/)
# ---------------------------------------------------------------------------


class QuoteSharePublicView(APIView):
    """
    GET /api/share/<token>/ — public quote summary (no private shop settings).
    No auth required. Token must be valid and not expired.
    """

    permission_classes = [AllowAny]

    def get(self, request, token):
        from django.utils import timezone

        link = get_object_or_404(
            QuoteShareLink.objects.select_related("quote__shop", "quote__quote_request"),
            token=token,
        )
        if link.expires_at and timezone.now() > link.expires_at:
            return Response(
                {"detail": "This share link has expired."},
                status=status.HTTP_410_GONE,
            )
        quote = link.quote
        quote = Quote.objects.filter(pk=quote.pk).select_related(
            "shop", "quote_request"
        ).prefetch_related(
            "items__product",
            "items__paper",
            "items__finishings__finishing_rate",
        ).first()
        if quote is not None and getattr(quote, "client_quote_status", "") == "voided":
            return Response(
                {
                    "state": "voided",
                    "detail": "This quote was withdrawn because the job moved to another manager.",
                },
                status=status.HTTP_410_GONE,
            )
        serializer = QuoteSharePublicSerializer(quote)
        return Response(serializer.data)


class PublicQuoteTokenView(APIView):
    """GET /api/q/<token>/ — the public quote page behind /q/[token].

    Resolves a QuoteShareLink token to a safe, contact-free projection:
    manager name + verified flag, job spec, client price, ready-by and the
    quote expiry. Never carries manager (or client) phone/email. States:
    ok | expired | updated (newer version exists) | accepted, and a generic
    404 for unknown tokens. UTM/referrer arriving on this visit are stored
    on the quote request first-touch (fill-blank only).
    """

    permission_classes = [AllowAny]
    throttle_classes = [_PublicQuoteThrottle]

    def get(self, request, token):
        from django.utils import timezone

        # Manager calculator quotes (law 47): hashed-token lookup first.
        from quotes.manager_calculator_quotes import mark_viewed, public_payload, resolve_public_token
        from quotes.models import ManagerCalculatorQuote

        calculator_record = resolve_public_token(token)
        if calculator_record is not None:
            if calculator_record.status == ManagerCalculatorQuote.Status.VOIDED:
                response = Response(
                    {
                        "state": "voided",
                        "detail": "This quote was withdrawn because the job moved to another manager.",
                    },
                    status=status.HTTP_410_GONE,
                )
                response["Cache-Control"] = "private, no-store"
                return response
            if calculator_record.status == ManagerCalculatorQuote.Status.DRAFT:
                response = Response(
                    {"state": "invalid", "detail": "This link is not valid."},
                    status=status.HTTP_404_NOT_FOUND,
                )
                response["Cache-Control"] = "private, no-store"
                return response
            mark_viewed(calculator_record, actor=request.user if getattr(request.user, "is_authenticated", False) else None)
            response = Response(public_payload(calculator_record, viewer=getattr(request, "user", None)))
            response["Cache-Control"] = "private, no-store"
            return response

        from api.quote_serializers import QuoteShareItemPublicSerializer
        from api.workflow_serializers import (
            _client_visible_quote_total,
            _quote_financial_split_client_total,
        )
        from accounts.services.roles import is_broker
        from jobs.job_codes import job_code as _job_code
        from quotes.choices import QuoteOfferStatus
        from quotes.speed_offer import buyer_speed_from_snapshot, buyer_speed_options_from_snapshot
        from quotes.traffic_source import apply_traffic_source, traffic_source_from_request

        generic_invalid = {"state": "invalid", "detail": "This link is not valid."}
        link = (
            QuoteShareLink.objects.select_related(
                "quote__shop",
                "quote__quote_request",
                "quote__quote_request__assigned_manager",
                "quote__created_by",
            )
            .filter(token=token)
            .first()
        )
        if link is None:
            response = Response(generic_invalid, status=status.HTTP_404_NOT_FOUND)
            response["Cache-Control"] = "private, no-store"
            return response

        quote = link.quote
        quote_request = quote.quote_request
        now = timezone.now()
        if getattr(quote, "client_quote_status", "") == "voided":
            response = Response(
                {
                    "state": "voided",
                    "detail": "This quote was withdrawn because the job moved to another manager.",
                },
                status=status.HTTP_410_GONE,
            )
            response["Cache-Control"] = "private, no-store"
            return response

        # Capture this visit's traffic source (fill-blank; first touch wins).
        changed = apply_traffic_source(
            quote_request, traffic_source_from_request(request)
        )
        if changed:
            quote_request.save(update_fields=[*changed, "updated_at"])

        expires_at = quote.expires_at or link.expires_at
        quote_expired = bool(
            quote.status == QuoteOfferStatus.EXPIRED
            or getattr(quote, "client_quote_status", "") == "expired"
            or (
                expires_at is not None
                and expires_at <= now
                and quote.status != QuoteOfferStatus.ACCEPTED
            )
        )
        link_expired = bool(link.expires_at and link.expires_at <= now)

        newest = (
            quote_request.quotes.exclude(status=QuoteOfferStatus.PENDING)
            .order_by("-id")
            .first()
        )
        is_updated = bool(
            newest
            and newest.pk != quote.pk
            and newest.status
            in {
                QuoteOfferStatus.SENT,
                QuoteOfferStatus.REVISED,
                QuoteOfferStatus.MODIFIED,
                QuoteOfferStatus.ACCEPTED,
            }
        ) or getattr(quote, "client_quote_status", "") == "superseded"

        if link_expired or quote_expired:
            state = "expired"
        elif is_updated:
            state = "updated"
        elif quote.status == QuoteOfferStatus.ACCEPTED:
            state = "accepted"
        else:
            state = "ok"

        assigned_manager = getattr(quote_request, "assigned_manager", None)
        manager = assigned_manager
        if manager is None:
            manager = getattr(quote_request, "created_by_manager", None)
        if manager is None and quote.created_by is not None and is_broker(quote.created_by):
            manager = quote.created_by
        manager_name = ""
        manager_verified = False
        if manager is not None:
            profile = UserProfile.objects.filter(user_id=manager.pk).first()
            if profile is not None:
                # "Verified" is shown only when a manager is actually assigned to
                # this request (not inferred from creator links on unassigned rows).
                manager_verified = bool(profile.manager_verified) and assigned_manager is not None
                manager_name = str(
                    getattr(profile, "public_display_name", "") or ""
                ).strip()
            manager_name = manager_name or str(getattr(manager, "name", "") or "").strip()

        total = _client_visible_quote_total(
            quote.total,
            quote.response_snapshot,
            client_total=_quote_financial_split_client_total(quote),
        )
        speed = buyer_speed_from_snapshot(quote.response_snapshot) if quote.response_snapshot else {}
        ready_at = getattr(quote, "estimated_ready_at", None) or (speed or {}).get("ready_by")
        ready_label = (
            getattr(quote, "human_ready_text", "")
            or getattr(quote, "turnaround_label", "")
            or (speed or {}).get("label", "")
        )

        job = quote_request.managed_jobs.order_by("-id").first()
        user = getattr(request, "user", None)
        is_owner = bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and user.pk
            in {quote_request.created_by_id, quote_request.on_behalf_of_id}
        )
        payment_id = None
        payment_status = ""
        payment_outcome_value = None
        if is_owner and quote.status == QuoteOfferStatus.ACCEPTED:
            from payments.models import Payment
            from payments.outcomes import payment_outcome

            payment = Payment.objects.filter(quote=quote).order_by("-id").first()
            if payment is not None:
                payment_id = payment.id
                payment_status = payment.status
                payment_outcome_value = payment_outcome(payment)

        try:
            from quotes.artwork_review import payment_block_reason

            artwork_block_reason = payment_block_reason(quote_request)
        except Exception:  # pragma: no cover - never fail the public page on this
            artwork_block_reason = ""

        payload = {
            "state": state,
            "quote_id": quote.id,
            "quote_request_id": quote_request.id,
            "reference": quote.quote_reference or "",
            "manager_name": manager_name,
            "manager_verified": manager_verified,
            "items": QuoteShareItemPublicSerializer(
                quote.items.select_related("product", "paper").prefetch_related(
                    "finishings__finishing_rate"
                ),
                many=True,
            ).data,
            "price": {"amount": str(total) if total is not None else None, "currency": "KES"},
            "ready_at": ready_at.isoformat() if hasattr(ready_at, "isoformat") else (ready_at or None),
            "ready_label": ready_label or "",
            # Buyer-safe speed timeline: label/time only, never cost or uplift.
            "speed": speed or None,
            "speed_options": buyer_speed_options_from_snapshot(quote.response_snapshot) if quote.response_snapshot else [],
            "expires_at": expires_at.isoformat() if expires_at else None,
            "job_code": _job_code(job) if job is not None else "",
            "payment_id": payment_id,
            "payment_status": payment_status,
            # Owner-only buyer outcome (same gating as payment_id above).
            "payment_outcome": payment_outcome_value,
            "artwork_block_reason": artwork_block_reason or "",
        }
        if state == "expired":
            # An expired share link is a dead quote: the holder only needs to
            # know it expired and who to ask for a fresh one. Price, line
            # items, readiness and the job code must not keep circulating on
            # a forwarded link (access-matrix audit, L6). The manager's
            # public name stays — the buyer already dealt with them.
            payload["items"] = []
            payload["price"] = {"amount": None, "currency": "KES"}
            payload["ready_at"] = None
            payload["ready_label"] = ""
            payload["speed"] = None
            payload["speed_options"] = []
            payload["job_code"] = ""
        if state == "updated" and newest is not None and newest.pk != quote.pk:
            newest_link = newest.share_links.order_by("-id").first()
            payload["new_token"] = newest_link.token if newest_link is not None else ""
        response = Response(payload)
        response["Cache-Control"] = "private, no-store"
        return response


# ---------------------------------------------------------------------------
# Staff quoting API (/api/quotes/) — staff-only, full control
# ---------------------------------------------------------------------------


class QuoteViewSet(viewsets.ModelViewSet):
    """
    Staff-only quoting API.
    POST /api/quotes/ — create quote draft
    GET /api/quotes/ — list quotes (filterable: status, date range, created_by, product)
    GET /api/quotes/{id}/ — detail with items + pricing breakdown
    POST /api/quotes/{id}/send/ — mark SENT, lock pricing, store whatsapp_message + sent_at
    """

    permission_classes = [IsAuthenticated, IsStaffUser]
    filterset_class = QuoteFilterSet
    filter_backends = [DjangoFilterBackend]

    def get_permissions(self):
        # Sharing checks ownership of the specific request inside the action.
        if self.action == "share":
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_queryset(self):
        return QuoteRequest.objects.select_related("shop", "created_by").prefetch_related(
            "items__product",
            "items__paper",
            "items__machine",
            "items__finishings__finishing_rate",
        ).order_by("-created_at")

    def get_serializer_class(self):
        if self.action == "create":
            return QuoteCreateSerializer
        return QuoteDetailSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            QuoteDetailSerializer(serializer.instance).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer):
        quote_request = serializer.save()
        draft_file = ensure_calculator_draft_file_for_request(user=self.request.user, draft=quote_request)
        sync_quote_request_from_file(draft_file, quote_request)

    @action(detail=True, methods=["post"], url_path="whatsapp-preview")
    def whatsapp_preview(self, request, pk=None):
        """POST /api/quotes/{id}/whatsapp-preview/ — returns { message }."""
        quote = self.get_object()
        shop = quote.shop
        message = format_quote_for_whatsapp(
            quote,
            company_name=shop.name or "",
            company_phone=shop.phone_number or "",
            turnaround="2-3 business days",
            payment_terms=None,
        )
        return Response({"message": message})

    @action(detail=True, methods=["post"], url_path="share")
    def share(self, request, pk=None):
        """
        POST /api/quotes/{id}/share/ — create share link, return { share_url, whatsapp_text }.
        Uses or creates Quote for the share link. Optional body: { expires_at: "2025-12-31T23:59:59Z" }.
        """
        import secrets
        from django.conf import settings
        from django.utils import timezone

        from shops.services import can_manage_quotes

        quote_request = self.get_object()
        shop = quote_request.shop
        user = request.user
        manager = quote_request.assigned_manager or quote_request.created_by_manager
        allowed = (
            user.is_staff
            or user.id in {
                quote_request.assigned_manager_id,
                quote_request.created_by_manager_id,
                quote_request.created_by_id,
                quote_request.on_behalf_of_id,
            }
            or (shop is not None and can_manage_quotes(shop, user))
        )
        if not allowed:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        # Get or create Quote for sharing
        quote = quote_request.get_latest_quote()
        # Only staff may create an offer as a side effect of sharing.
        if not quote and (not user.is_staff or shop is None):
            return Response(
                {"detail": "Send a quote on this request before sharing it.", "code": "no_quote_to_share"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not quote:
            from quotes.pricing_service import compute_and_store_pricing
            from django.db import transaction

            with transaction.atomic():
                for item in quote_request.items.all():
                    compute_and_store_pricing(item)
                total = sum((i.line_total or 0) for i in quote_request.items.all())
                now = timezone.now()
                quote = Quote.objects.create(
                    quote_request=quote_request,
                    shop=shop,
                    created_by=request.user,
                    status=Quote.SENT,
                    total=total,
                    sent_at=now,
                    pricing_locked_at=now,
                    revision_number=1,
                )
                quote_request.items.update(quote=quote)
                quote_request.status = QuoteStatus.QUOTED
                quote_request.save(update_fields=["status", "updated_at"])

        expires_at = None
        if isinstance(request.data, dict) and request.data.get("expires_at"):
            try:
                from django.utils.dateparse import parse_datetime
                expires_at = parse_datetime(request.data["expires_at"])
            except (TypeError, ValueError):
                pass

        token = secrets.token_urlsafe(32)
        frontend_url = getattr(settings, "FRONTEND_URL", "https://printy.ke").rstrip("/")
        share_url = f"{frontend_url}/share/{token}"

        QuoteShareLink.objects.create(
            quote=quote,
            token=token,
            expires_at=expires_at,
            created_by=request.user,
        )

        whatsapp_text = format_quote_for_whatsapp(
            quote_request,
            # A managed request is signed by the manager: the buyer never sees the shop.
            company_name=(getattr(manager, "name", "") or "Your print manager") if manager else (getattr(shop, "name", "") or ""),
            company_phone="" if manager else (getattr(shop, "phone_number", "") or ""),
            turnaround=quote.turnaround_label or "To be confirmed",
            payment_terms=None,
            share_url=share_url,
        )

        return Response({
            "share_url": share_url,
            "whatsapp_text": whatsapp_text,
        })

    @action(detail=True, methods=["post"], url_path="send")
    def send(self, request, pk=None):
        """Mark quote as SENT, lock pricing on all items, generate and store whatsapp_message + sent_at."""
        from django.db import transaction
        from django.utils import timezone

        from quotes.pricing_service import compute_and_store_pricing

        quote = self.get_object()

        if quote.status not in (QuoteStatus.DRAFT, QuoteStatus.QUOTED):
            return Response(
                {"detail": "Only DRAFT or QUOTED quotes can be sent."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        shop = quote.shop
        with transaction.atomic():
            for item in quote.items.all():
                compute_and_store_pricing(item)
                item.pricing_locked_at = now
                item.save(update_fields=["pricing_locked_at", "updated_at"])
            total = sum((item.line_total or 0) for item in quote.items.all())
            quote = quote.get_latest_quote()
            if not quote:
                rev = quote.quotes.count() + 1
                quote = Quote.objects.create(
                    quote_request=quote,
                    shop=shop,
                    created_by=request.user,
                    status=Quote.SENT,
                    total=total,
                    sent_at=now,
                    pricing_locked_at=now,
                    whatsapp_message=format_quote_for_whatsapp(
                        quote,
                        company_name=shop.name or "",
                        company_phone=shop.phone_number or "",
                        turnaround="2-3 business days",
                        payment_terms=None,
                    ),
                    revision_number=rev,
                )
                quote.items.update(quote=quote)
            else:
                quote.whatsapp_message = format_quote_for_whatsapp(
                    quote,
                    company_name=shop.name or "",
                    company_phone=shop.phone_number or "",
                    turnaround="2-3 business days",
                    payment_terms=None,
                )
                quote.sent_at = now
                quote.save(update_fields=["whatsapp_message", "sent_at", "updated_at"])
            quote.status = QuoteStatus.QUOTED
            quote.save(update_fields=["status", "updated_at"])

        return Response(QuoteDetailSerializer(quote).data)


class QuoteItemViewSet(viewsets.ModelViewSet):
    """
    Staff: nested items under /api/quotes/{id}/items/
    POST — add item (computes and stores pricing snapshot)
    PATCH/PUT — update item (recomputes pricing)
    """

    permission_classes = [IsAuthenticated, IsStaffUser]

    def get_queryset(self):
        quote_pk = self.kwargs.get("quote_pk")
        return QuoteItem.objects.filter(quote_request_id=quote_pk).select_related(
            "product", "paper", "machine"
        ).prefetch_related("finishings__finishing_rate")

    def get_quote(self):
        return get_object_or_404(QuoteRequest, pk=self.kwargs["quote_pk"])

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return QuoteItemAddSerializer
        return QuoteItemWithBreakdownSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["quote_request"] = self.get_quote()
        if self.action in ("update", "partial_update") and self.kwargs.get("pk"):
            item = QuoteItem.objects.filter(
                quote_request_id=self.kwargs["quote_pk"],
                pk=self.kwargs["pk"],
            ).first()
            if item:
                ctx["quote_item"] = item
        return ctx

    def create(self, request, *args, **kwargs):
        quote = self.get_quote()
        if quote.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Items can only be added to DRAFT quotes."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            QuoteItemWithBreakdownSerializer(serializer.instance).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer):
        serializer.save()

    def update(self, request, *args, **kwargs):
        quote = self.get_quote()
        if quote.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Items can only be updated in DRAFT quotes."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        quote = self.get_quote()
        if quote.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Items can only be updated in DRAFT quotes."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        quote = self.get_quote()
        if quote.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Items can only be removed from DRAFT quotes."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)


class QuoteRequestItemViewSet(viewsets.ModelViewSet):
    """
    POST /api/quote-requests/{id}/items/ — add item (DRAFT only)
    GET /api/quote-requests/{id}/items/ — list items (customer only; shops use incoming-requests)
    PATCH /api/quote-requests/{id}/items/{item_id}/ — edit (DRAFT only)
    DELETE /api/quote-requests/{id}/items/{item_id}/ — remove (DRAFT only)
    """

    permission_classes = [IsAuthenticated, IsQuoteRequestItemBuyer]

    def get_queryset(self):
        quote_request_pk = self.kwargs.get("quote_request_pk")
        return QuoteItem.objects.filter(quote_request_id=quote_request_pk)

    def get_quote_request(self):
        return get_object_or_404(QuoteRequest, pk=self.kwargs["quote_request_pk"])

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return QuoteItemWriteSerializer
        return QuoteItemReadSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["quote_request"] = self.get_quote_request()
        if self.action in ("update", "partial_update") and self.get_object():
            ctx["quote_item"] = self.get_object()
        return ctx

    def check_buyer_and_draft(self):
        qr = self.get_quote_request()
        if qr.created_by_id != self.request.user.id:
            return False, Response({"detail": "Not your quote request."}, status.HTTP_403_FORBIDDEN)
        if qr.status != QuoteStatus.DRAFT:
            return False, Response(
                {"detail": "Items can only be modified when quote is in DRAFT."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return True, None

    def create(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            QuoteItemReadSerializer(serializer.instance).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer):
        serializer.save()

    def update(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        return super().destroy(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        qr = self.get_quote_request()
        # Customer-only: shops use /shops/<slug>/incoming-requests/ for their view
        if qr.created_by_id != request.user.id and not request.user.is_staff:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        qr = self.get_quote_request()
        if qr.created_by_id != request.user.id and not request.user.is_staff:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        return super().retrieve(request, *args, **kwargs)


class CalculatorDraftItemViewSet(viewsets.ModelViewSet):
    """
    POST /api/quote-drafts/{id}/items/ — add item (DRAFT only, owner only)
    GET /api/quote-drafts/{id}/items/ — list items
    PATCH /api/quote-drafts/{id}/items/{item_id}/ — edit (DRAFT only)
    DELETE /api/quote-drafts/{id}/items/{item_id}/ — remove (DRAFT only)
    """

    permission_classes = [IsAuthenticated, IsQuoteRequestItemBuyer]

    def get_queryset(self):
        quote_pk = self.kwargs.get("calculator_draft_pk")
        return QuoteItem.objects.filter(quote_request_id=quote_pk).select_related("product")

    def get_quote_request(self):
        return get_object_or_404(QuoteRequest, pk=self.kwargs["calculator_draft_pk"])

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return QuoteItemWriteSerializer
        return QuoteItemReadSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["quote_request"] = self.get_quote_request()
        if self.action in ("update", "partial_update") and self.get_object():
            ctx["quote_item"] = self.get_object()
        return ctx

    def check_buyer_and_draft(self):
        qr = self.get_quote_request()
        if qr.created_by_id != self.request.user.id:
            return False, Response({"detail": "Not your quote request."}, status.HTTP_403_FORBIDDEN)
        if qr.status != QuoteStatus.DRAFT:
            return False, Response(
                {"detail": "Items can only be modified when quote is in DRAFT."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return True, None

    def create(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            QuoteItemReadSerializer(serializer.instance).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer):
        serializer.save()

    def update(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        ok, err = self.check_buyer_and_draft()
        if not ok:
            return err
        return super().destroy(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        qr = self.get_quote_request()
        if qr.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        qr = self.get_quote_request()
        if qr.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        return super().retrieve(request, *args, **kwargs)


class CalculatorDraftItemRequestQuoteView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, calculator_draft_pk, pk):
        return Response(
            {"detail": "Client quote-draft item shop routing is disabled. Use /api/intake/submit/ for client quote requests."},
            status=status.HTTP_400_BAD_REQUEST,
        )
        draft = get_object_or_404(QuoteRequest.objects.select_related("shop"), pk=calculator_draft_pk)
        item = get_object_or_404(
            QuoteItem.objects.select_related(
                "quote_request",
                "quote_request__shop",
                "product",
                "paper",
                "machine",
            ).prefetch_related("finishings__finishing_rate"),
            pk=pk,
            quote_request=draft,
        )
        if draft.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        try:
            from quotes.traffic_source import traffic_source_from_request

            created_request = send_quote_request_item_to_shop(
                draft=draft,
                item=item,
                user=request.user,
                traffic_source=traffic_source_from_request(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(QuoteRequestReadSerializer(created_request, context={"request": request}).data, status=status.HTTP_201_CREATED)


class CalculatorDraftItemAttachmentViewSet(viewsets.ModelViewSet):
    """
    GET/POST /api/quote-drafts/{draft_id}/items/{item_id}/attachments/
    DELETE /api/quote-drafts/{draft_id}/items/{item_id}/attachments/{pk}/
    """

    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "delete"]
    parser_classes = [MultiPartParser, FormParser]

    def get_quote_request(self):
        return get_object_or_404(QuoteRequest, pk=self.kwargs["calculator_draft_pk"])

    def get_quote_item(self):
        return get_object_or_404(
            QuoteItem.objects.select_related("quote_request"),
            pk=self.kwargs["quote_item_pk"],
            quote_request_id=self.kwargs["calculator_draft_pk"],
        )

    def _check_access(self):
        qr = self.get_quote_request()
        item = self.get_quote_item()
        user = self.request.user
        can_read = user.is_staff or qr.created_by_id == user.id
        can_write = can_read and qr.status == QuoteStatus.DRAFT
        return qr, item, can_read, can_write

    def get_queryset(self):
        _, item, can_read, _ = self._check_access()
        if not can_read:
            return QuoteItemAttachment.objects.none()
        return QuoteItemAttachment.objects.filter(quote_item=item)

    def get_serializer_class(self):
        if self.action == "create":
            return QuoteItemAttachmentUploadSerializer
        return QuoteItemAttachmentSerializer

    def list(self, request, *args, **kwargs):
        _, _, can_read, _ = self._check_access()
        if not can_read:
            return Response({"detail": "Not authorized."}, status=status.HTTP_403_FORBIDDEN)
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        _, item, _, can_write = self._check_access()
        if not can_write:
            return Response(
                {"detail": "Attachments can only be added while the quote draft is open."},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attachment = serializer.save(quote_item=item)
        return Response(QuoteItemAttachmentSerializer(attachment).data, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        _, _, _, can_write = self._check_access()
        if not can_write:
            return Response(
                {"detail": "Attachments can only be removed while the quote draft is open."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().destroy(request, *args, **kwargs)
class ShopViewSet(viewsets.ModelViewSet):
    """CRUD /api/shops/ — manage own shop. Lookup by slug."""

    serializer_class = ShopSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = "slug"
    lookup_url_kwarg = "slug"

    def get_queryset(self):
        return Shop.objects.filter(owner=self.request.user).distinct()

    def perform_create(self, serializer):
        promote_to_shop_owner(self.request.user)
        serializer.save(
            owner=self.request.user,
            is_public=False,
            pricing_ready=False,
            public_match_ready=False,
        )

    def destroy(self, request, *args, **kwargs):
        shop = self.get_object()
        # Prevent deleting the only shop or a primary shop during MVP
        if shop.owner == request.user:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                "You cannot delete your primary shop during the MVP phase. "
                "If you need to close your shop, please deactivate it in the Profile settings instead."
            )
        return super().destroy(request, *args, **kwargs)


class ShopScopedMixin:
    """Mixin to ensure shop belongs to current user. Uses shop_slug or shop_id from URL."""

    def _get_shop(self):
        from rest_framework.exceptions import PermissionDenied, NotFound

        shop = None
        shop_id = self.kwargs.get("shop_id")
        shop_slug = self.kwargs.get("shop_slug")

        if shop_id is not None:
            shop = Shop.objects.filter(pk=shop_id).first()
        elif shop_slug:
            shop = Shop.objects.filter(slug=shop_slug).first()

        if not shop or not can_manage_shop(shop, self.request.user):
            if not shop:
                raise NotFound("Shop not found.")
            raise PermissionDenied("Not your shop.")
        return shop

    def list(self, request, *args, **kwargs):
        self._get_shop()
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        self._get_shop()
        return super().retrieve(request, *args, **kwargs)


class ShopMachineViewSet(ShopScopedMixin, viewsets.ModelViewSet):
    """CRUD /api/shops/{shop_id}/machines/"""

    serializer_class = MachineSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        shop = self._get_shop()
        return Machine.objects.filter(shop=shop)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["shop"] = self._get_shop()
        return ctx

    def perform_create(self, serializer):
        shop = self._get_shop()
        serializer.save(shop=shop)

    def update(self, request, *args, **kwargs):
        self._get_shop()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._get_shop()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._get_shop()
        return super().destroy(request, *args, **kwargs)


class ShopPaperViewSet(ShopScopedMixin, viewsets.ModelViewSet):
    """CRUD /api/shops/{shop_slug}/papers/"""

    serializer_class = PaperSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        shop = self._get_shop()
        return Paper.objects.filter(shop=shop)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["shop"] = self._get_shop()
        return ctx

    def perform_create(self, serializer):
        serializer.save(shop=self._get_shop())

    def update(self, request, *args, **kwargs):
        self._get_shop()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._get_shop()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._get_shop()
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="adjust")
    def adjust(self, request, shop_slug=None, pk=None):
        """POST papers/<pk>/adjust/ — adjust quantity_in_stock by delta."""
        from rest_framework.exceptions import ValidationError
        shop = self._get_shop()
        paper = Paper.objects.filter(pk=pk, shop=shop).first()
        if not paper:
            from rest_framework.exceptions import NotFound
            raise NotFound("Paper not found.")
        delta = request.data.get("adjustment")
        if delta is None:
            raise ValidationError("adjustment is required")
        try:
            delta = int(delta)
        except (TypeError, ValueError):
            raise ValidationError("adjustment must be an integer")
        current = paper.quantity_in_stock or 0
        new_qty = max(0, current + delta)
        paper.quantity_in_stock = new_qty
        paper.save(update_fields=["quantity_in_stock"])
        serializer = self.get_serializer(paper)
        return Response(serializer.data)


class MachinePrintingRateViewSet(viewsets.ModelViewSet):
    """CRUD /api/machines/{machine_id}/printing-rates/"""

    serializer_class = PrintingRateSerializer
    permission_classes = [IsAuthenticated]

    def _get_machine(self):
        machine = Machine.objects.filter(pk=self.kwargs["machine_id"]).select_related("shop").first()
        if not machine or not can_manage_shop(machine.shop, self.request.user):
            from rest_framework.exceptions import PermissionDenied, NotFound
            if not machine:
                raise NotFound("Machine not found.")
            raise PermissionDenied("Not your shop.")
        return machine

    def get_queryset(self):
        return PrintingRate.objects.filter(machine_id=self.kwargs["machine_id"])

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["machine"] = Machine.objects.get(pk=self.kwargs["machine_id"])
        return ctx

    def list(self, request, *args, **kwargs):
        self._get_machine()
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        self._get_machine()
        return super().retrieve(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.save(machine=self._get_machine())

    def update(self, request, *args, **kwargs):
        self._get_machine()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._get_machine()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._get_machine()
        return super().destroy(request, *args, **kwargs)


class ShopFinishingRateViewSet(ShopScopedMixin, viewsets.ModelViewSet):
    """CRUD /api/shops/{shop_slug}/finishing-rates/?category=<slug>"""

    serializer_class = FinishingRateSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        shop = self._get_shop()
        qs = FinishingRate.objects.filter(shop=shop)
        category_slug = self.request.query_params.get("category")
        if category_slug:
            qs = qs.filter(Q(slug__icontains=category_slug) | Q(name__icontains=category_slug))
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["shop"] = self._get_shop()
        return ctx

    def perform_create(self, serializer):
        serializer.save(shop=self._get_shop())

    def update(self, request, *args, **kwargs):
        self._get_shop()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._get_shop()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._get_shop()
        return super().destroy(request, *args, **kwargs)
class ShopVolumeDiscountViewSet(ShopScopedMixin, viewsets.ModelViewSet):
    """CRUD /api/shops/{shop_slug}/pricing/discounts/"""

    serializer_class = VolumeDiscountSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        shop = self._get_shop()
        return VolumeDiscount.objects.filter(shop=shop)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["shop"] = self._get_shop()
        return ctx

    def perform_create(self, serializer):
        serializer.save(shop=self._get_shop())

    def update(self, request, *args, **kwargs):
        self._get_shop()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._get_shop()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._get_shop()
        return super().destroy(request, *args, **kwargs)


class ShopProductViewSet(ShopScopedMixin, viewsets.ModelViewSet):
    """CRUD /api/shops/{shop_slug}/products/"""

    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return ProductWriteSerializer
        if self.action == "list":
            return ProductListSerializer
        return ProductSerializer

    def get_queryset(self):
        shop = self._get_shop()
        return Product.objects.filter(shop=shop).prefetch_related(
            "finishing_options__finishing_rate"
        )

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["shop"] = self._get_shop()
        return ctx

    def perform_create(self, serializer):
        serializer.save(shop=self._get_shop())

    def update(self, request, *args, **kwargs):
        self._get_shop()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._get_shop()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._get_shop()
        return super().destroy(request, *args, **kwargs)


class ShopProductImageViewSet(viewsets.ModelViewSet):
    """CRUD /api/shops/{shop_slug}/products/{product_pk}/images/"""

    permission_classes = [IsAuthenticated]

    def _get_shop(self):
        from rest_framework.exceptions import PermissionDenied, NotFound
        shop_slug = self.kwargs.get("shop_slug")
        shop = Shop.objects.filter(slug=shop_slug).first()
        if not shop or shop.owner_id != self.request.user.id:
            if not shop:
                raise NotFound("Shop not found.")
            raise PermissionDenied("Not your shop.")
        return shop

    def _get_product(self):
        from rest_framework.exceptions import NotFound
        shop = self._get_shop()
        product = Product.objects.filter(pk=self.kwargs["product_pk"], shop=shop).first()
        if not product:
            raise NotFound("Product not found.")
        return product

    def get_queryset(self):
        product = self._get_product()
        return ProductImage.objects.filter(product=product)

    def get_serializer_class(self):
        if self.action in ("create",):
            return ProductImageUploadSerializer
        return ProductImageSerializer

    def perform_create(self, serializer):
        product = self._get_product()
        serializer.save(product=product)


# ---------------------------------------------------------------------------
# Tweak-and-Add: Gallery → Tweak → Quote
# ---------------------------------------------------------------------------


class TweakAndAddView(APIView):
    """
    POST /api/quote-drafts/{draft_id}/tweak-and-add/

    Creates a tweaked product instance (QuoteItem) with chosen options,
    computes server-side pricing, stores the breakdown snapshot,
    and adds it to the quote draft.

    The original product template is never modified.

    Example request:
    {
        "product": 5,
        "quantity": 200,
        "paper": 9,
        "sides": "DUPLEX",
        "color_mode": "COLOR",
        "machine": 1,
        "finishings": [{"finishing_rate": 1}, {"finishing_rate": 3}],
        "special_instructions": "Rush order"
    }
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, draft_id):
        draft = get_object_or_404(
            QuoteRequest.objects.select_related("shop"),
            pk=draft_id,
        )
        if draft.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request."}, status=status.HTTP_403_FORBIDDEN)
        if draft.status != QuoteStatus.DRAFT:
            return Response(
                {"detail": "Items can only be added to DRAFT quotes."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = TweakAndAddSerializer(
            data=request.data,
            context={"request": request, "quote_request": draft, "shop": draft.shop},
        )
        serializer.is_valid(raise_exception=True)
        item = serializer.save()

        read_serializer = TweakedItemReadSerializer(
            item,
            context={"request": request},
        )
        return Response(read_serializer.data, status=status.HTTP_201_CREATED)


class TweakedItemUpdateView(APIView):
    """
    PATCH /api/tweaked-items/{item_id}/

    Update a tweaked item's options and recompute pricing.
    Creates the update in-place (simpler approach) since the item
    is already a per-user customized instance, not a shared template.
    """

    permission_classes = [IsAuthenticated]

    def patch(self, request, item_id):
        item = get_object_or_404(
            QuoteItem.objects.select_related("quote_request__shop", "product", "paper", "machine"),
            pk=item_id,
        )
        if item.quote_request.created_by_id != request.user.id:
            return Response({"detail": "Not your quote request item."}, status=status.HTTP_403_FORBIDDEN)
        if item.quote_request.status != QuoteStatus.DRAFT:
            return Response({"detail": "Cannot modify locked items."}, status=status.HTTP_400_BAD_REQUEST)

        from django.db import transaction
        from quotes.pricing_service import compute_and_store_pricing
        from .validators import validate_shop_consistency

        updatable_fields = ["quantity", "sides", "color_mode", "special_instructions", "has_artwork"]
        fk_fields = {"paper": Paper, "machine": Machine}

        try:
            with transaction.atomic():
                for field in updatable_fields:
                    if field in request.data:
                        setattr(item, field, request.data[field])
                for field, model in fk_fields.items():
                    if field in request.data:
                        val = request.data[field]
                        if val in ("", None):
                            setattr(item, f"{field}_id", None)
                        else:
                            related_obj = get_object_or_404(model, pk=val, is_active=True)
                            setattr(item, field, related_obj)
                if "chosen_width_mm" in request.data:
                    item.chosen_width_mm = request.data["chosen_width_mm"]
                if "chosen_height_mm" in request.data:
                    item.chosen_height_mm = request.data["chosen_height_mm"]

                validate_shop_consistency(
                    item.quote_request.shop,
                    product=item.product,
                    paper=item.paper,
                    machine=item.machine,
                )

                item.save()

                if "finishings" in request.data:
                    item.finishings.all().delete()
                    for fin in request.data["finishings"]:
                        fr_id = fin.get("finishing_rate") if isinstance(fin, dict) else fin
                        finishing_rate = get_object_or_404(FinishingRate, pk=fr_id, is_active=True)
                        validate_shop_consistency(
                            item.quote_request.shop,
                            finishing_rate=finishing_rate,
                        )
                        fd = {"quote_item": item, "finishing_rate_id": fr_id}
                        if isinstance(fin, dict):
                            if "price_override" in fin:
                                fd["price_override"] = fin["price_override"]
                            if "apply_to_sides" in fin and fin["apply_to_sides"]:
                                fd["apply_to_sides"] = fin["apply_to_sides"]
                        QuoteItemFinishing.objects.create(**fd)

                compute_and_store_pricing(item)

            item.refresh_from_db()
            serializer = TweakedItemReadSerializer(item, context={"request": request})
            return Response(serializer.data)
        except Exception:
            raise


class MatchShopsView(APIView):
    """
    POST /api/public/match-shops/

    Find shops that can fulfill buyer specs. Public, no auth.
    Payload: pricing_mode, dimensions, quantity, sides, color_mode, paper specs, finishing_ids, lat/lng/radius.
    Response: list of shops with can_calculate, reason, missing_fields.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        serializer = MatchShopsInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        shops = find_shops_for_spec(
            pricing_mode=data["pricing_mode"],
            finished_width_mm=data["finished_width_mm"],
            finished_height_mm=data["finished_height_mm"],
            quantity=data["quantity"],
            sides=data["sides"],
            color_mode=data["color_mode"],
            sheet_size=data.get("sheet_size") or "SRA3",
            paper_gsm=data.get("paper_gsm"),
            paper_type=data.get("paper_type") or "",
            finishing_ids=data.get("finishing_ids") or [],
            lat=data.get("lat"),
            lng=data.get("lng"),
            radius_km=data.get("radius_km") or 50,
        )

        results = [
            {
                "id": s.id,
                "name": s.name,
                "slug": s.slug or "",
                "can_calculate": True,
                "reason": "Ready to price",
                "missing_fields": [],
            }
            for s in shops
        ]

        return Response(
            MatchShopsResponseSerializer({"shops": results, "total": len(results)}).data,
            status=status.HTTP_200_OK,
        )


class ShopCustomOptionsView(APIView):
    """
    GET /api/public/shops/{slug}/custom-options/

    Returns papers, materials, finishings for custom quote building.
    Restricted to printing managers and shop staff.
    """

    permission_classes = [PrintManagerMarketplaceAccess]

    def get(self, request, slug):
        shop = get_object_or_404(Shop, slug=slug, is_active=True)
        papers = list(
            Paper.objects.filter(shop=shop, is_active=True, selling_price__gt=0)
            .order_by("sheet_size", "gsm", "paper_type")[:30]
        )
        materials = []
        finishings = list(
            FinishingRate.objects.filter(shop=shop, is_active=True)
            .order_by("name")[:30]
        )
        return Response({
            "available_papers": [
                {
                    "id": p.id,
                    "sheet_size": p.sheet_size,
                    "gsm": p.gsm,
                    "paper_type": p.get_paper_type_display() or p.paper_type,
                    "selling_price": str(p.selling_price),
                }
                for p in papers
            ],
            "available_materials": [
                {
                    "id": m.id,
                    "material_type": m.material_type,
                    "unit": m.unit,
                    "selling_price": str(m.selling_price),
                    "print_price_per_sqm": str(m.print_price_per_sqm),
                }
                for m in materials
            ],
            "available_finishings": [
                {
                    "id": f.id,
                    "slug": f.slug,
                    "name": f.name,
                    "price": str(f.price),
                    "charge_unit": f.charge_unit,
                    "billing_basis": f.billing_basis,
                    "side_mode": f.side_mode,
                    "display_unit_label": f.display_unit_label,
                    "category": None,
                }
                for f in finishings
            ],
        })


class GalleryProductDetailView(APIView):
    """
    GET /api/public/products/{pk}/options/

    Returns a product template with all available tweaking options
    (papers, machines, materials, finishings for the product's shop).
    No login required.
    """

    permission_classes = [AllowAny]

    def get(self, request, pk):
        product = get_object_or_404(
            public_products_queryset().select_related("category")
                .prefetch_related("finishing_options__finishing_rate", "images"),
            pk=pk,
        )
        serializer = GalleryProductOptionsSerializer(product, context={"request": request})
        return Response(serializer.data)
