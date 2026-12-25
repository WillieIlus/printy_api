"""
URL configuration for printy_API project.
"""
from django.conf import settings
from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("api.urls")),
    path("api/auth/", include("accounts.urls")),
    path("api/client-portal/", include("clients.urls")),
    path("api-auth/", include("rest_framework.urls")),
    path("accounts/", include("allauth.urls")),
]

handler404 = "common.views.api_not_found"
handler500 = "common.views.api_server_error"

if settings.DEBUG:
    # Auth-guarded media serving (see config.media_views): the stock static()
    # helper exposed private client artwork to unauthenticated requests.
    from django.urls import re_path

    from config.media_views import serve_media

    urlpatterns += [re_path(r"^media/(?P<path>.*)$", serve_media)]
