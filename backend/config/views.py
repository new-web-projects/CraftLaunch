import posixpath

from django.conf import settings
from django.http import Http404
from django.views.static import serve
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

API_VERSION = "0.1.0"

SITE_ASSET_PREFIX = "site-config/"


@api_view(["GET"])
@permission_classes([AllowAny])
def health_check(request):
    """
    Liveness endpoint. No database access, no auth required — this
    should stay reachable even if the database is briefly down, since
    it's what uptime monitors, orchestrators and the frontend's status
    widget all poll first.
    """
    return Response(
        {
            "status": "ok",
            "service": "craftlaunch-api",
            "version": API_VERSION,
        }
    )


def serve_site_asset(request, path):
    """Serves locally-stored site branding (logo, favicon, ...) from
    MEDIA_ROOT — and nothing else under it.

    The URL pattern only checks that the *raw* path starts with
    `site-config/`, which `site-config/../bookings/<id>/<file>` also
    does; Django's static `serve` then normalizes that to
    `bookings/<id>/<file>` and, finding it still inside MEDIA_ROOT,
    hands over a private booking attachment. So the prefix is checked
    again here, after normalization, on exactly the path that will be
    opened. (`serve` itself already refuses anything that escapes
    MEDIA_ROOT altogether.)"""
    normalized = posixpath.normpath(path)
    if not normalized.startswith(SITE_ASSET_PREFIX):
        raise Http404("Not found.")
    return serve(request, normalized, document_root=settings.MEDIA_ROOT)