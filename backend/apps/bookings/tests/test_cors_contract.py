"""What a browser needs from the API's CORS configuration when the website
and the API are on different origins (a separately hosted frontend, say).

Two details the frontend depends on are invisible in a same-origin setup
(the Codespaces proxy, or nginx in front of both) and break only in the
cross-origin one:

* It sends an ``Idempotency-Key`` header when it creates a booking. That
  header is not on django-cors-headers' default allow-list, so the
  browser's preflight refuses the request before it is ever sent — no
  booking can be created, and so no payment can be started.
* It tells a streamed file from a cloud download link by the response's
  ``Content-Disposition``. The browser hides that header from a
  cross-origin page unless the API explicitly exposes it.

Every origin that is not on ``CORS_ALLOWED_ORIGINS`` must still get nothing.
"""

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.bookings.models import ProjectAttachment
from apps.bookings.services import BookingService, ProjectLifecycleService
from apps.catalog.models import Package, ServiceCategory, WebsiteCategory

User = get_user_model()
VALID_PASSWORD = "Str0ng!Passw0rd"

# config/settings/test.py: CORS_ALLOWED_ORIGINS = ["http://localhost:3000"]
ALLOWED_ORIGIN = "http://localhost:3000"
UNLISTED_ORIGIN = "https://not-our-site.example"

# Everything the frontend's api-client puts on a request: the Bearer token,
# the JSON body's content type, and the booking-creation idempotency key.
FRONTEND_REQUEST_HEADERS = {"authorization", "content-type", "idempotency-key"}


def header_tokens(value: str) -> set[str]:
    """A comma-separated header value as a lower-cased set."""
    return {part.strip().lower() for part in value.split(",") if part.strip()}


class PreflightTests(APITestCase):
    def _preflight(self, origin: str, request_headers: str = "authorization, content-type, idempotency-key"):
        return self.client.options(
            "/api/bookings/",
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS=request_headers,
        )

    def test_preflight_allows_every_header_the_frontend_sends(self):
        response = self._preflight(ALLOWED_ORIGIN)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        allowed = header_tokens(response["Access-Control-Allow-Headers"])
        missing = FRONTEND_REQUEST_HEADERS - allowed
        self.assertFalse(missing, f"The browser would refuse the request: {sorted(missing)} not allowed")

    def test_preflight_lets_the_refresh_cookie_travel(self):
        response = self._preflight(ALLOWED_ORIGIN)

        self.assertEqual(response["Access-Control-Allow-Origin"], ALLOWED_ORIGIN)
        self.assertEqual(response["Access-Control-Allow-Credentials"], "true")

    def test_an_unlisted_origin_gets_no_cors_headers(self):
        response = self._preflight(UNLISTED_ORIGIN)

        self.assertNotIn("Access-Control-Allow-Origin", response)
        self.assertNotIn("Access-Control-Allow-Headers", response)

    def test_the_allow_list_was_extended_not_replaced(self):
        """Adding Idempotency-Key must not have dropped the defaults a
        browser client also relies on (e.g. the CSRF header used by the
        admin site's forms)."""
        allowed = header_tokens(self._preflight(ALLOWED_ORIGIN, "x-csrftoken")["Access-Control-Allow-Headers"])

        self.assertIn("x-csrftoken", allowed)
        self.assertIn("accept", allowed)


class DownloadHeaderExposureTests(APITestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            username="cors_cust", email="cors_cust@example.com", password=VALID_PASSWORD,
            role="CUSTOMER", is_active=True, is_email_verified=True,
        )
        self.developer = User.objects.create_user(
            username="cors_dev", email="cors_dev@example.com", password=VALID_PASSWORD,
            role="DEVELOPER", is_active=True, is_email_verified=True,
        )
        category = ServiceCategory.objects.create(name="Cors Service", slug="cors-service")
        website_category = WebsiteCategory.objects.create(name="Cors Cat", slug="cors-cat")
        package = Package.objects.create(
            service_category=category, tier="BASIC", name="Cors Package", slug="cors-package",
            description="x", starting_price="500.00", delivery_days=10, revision_count=2,
            support_duration_days=30, status=Package.Status.PUBLISHED,
        )
        booking = BookingService.create_booking(
            customer=self.customer, package=package, website_category=website_category,
            website_name="Cors Shop", business_name="Acme Co", business_type="STARTUP", description="x",
        )
        booking = BookingService.submit(booking, actor=self.customer)
        self.booking = ProjectLifecycleService.accept_project(booking.id, developer=self.developer)

        self.client.force_authenticate(self.customer)
        uploaded = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]),
            {"file": SimpleUploadedFile("brief.txt", b"cross-origin bytes", content_type="text/plain")},
            format="multipart",
        )
        self.assertEqual(uploaded.status_code, status.HTTP_201_CREATED, getattr(uploaded, "data", None))
        self.attachment = ProjectAttachment.objects.get(pk=uploaded.data["id"])

    def _download(self, origin: str | None):
        extra = {"HTTP_ORIGIN": origin} if origin else {}
        response = self.client.get(
            reverse("bookings:attachment-download", args=[self.booking.id, self.attachment.id]), **extra
        )
        # A streamed file is released by reading it out, as a client does
        # (the test client's own wrapper closes it then). Closing it by
        # hand instead fires request_finished with close_old_connections
        # still connected, which on a real database — PostgreSQL, not the
        # in-memory SQLite the suite usually runs on — drops the
        # connection out from under whichever test comes next.
        if response.streaming:
            b"".join(response.streaming_content)
        return response

    def test_a_cross_origin_page_may_read_content_disposition(self):
        response = self._download(ALLOWED_ORIGIN)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))
        self.assertIn("content-disposition", header_tokens(response["Access-Control-Expose-Headers"]))

    def test_an_unlisted_origin_is_not_given_the_exposure(self):
        response = self._download(UNLISTED_ORIGIN)

        self.assertNotIn("Access-Control-Allow-Origin", response)
        self.assertNotIn("Access-Control-Expose-Headers", response)

    def test_a_same_origin_request_is_unaffected(self):
        response = self._download(None)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))