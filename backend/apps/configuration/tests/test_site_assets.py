# File Path: backend/apps/configuration/tests/test_site_assets.py
"""
Site branding uploads (logo, favicon, ...). The upload endpoint used to
accept any file type, store a URL that nothing served (local storage) or
that expired after an hour (S3), and the general settings form could
overwrite those URLs by hand. These tests pin the repaired behaviour.
S3 itself is never contacted — boto3.client is patched, and URL
construction is pure string-building.
"""

from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.bookings.storage import S3StorageBackend
from apps.configuration.models import SiteConfiguration

User = get_user_model()
VALID_PASSWORD = "Str0ng!Passw0rd"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 32


class SiteAssetTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="assetadmin", email="assetadmin@example.com", password=VALID_PASSWORD,
            role="ADMIN", is_staff=True, is_active=True, is_email_verified=True,
        )
        self.customer = User.objects.create_user(
            username="assetcust", email="assetcust@example.com", password=VALID_PASSWORD,
            role="CUSTOMER", is_active=True, is_email_verified=True,
        )
        self.client.force_authenticate(self.admin)

    def tearDown(self):
        cache.clear()

    def _upload(self, name="logo.png", content=PNG_BYTES, content_type="image/png", asset="logo"):
        return self.client.post(
            reverse("configuration:site-asset-upload", args=[asset]),
            {"file": SimpleUploadedFile(name, content, content_type=content_type)},
            format="multipart",
        )

    def test_uploaded_logo_gets_an_absolute_url_that_is_actually_served(self):
        response = self._upload()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        url = response.data["url"]
        self.assertTrue(url.startswith("http://testserver/media/site-config/logo/"), url)
        self.assertEqual(SiteConfiguration.load().logo_url, url)

        # And it really resolves — no more /media/... URL that 404s.
        fetched = self.client.get(url.removeprefix("http://testserver"))
        self.assertEqual(fetched.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(fetched.streaming_content), PNG_BYTES)

    def test_every_asset_slot_works(self):
        for asset in ("logo", "favicon", "footer-logo", "light-logo", "dark-logo"):
            self.assertEqual(self._upload(asset=asset).status_code, status.HTTP_200_OK, asset)

    def test_only_site_assets_are_served_never_private_attachments(self):
        """Booking attachments live in the same MEDIA_ROOT. They must
        stay reachable only through the authenticated download endpoint."""
        default_storage.save("bookings/some-booking/secret-brief.txt", ContentFile(b"private"))
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/media/bookings/some-booking/secret-brief.txt").status_code, 404)
        # ...nor can the public prefix be used to climb out of itself.
        for climb in ("..", "%2e%2e", "./..", "x/../.."):
            response = self.client.get(f"/media/site-config/{climb}/bookings/some-booking/secret-brief.txt")
            self.assertEqual(response.status_code, 404, climb)

    def test_non_image_and_executable_content_is_rejected(self):
        cases = [
            ("page.html", b"<script>alert(1)</script>", "text/html"),
            ("logo.svg", b"<svg onload='alert(1)'></svg>", "image/svg+xml"),  # can carry script
            ("tool.exe", b"MZ", "application/octet-stream"),
            ("logo.png", b"<html></html>", "text/html"),  # image name, non-image type
            ("noextension", PNG_BYTES, "image/png"),
        ]
        for name, content, content_type in cases:
            response = self._upload(name=name, content=content, content_type=content_type)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, name)
        self.assertEqual(SiteConfiguration.load().logo_url, "")

    def test_oversized_file_is_rejected(self):
        response = self._upload(content=b"0" * (5 * 1024 * 1024 + 1))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_only_admins_can_upload(self):
        self.client.force_authenticate(self.customer)
        self.assertEqual(self._upload().status_code, status.HTTP_403_FORBIDDEN)

    def test_asset_urls_cannot_be_written_through_the_general_settings_form(self):
        response = self.client.patch(
            reverse("configuration:site"),
            {"logo_url": "https://evil.example/logo.png", "favicon_url": "https://evil.example/f.ico", "tagline": "Hello"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        site = SiteConfiguration.load()
        self.assertEqual(site.tagline, "Hello")  # the writable fields still save
        self.assertEqual(site.logo_url, "")
        self.assertEqual(site.favicon_url, "")


class S3PublicUrlTests(APITestCase):
    def _backend(self, region):
        with patch("boto3.client", return_value=MagicMock()):
            return S3StorageBackend(bucket="my-bucket", access_key_id="AKIAFAKE", secret_access_key="x", region=region)

    def test_public_url_is_plain_and_unsigned(self):
        url = self._backend("ap-south-1").public_url("site-config/logo/ab-my logo.png")
        self.assertEqual(url, "https://my-bucket.s3.ap-south-1.amazonaws.com/site-config/logo/ab-my%20logo.png")
        self.assertNotIn("Signature", url)
        self.assertNotIn("Expires", url)

    def test_public_url_without_a_region(self):
        self.assertEqual(
            self._backend("").public_url("site-config/logo/x.png"),
            "https://my-bucket.s3.amazonaws.com/site-config/logo/x.png",
        )

    def test_save_reports_the_public_url_not_a_presigned_one(self):
        backend = self._backend("ap-south-1")
        stored = backend.save("site-config/logo/x.png", ContentFile(PNG_BYTES), "image/png")
        self.assertEqual(stored.url, "https://my-bucket.s3.ap-south-1.amazonaws.com/site-config/logo/x.png")
        backend._client.generate_presigned_url.assert_not_called()