"""Helpers for public media URLs and media-prefix policy.

Only manager photos, avatars and product images are public media. Every other
uploaded file (artwork, proofs, quote attachments, pending guest artwork) is
private and must be served by an authenticated download endpoint instead of a
/media/ URL.
"""
from __future__ import annotations

from django.conf import settings

PUBLIC_MEDIA_PREFIXES = ("manager_photos/", "avatars/", "products/")
PRIVATE_MEDIA_PREFIXES = (
    "quote_requests/",
    "managed_jobs/",
    "quotes/",
    "quote_item_attachments/",
    "pending_artwork/",
)


def absolute_media_url(request, fieldfile_or_path):
    """Return an absolute URL for a public media field/path.

    Accepts a FieldFile, a storage path such as ``products/foo.png``, a media
    path such as ``/media/products/foo.png``, or an already-absolute URL.
    Returns ``None`` when there is no file/path. When ``request`` is absent the
    root-relative media path is returned.
    """
    if fieldfile_or_path is None:
        return None
    if hasattr(fieldfile_or_path, "name"):
        name = str(getattr(fieldfile_or_path, "name", "") or "").strip()
        if not name:
            return None
        try:
            url = fieldfile_or_path.url
        except (ValueError, OSError, NotImplementedError):
            url = ""
        if not url:
            return None
        raw = str(url).strip()
    else:
        raw = str(fieldfile_or_path).strip()
        if not raw:
            return None

    lowered = raw.lower()
    if lowered.startswith(("http://", "https://")):
        return raw

    media_url = str(getattr(settings, "MEDIA_URL", "/media/") or "/media/")
    if not media_url.startswith("/"):
        media_url = "/" + media_url
    if not media_url.endswith("/"):
        media_url += "/"

    if raw.startswith(media_url):
        path = raw
    elif raw.startswith("/"):
        path = raw
    else:
        path = f"{media_url}{raw.lstrip('/')}"

    if request is not None:
        try:
            return request.build_absolute_uri(path)
        except Exception:
            return path
    return path


__all__ = ["PUBLIC_MEDIA_PREFIXES", "PRIVATE_MEDIA_PREFIXES", "absolute_media_url"]
