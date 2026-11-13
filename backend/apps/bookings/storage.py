"""
Storage provider abstraction. get_storage_backend() reads the active
provider and its credentials from apps.configuration's StorageConfiguration
(database-backed, admin-editable, cached — see apps/configuration/services.py)
rather than the STORAGE_PROVIDER env var directly, so switching
providers or rotating credentials takes effect on the next request,
no restart required — this is what Part 4's "Switch Storage Provider"
requirement actually needs, not just a place to save the preference.
STORAGE_PROVIDER (config/settings/base.py) and the AWS_*/CLOUDINARY_*
env vars remain as the seed values apps/configuration's 0002_seed_from_env
migration reads once, and as the fallback if that app's tables aren't
reachable for any reason (see the except clause below) — same interim-
then-database pattern as SITE_NAME, see docs/ARCHITECTURE.md.

Callers (services.py, apps/configuration/views.py) only ever talk to
`get_storage_backend()` and the `StorageBackend` protocol — none of
them import boto3 or cloudinary directly, so switching providers never
touches calling code.

Each ProjectAttachment records which provider it was actually saved
under (models.py `storage_provider`), so files uploaded before a
provider switch keep resolving correctly afterwards.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import BinaryIO, Protocol
from urllib.parse import quote

from django.conf import settings


@dataclass(frozen=True)
class StoredFile:
    """What save() returns. `url` is the file's *public* URL, meant only
    for assets that are public by design (site branding). Booking
    attachments are private and never use it — they're fetched through
    the authenticated download endpoint — and it is never a presigned,
    expiring link: persisting one of those as if it were permanent is
    how a logo used to stop loading an hour after it was uploaded."""

    provider: str
    key: str
    url: str


class StorageBackend(Protocol):
    provider_name: str

    def save(self, key: str, file: BinaryIO, content_type: str) -> StoredFile: ...
    def url(self, key: str) -> str: ...
    def download_url(self, key: str, filename: str) -> str: ...
    def delete(self, key: str) -> None: ...


def build_storage_key(booking_id, filename: str) -> str:
    """`bookings/<booking_id>/<uuid>-<filename>` — collision-proof
    across concurrent uploads without a DB round trip to generate."""
    safe_name = filename.replace("/", "_").replace("\\", "_")
    return f"bookings/{booking_id}/{uuid.uuid4()}-{safe_name}"


class LocalStorageBackend:
    """Default backend — no cloud credentials required. Wraps Django's
    own default_storage (FileSystemStorage under MEDIA_ROOT)."""

    provider_name = "LOCAL"

    def save(self, key: str, file: BinaryIO, content_type: str) -> StoredFile:
        from django.core.files.storage import default_storage

        saved_path = default_storage.save(key, file)
        return StoredFile(provider=self.provider_name, key=saved_path, url=self.url(saved_path))

    def url(self, key: str) -> str:
        from django.core.files.storage import default_storage

        return default_storage.url(key)

    def download_url(self, key: str, filename: str) -> str:
        # Local files are never handed out by URL — nothing serves
        # MEDIA_ROOT publicly, and they shouldn't be: attachments are
        # private. The API streams them itself, behind the same
        # booking-participant check as everything else (see
        # bookings.views.AttachmentDownloadView), so there is no URL to
        # return. Kept on the interface so callers don't branch on the
        # provider's identity to ask for "a way to download this".
        raise NotImplementedError("Local attachments are streamed by the API, not served by URL.")

    def delete(self, key: str) -> None:
        from django.core.files.storage import default_storage

        default_storage.delete(key)


class S3StorageBackend:
    provider_name = "S3"

    def __init__(self, bucket: str, access_key_id: str, secret_access_key: str, region: str):
        import boto3

        self._bucket = bucket
        self._region = region
        self._client = boto3.client(
            "s3",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region or None,
        )

    def save(self, key: str, file: BinaryIO, content_type: str) -> StoredFile:
        self._client.upload_fileobj(file, self._bucket, key, ExtraArgs={"ContentType": content_type})
        return StoredFile(provider=self.provider_name, key=key, url=self.public_url(key))

    def public_url(self, key: str) -> str:
        """The plain, unsigned object URL. It only resolves for objects
        that are publicly readable — which is intended for exactly one
        prefix: `site-config/` (site branding). The bucket needs a
        policy granting anonymous `s3:GetObject` on `site-config/*`
        while everything else, `bookings/` above all, stays private.
        (A presigned URL can't stand in here: it expires, and the URL is
        persisted and shown to every visitor.)"""
        host = f"{self._bucket}.s3.{self._region}.amazonaws.com" if self._region else f"{self._bucket}.s3.amazonaws.com"
        return f"https://{host}/{quote(key, safe='/')}"

    def url(self, key: str) -> str:
        # Presigned, time-limited — attachments are private, not
        # served from a public bucket/CDN.
        return self._client.generate_presigned_url(
            "get_object", Params={"Bucket": self._bucket, "Key": key}, ExpiresIn=3600
        )

    def download_url(self, key: str, filename: str) -> str:
        # Same presigned, time-limited URL as url(), but S3 is told to
        # answer with `Content-Disposition: attachment`, so the browser
        # saves the file instead of rendering it. Matters for more than
        # tidiness: SVG is an allowed image type and an SVG rendered
        # inline can run script.
        ascii_name = filename.encode("ascii", "replace").decode().replace('"', "").replace("\\", "")
        disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key, "ResponseContentDisposition": disposition},
            ExpiresIn=3600,
        )

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)


class CloudinaryStorageBackend:
    provider_name = "CLOUDINARY"

    def __init__(self, cloud_name: str, api_key: str, api_secret: str):
        import cloudinary

        cloudinary.config(
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
            secure=True,
        )

    def save(self, key: str, file: BinaryIO, content_type: str) -> StoredFile:
        import cloudinary.uploader

        # resource_type="auto" handles the full attachment surface
        # (images, PDF, ZIP, DOCX, spreadsheets, text) — Cloudinary
        # only auto-detects raw vs. image/video with this setting.
        result = cloudinary.uploader.upload(file, public_id=key, resource_type="auto", overwrite=False)
        return StoredFile(provider=self.provider_name, key=key, url=result["secure_url"])

    def url(self, key: str) -> str:
        import cloudinary.utils

        url, _ = cloudinary.utils.cloudinary_url(key, resource_type="auto", secure=True)
        return url

    def download_url(self, key: str, filename: str) -> str:
        return self.url(key)

    def delete(self, key: str) -> None:
        import cloudinary.uploader

        cloudinary.uploader.destroy(key, resource_type="auto")


def get_storage_backend(provider: str | None = None) -> StorageBackend:
    """The backend for `provider`, or for the currently active provider
    when none is given.

    Writes (uploads) use the active provider. Anything that touches an
    *existing* file — deleting it, handing out a download link — must
    pass that file's own recorded `storage_provider` instead: after an
    admin switches providers, old files still live where they were
    saved, and asking the new provider to delete or locate them quietly
    does nothing (a delete that "succeeds" and orphans the file; a
    download that points at the wrong bucket). Credentials still come
    from the one StorageConfiguration — only *which provider class*
    is chosen follows the argument."""
    try:
        # Lazy import, matching this file's existing style for
        # boto3/cloudinary — avoids a module-level dependency between
        # apps.bookings and apps.configuration purely for import
        # ordering, even though there's no actual circular import here.
        from apps.configuration.services import get_storage_configuration

        config = get_storage_configuration()
        provider = provider or config.active_provider
        if provider == "S3":
            return S3StorageBackend(
                bucket=config.s3_bucket_name,
                access_key_id=config.s3_access_key_id,
                secret_access_key=config.s3_secret_access_key,
                region=config.s3_region,
            )
        if provider == "CLOUDINARY":
            return CloudinaryStorageBackend(
                cloud_name=config.cloudinary_cloud_name,
                api_key=config.cloudinary_api_key,
                api_secret=config.cloudinary_api_secret,
            )
        return LocalStorageBackend()
    except Exception:
        # apps.configuration's table not reachable for any reason
        # (mid-migration, or that app somehow not installed) — fall
        # back to the original env-based selection rather than break
        # every attachment upload over an unrelated app's hiccup.
        provider = provider or getattr(settings, "STORAGE_PROVIDER", "LOCAL")
        if provider == "S3":
            return S3StorageBackend(
                bucket=settings.AWS_STORAGE_BUCKET_NAME,
                access_key_id=settings.AWS_ACCESS_KEY_ID,
                secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
                region=settings.AWS_S3_REGION_NAME,
            )
        if provider == "CLOUDINARY":
            return CloudinaryStorageBackend(
                cloud_name=settings.CLOUDINARY_CLOUD_NAME,
                api_key=settings.CLOUDINARY_API_KEY,
                api_secret=settings.CLOUDINARY_API_SECRET,
            )
        return LocalStorageBackend()