import io
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.bookings.models import ProjectAttachment, ProjectDelivery, ProjectStatus
from apps.bookings.services import AttachmentService, BookingService, ProjectLifecycleService
from apps.bookings.storage import LocalStorageBackend, S3StorageBackend, get_storage_backend
from apps.catalog.models import Package, ServiceCategory, WebsiteCategory

User = get_user_model()
VALID_PASSWORD = "Str0ng!Passw0rd"


class AttachmentTests(APITestCase):
    """Attachment upload structure works."""

    def setUp(self):
        self.customer = User.objects.create_user(
            username="cust", email="cust@example.com", password=VALID_PASSWORD,
            role="CUSTOMER", is_active=True, is_email_verified=True,
        )
        self.other_customer = User.objects.create_user(
            username="cust2", email="cust2@example.com", password=VALID_PASSWORD,
            role="CUSTOMER", is_active=True, is_email_verified=True,
        )
        category = ServiceCategory.objects.create(name="Attachment Test Service", slug="attachment-test-service")
        website_category = WebsiteCategory.objects.create(name="Attachment Test Website Cat", slug="attachment-test-website-cat")
        package = Package.objects.create(
            service_category=category, tier="BASIC", name="Attachment Test Package",
            slug="attachment-test-package", description="x", starting_price="500.00",
            delivery_days=10, revision_count=2, support_duration_days=30,
            status=Package.Status.PUBLISHED,
        )
        self.booking = BookingService.create_booking(
            customer=self.customer, package=package, website_category=website_category,
            website_name="My Shop", business_name="Acme Co", business_type="STARTUP", description="x",
        )

    def test_owner_can_upload_attachment(self):
        self.client.force_authenticate(self.customer)
        upload = SimpleUploadedFile("brief.pdf", b"%PDF-1.4 fake pdf content", content_type="application/pdf")
        response = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]), {"file": upload}, format="multipart"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["file_category"], "PDF")
        self.assertEqual(response.data["original_filename"], "brief.pdf")

        attachment = ProjectAttachment.objects.get(booking=self.booking)
        self.assertEqual(attachment.storage_provider, "LOCAL")
        self.assertEqual(attachment.uploaded_by, self.customer)

    def test_non_participant_cannot_upload(self):
        self.client.force_authenticate(self.other_customer)
        upload = SimpleUploadedFile("brief.pdf", b"content", content_type="application/pdf")
        response = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]), {"file": upload}, format="multipart"
        )
        # Not 403 — the booking isn't in this user's scoped queryset at
        # all, so it 404s rather than confirming a private booking's
        # existence to someone with no relationship to it.
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_disallowed_file_type_rejected(self):
        self.client.force_authenticate(self.customer)
        upload = SimpleUploadedFile("malware.exe", b"content", content_type="application/octet-stream")
        response = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]), {"file": upload}, format="multipart"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_upload_logs_timeline_event(self):
        self.client.force_authenticate(self.customer)
        upload = SimpleUploadedFile("photo.jpg", b"fake image bytes", content_type="image/jpeg")
        self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]), {"file": upload}, format="multipart"
        )
        self.assertTrue(
            self.booking.timeline_events.filter(event_type="FILE_UPLOADED").exists()
        )

    def test_owner_can_delete_attachment(self):
        self.client.force_authenticate(self.customer)
        upload = SimpleUploadedFile("notes.txt", b"some notes", content_type="text/plain")
        create = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]), {"file": upload}, format="multipart"
        )
        attachment_id = create.data["id"]

        response = self.client.delete(
            reverse("bookings:attachment-delete", args=[self.booking.id, attachment_id])
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        # Soft-deleted — gone from the default manager, not from the table.
        self.assertFalse(ProjectAttachment.objects.filter(id=attachment_id).exists())
        self.assertTrue(ProjectAttachment.all_objects.filter(id=attachment_id).exists())


class AttachmentAccessAndLifecycleTests(APITestCase):
    """Who may add, remove and fetch a file — and when. The upload/delete
    happy paths are covered above; these pin the rules around them."""

    def setUp(self):
        def make(username, role, **extra):
            return User.objects.create_user(
                username=username, email=f"{username}@example.com", password=VALID_PASSWORD,
                role=role, is_active=True, is_email_verified=True, **extra,
            )

        self.customer = make("att_cust", "CUSTOMER")
        self.stranger = make("att_stranger", "CUSTOMER")
        self.developer = make("att_dev", "DEVELOPER")
        self.other_developer = make("att_dev2", "DEVELOPER")
        self.admin = make("att_admin", "ADMIN", is_staff=True)

        category = ServiceCategory.objects.create(name="Att Access Service", slug="att-access-service")
        website_category = WebsiteCategory.objects.create(name="Att Access Cat", slug="att-access-cat")
        package = Package.objects.create(
            service_category=category, tier="BASIC", name="Att Access Package", slug="att-access-package",
            description="x", starting_price="500.00", delivery_days=10, revision_count=2,
            support_duration_days=30, status=Package.Status.PUBLISHED,
        )
        booking = BookingService.create_booking(
            customer=self.customer, package=package, website_category=website_category,
            website_name="Access Shop", business_name="Acme Co", business_type="STARTUP", description="x",
        )
        booking = BookingService.submit(booking, actor=self.customer)
        self.booking = ProjectLifecycleService.accept_project(booking.id, developer=self.developer)

    # -- helpers -------------------------------------------------------

    def _upload(self, user, *, name="brief.txt", content=b"hello attachment", content_type="text/plain"):
        self.client.force_authenticate(user)
        response = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]),
            {"file": SimpleUploadedFile(name, content, content_type=content_type)},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, getattr(response, "data", None))
        return ProjectAttachment.objects.get(pk=response.data["id"])

    def _close_booking(self, code="cancelled"):
        type(self.booking).objects.filter(pk=self.booking.pk).update(status=ProjectStatus.objects.get(code=code))
        self.booking.refresh_from_db()

    def _download(self, user, attachment, booking=None):
        self.client.force_authenticate(user)
        return self.client.get(
            reverse("bookings:attachment-download", args=[(booking or self.booking).id, attachment.id])
        )

    # -- closed projects -------------------------------------------------

    def test_cannot_upload_to_a_closed_project(self):
        self._close_booking("cancelled")
        self.client.force_authenticate(self.customer)
        response = self.client.post(
            reverse("bookings:attachment-upload", args=[self.booking.id]),
            {"file": SimpleUploadedFile("late.txt", b"x", content_type="text/plain")},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ProjectAttachment.objects.filter(booking=self.booking).exists())

    def test_cannot_delete_from_a_closed_project(self):
        attachment = self._upload(self.customer)
        self._close_booking("completed")
        self.client.force_authenticate(self.customer)
        response = self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, attachment.id]))
        # A clean 400 with a reason — not a 500 from an unhandled service error.
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(ProjectAttachment.objects.filter(pk=attachment.pk).exists())

    def test_files_on_a_closed_project_can_still_be_downloaded(self):
        attachment = self._upload(self.customer)
        self._close_booking("completed")
        self.assertEqual(self._download(self.customer, attachment).status_code, status.HTTP_200_OK)

    # -- delete authorization --------------------------------------------

    def test_a_participant_cannot_delete_the_other_partys_file(self):
        customer_file = self._upload(self.customer, name="customer.txt")
        self.client.force_authenticate(self.developer)
        response = self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, customer_file.id]))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(ProjectAttachment.objects.filter(pk=customer_file.pk).exists())

        developer_file = self._upload(self.developer, name="developer.txt")
        self.client.force_authenticate(self.customer)
        response = self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, developer_file.id]))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(ProjectAttachment.objects.filter(pk=developer_file.pk).exists())

    def test_uploader_and_admin_can_delete(self):
        mine = self._upload(self.developer, name="mine.txt")
        self.client.force_authenticate(self.developer)
        self.assertEqual(
            self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, mine.id])).status_code,
            status.HTTP_204_NO_CONTENT,
        )

        theirs = self._upload(self.customer, name="theirs.txt")
        self.client.force_authenticate(self.admin)
        self.assertEqual(
            self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, theirs.id])).status_code,
            status.HTTP_204_NO_CONTENT,
        )

    def test_a_delivered_file_cannot_be_deleted(self):
        attachment = self._upload(self.developer, name="final.zip", content=b"PK fake zip", content_type="application/zip")
        delivery = ProjectDelivery.objects.create(booking=self.booking, delivered_by=self.developer)
        delivery.files.add(attachment)

        self.client.force_authenticate(self.developer)
        response = self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, attachment.id]))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(ProjectAttachment.objects.filter(pk=attachment.pk).exists())

    # -- storage provider ----------------------------------------------

    def test_delete_uses_the_provider_the_file_was_saved_under(self):
        """After an admin switches providers, an old file must be
        deleted from where it actually lives, not from the new active
        provider."""
        attachment = self._upload(self.customer)
        ProjectAttachment.objects.filter(pk=attachment.pk).update(storage_provider="S3", storage_key="bookings/x/old.txt")
        attachment.refresh_from_db()

        fake_s3 = MagicMock()
        with patch("apps.bookings.services.get_storage_backend", return_value=fake_s3) as factory:
            AttachmentService.delete(attachment, actor=self.customer)

        factory.assert_called_once_with("S3")
        fake_s3.delete.assert_called_once_with("bookings/x/old.txt")

    def test_get_storage_backend_honours_an_explicit_provider(self):
        # Active provider is LOCAL (the seeded default) — asking for S3
        # by name must still produce the S3 backend, built from the
        # one StorageConfiguration's credentials.
        self.assertIsInstance(get_storage_backend(), LocalStorageBackend)
        self.assertIsInstance(get_storage_backend("LOCAL"), LocalStorageBackend)
        with patch("boto3.client"):
            self.assertIsInstance(get_storage_backend("S3"), S3StorageBackend)

    # -- download ----------------------------------------------------------

    def test_owner_can_download_a_local_file(self):
        attachment = self._upload(self.customer, name="spec sheet.txt", content=b"the actual file bytes")
        response = self._download(self.customer, attachment)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(response.streaming_content), b"the actual file bytes")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("spec sheet.txt", response["Content-Disposition"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", response["Cache-Control"])

    def test_an_svg_is_forced_to_download_not_rendered(self):
        attachment = self._upload(
            self.customer, name="logo.svg", content=b"<svg onload='alert(1)'></svg>", content_type="image/svg+xml"
        )
        response = self._download(self.customer, attachment)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))

    def test_assigned_developer_and_admin_can_download(self):
        attachment = self._upload(self.customer)
        self.assertEqual(self._download(self.developer, attachment).status_code, status.HTTP_200_OK)
        self.assertEqual(self._download(self.admin, attachment).status_code, status.HTTP_200_OK)

    def test_strangers_and_unassigned_developers_cannot_download(self):
        attachment = self._upload(self.customer)
        # 404, not 403 — same as every other booking endpoint: the
        # booking isn't in their scoped queryset at all.
        self.assertEqual(self._download(self.stranger, attachment).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._download(self.other_developer, attachment).status_code, status.HTTP_404_NOT_FOUND)

    def test_unauthenticated_download_is_rejected(self):
        attachment = self._upload(self.customer)
        self.client.force_authenticate(None)
        response = self.client.get(reverse("bookings:attachment-download", args=[self.booking.id, attachment.id]))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_attachment_id_from_another_booking_is_not_downloadable_through_this_one(self):
        attachment = self._upload(self.customer)
        other_booking = BookingService.create_booking(
            customer=self.customer, package=self.booking.package, website_category=self.booking.website_category,
            website_name="Other Shop", business_name="Acme Co", business_type="STARTUP", description="x",
        )
        self.client.force_authenticate(self.customer)
        response = self.client.get(reverse("bookings:attachment-download", args=[other_booking.id, attachment.id]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_deleted_file_cannot_be_downloaded(self):
        attachment = self._upload(self.customer)
        self.client.force_authenticate(self.customer)
        self.client.delete(reverse("bookings:attachment-delete", args=[self.booking.id, attachment.id]))
        self.assertEqual(self._download(self.customer, attachment).status_code, status.HTTP_404_NOT_FOUND)

    def test_missing_local_file_is_a_clean_404(self):
        attachment = self._upload(self.customer)
        ProjectAttachment.objects.filter(pk=attachment.pk).update(storage_key="bookings/gone/never-existed.txt")
        self.assertEqual(self._download(self.customer, attachment).status_code, status.HTTP_404_NOT_FOUND)

    def test_cloud_file_returns_a_fresh_presigned_url_as_json(self):
        attachment = self._upload(self.customer)
        ProjectAttachment.objects.filter(pk=attachment.pk).update(storage_provider="S3", storage_key="bookings/x/cloud.txt")

        fake_s3 = MagicMock()
        fake_s3.download_url.return_value = "https://bucket.example/signed?sig=abc"
        with patch("apps.bookings.services.get_storage_backend", return_value=fake_s3) as factory:
            response = self._download(self.customer, attachment)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"url": "https://bucket.example/signed?sig=abc"})
        factory.assert_called_once_with("S3")  # resolved against the file's own provider
        fake_s3.download_url.assert_called_once_with("bookings/x/cloud.txt", "brief.txt")

    def test_a_presigned_url_is_never_stored_or_serialized(self):
        attachment = self._upload(self.customer)
        self.client.force_authenticate(self.customer)
        detail = self.client.get(reverse("bookings:detail", args=[self.booking.id]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        listed = detail.data["attachments"][0]
        self.assertNotIn("storage_key", listed)
        self.assertNotIn("storage_provider", listed)
        self.assertNotIn("url", listed)
        self.assertEqual(listed["id"], str(attachment.id))

    def test_s3_download_url_forces_attachment_disposition(self):
        """Real boto3 signing (pure computation — no network, no AWS):
        the presigned URL must tell S3 to answer as an attachment."""
        backend = S3StorageBackend(bucket="b", access_key_id="AKIAFAKE", secret_access_key="secret", region="ap-south-1")
        url = backend.download_url("bookings/x/uuid-report.pdf", 'we"ird name.pdf')
        self.assertIn("response-content-disposition=attachment", url)
        # A quote inside the name must not be able to break out of the
        # quoted filename in the header (it's stripped from the ASCII
        # form and percent-encoded in the filename* form).
        self.assertNotIn("we%22ird", url)
        self.assertIn("filename%2A%3DUTF-8", url)

    def test_local_backend_has_no_url_to_hand_out(self):
        with self.assertRaises(NotImplementedError):
            LocalStorageBackend().download_url("bookings/x/f.txt", "f.txt")