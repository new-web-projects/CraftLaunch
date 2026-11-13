"""
URL configuration for the CraftLaunch API.

Part 1 only wires up the Django admin (built-in, no custom models yet)
and a health-check endpoint. Each future part adds its own
`path("api/<feature>/", include("apps.<feature>.urls"))` line here.
"""

from django.contrib import admin
from django.urls import include, path, re_path

from config.views import health_check, serve_site_asset

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/health/", health_check, name="health-check"),
    path("api/auth/", include("apps.accounts.urls")),
    path("api/catalog/", include("apps.catalog.urls")),
    path("api/bookings/", include("apps.bookings.urls")),
    # URL prefix is "settings", not "configuration", to match the
    # contract Part 1's frontend/src/config/site.ts docstring already
    # committed to (${API_URL}/api/settings/public/) — the Django app
    # itself is still named apps.configuration internally, to avoid
    # reading as the same thing as config.settings.* (this project's
    # actual Django settings package).
    path("api/settings/", include("apps.configuration.urls")),
    path("api/payments/", include("apps.payments.urls")),
    # Site branding (logo, favicon, ...) uploaded while the LOCAL
    # storage provider is active. These are public by design — every
    # visitor's browser has to load them — so unlike everything else
    # under MEDIA_ROOT they ARE served, and ONLY this one prefix is:
    # booking attachments live in the same directory and must never be
    # reachable by URL (they go through the authenticated download
    # endpoint). The deployment's nginx already forwards /media/ here.
    # Before this route existed the upload endpoint stored a /media/...
    # URL that nothing served, so a locally-stored logo always 404'd.
    re_path(r"^media/(?P<path>site-config/.+)$", serve_site_asset, name="site-asset-media"),
]