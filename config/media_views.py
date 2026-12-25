"""Authenticated development media serving.

Production serves only public media (manager photos, avatars, product
images) directly and denies everything else — see
``deploy/nginx.api.example.conf`` — while private files (client artwork)
are delivered exclusively through the authenticated download endpoints.

Django's stock ``static()`` helper bypassed that policy in DEBUG: anyone
who could guess a dated media path (``/media/quote_requests/2026/12/x.pdf``)
could download client artwork with no login at all (access-matrix audit,
L1). This view mirrors the nginx policy: public prefixes stay open,
everything else requires an authenticated user.
"""

from django.conf import settings
from django.http import Http404, HttpResponseForbidden
from django.views.static import serve

PUBLIC_MEDIA_PREFIXES = ("manager_photos/", "avatars/", "products/")


def serve_media(request, path):
    if not path.startswith(PUBLIC_MEDIA_PREFIXES) and not getattr(request.user, "is_authenticated", False):
        return HttpResponseForbidden("Authentication required.")
    try:
        return serve(request, path, document_root=settings.MEDIA_ROOT)
    except Http404:
        raise
