"""
Validators for booking creation: business name, website name, delivery
date, file type/size, and duplicate-submission protection. Kept
separate from serializers.py so the same rules are reusable from
services.py without importing DRF, and testable in isolation.
"""

import re
import unicodedata
from datetime import date, timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

# Business / website names: 2-150 characters; letters, numbers and
# underscore anywhere, plus spaces and & . , ' - in the middle; a name
# may not start with punctuation and may end only in a word character,
# "." "," or ")".
#
# "Letters" is Unicode-wide and includes combining marks (categories
# Mn / Mc / Me). The marks matter: Devanagari, Tamil, Thai, Arabic with
# diacritics and decomposed Latin ("e" + U+0301) all spell ordinary
# words with them — "हिंदी" ends in a vowel sign, a spacing mark — and a
# plain \w class rejects every one, which on an India-first marketplace
# means a customer couldn't enter their own business name. Python's re
# has no \p{...} classes, so the rule is a small function over
# unicodedata categories. The frontend's booking form uses the
# equivalent \p{L}\p{M}\p{N} regex; shared/contracts/
# name-validation.json holds the accept/reject vectors both test suites
# run, which is what keeps the two from drifting apart again (the
# frontend used to use ASCII-only \w and rejected "Café Müller").
#
# Accepting marks must not become accepting "zalgo" text — one letter
# buried under a tower of stacked accents, which overflows whatever
# renders the name. Real scripts stack at most three or four marks on a
# base letter (Arabic with full vowelling, Tibetan, Thai with a tone
# mark), so a run of more than NAME_MAX_MARKS_IN_A_ROW is refused.
NAME_MIN_LENGTH = 2
NAME_MAX_LENGTH = 150
NAME_MAX_MARKS_IN_A_ROW = 4
_NAME_PUNCTUATION_INSIDE = "&.,'-"
_NAME_PUNCTUATION_AT_END = ".,)"


def _is_name_start_char(ch: str) -> bool:
    return ch == "_" or unicodedata.category(ch)[0] in ("L", "N")


def _is_name_word_char(ch: str) -> bool:
    return ch == "_" or unicodedata.category(ch)[0] in ("L", "M", "N")


def _longest_run_of_marks(value: str) -> int:
    longest = run = 0
    for ch in value:
        run = run + 1 if unicodedata.category(ch)[0] == "M" else 0
        longest = max(longest, run)
    return longest


def is_valid_name(value: str) -> bool:
    """Whether `value` (already stripped) is an acceptable business or
    website name — the one definition both validators below use."""
    if not NAME_MIN_LENGTH <= len(value) <= NAME_MAX_LENGTH:
        return False
    first, middle, last = value[0], value[1:-1], value[-1]
    if not _is_name_start_char(first):
        return False
    if not (_is_name_word_char(last) or last in _NAME_PUNCTUATION_AT_END):
        return False
    if not all(_is_name_word_char(ch) or ch.isspace() or ch in _NAME_PUNCTUATION_INSIDE for ch in middle):
        return False
    return _longest_run_of_marks(value) <= NAME_MAX_MARKS_IN_A_ROW


MIN_DELIVERY_LEAD_DAYS = 3
MAX_DELIVERY_LEAD_DAYS = 365


def validate_business_name(value: str) -> None:
    value = (value or "").strip()
    if len(value) < 2:
        raise ValidationError("Business name must be at least 2 characters.")
    if not is_valid_name(value):
        raise ValidationError(
            "Business name may only contain letters, numbers, spaces and & . , ' -"
        )


def validate_website_name(value: str) -> None:
    value = (value or "").strip()
    if len(value) < 2:
        raise ValidationError("Website name must be at least 2 characters.")
    if not is_valid_name(value):
        raise ValidationError(
            "Website name may only contain letters, numbers, spaces and & . , ' -"
        )


def validate_preferred_delivery_date(value: date | None) -> None:
    if value is None:
        return
    today = timezone.localdate()
    if value < today + timedelta(days=MIN_DELIVERY_LEAD_DAYS):
        raise ValidationError(
            f"Preferred delivery date must be at least {MIN_DELIVERY_LEAD_DAYS} days from today."
        )
    if value > today + timedelta(days=MAX_DELIVERY_LEAD_DAYS):
        raise ValidationError("Preferred delivery date is too far in the future.")


def validate_reference_links(value) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        raise ValidationError("Reference links must be a list.")
    if len(value) > 10:
        raise ValidationError("No more than 10 reference links are allowed.")
    url_re = re.compile(r"^https?://[^\s]+\.[^\s]{2,}$")
    for item in value:
        if not isinstance(item, dict) or "url" not in item:
            raise ValidationError('Each reference link must be an object with a "url" field.')
        if not url_re.match(item["url"]):
            raise ValidationError(f"Not a valid URL: {item['url']!r}")


EXTENSION_TO_CATEGORY = {
    "jpg": "IMAGE", "jpeg": "IMAGE", "png": "IMAGE", "gif": "IMAGE", "webp": "IMAGE", "svg": "IMAGE",
    "pdf": "PDF",
    "zip": "ZIP",
    "doc": "DOCX", "docx": "DOCX",
    "xls": "SPREADSHEET", "xlsx": "SPREADSHEET", "csv": "SPREADSHEET",
    "txt": "TEXT",
}


def validate_attachment(filename: str, size_bytes: int) -> str:
    """Returns the resolved FileCategory on success, raises otherwise."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    allowed = {e.lower() for e in settings.BOOKING_ATTACHMENT_ALLOWED_EXTENSIONS}
    if ext not in allowed:
        raise ValidationError(
            f"'.{ext}' files are not allowed. Allowed types: {', '.join(sorted(allowed))}."
        )

    max_bytes = settings.BOOKING_ATTACHMENT_MAX_SIZE_MB * 1024 * 1024
    if size_bytes > max_bytes:
        raise ValidationError(
            f"File is too large ({size_bytes / 1024 / 1024:.1f}MB). "
            f"Maximum is {settings.BOOKING_ATTACHMENT_MAX_SIZE_MB}MB."
        )
    if size_bytes <= 0:
        raise ValidationError("File appears to be empty.")

    return EXTENSION_TO_CATEGORY[ext]


def validate_rejection_reason(value: str) -> None:
    value = (value or "").strip()
    if len(value) < 5:
        raise ValidationError("A rejection reason is required.")


def validate_revision_reason(value: str) -> None:
    value = (value or "").strip()
    if len(value) < 5:
        raise ValidationError("A reason for the revision request is required.")


def check_duplicate_submission(idempotency_key: str | None) -> None:
    """Raises if a booking with this idempotency key already exists.
    Actual creation still relies on the DB-level unique constraint as
    the authoritative guard against a race between two concurrent
    identical requests — this is the fast, friendly pre-check."""
    if not idempotency_key:
        return
    from apps.bookings.models import Booking

    if Booking.all_objects.filter(idempotency_key=idempotency_key).exists():
        raise ValidationError(
            "This booking was already submitted.", code="duplicate_submission"
        )