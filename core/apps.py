from django.apps import AppConfig
from django.conf import settings


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'
    verbose_name = 'Core'

    def ready(self):
        # Brand the Django admin site chrome (titles/header) without altering
        # admin registrations, permissions or framework internals.
        from django.contrib import admin

        admin.site.site_header = getattr(settings, "ADMIN_SITE_HEADER", "Printy Backend Admin")
        admin.site.site_title = getattr(settings, "ADMIN_SITE_TITLE", "Printy Backend Admin")
        admin.site.index_title = getattr(settings, "ADMIN_INDEX_TITLE", "Operations overview")
        admin.site.empty_value_display = "—"
