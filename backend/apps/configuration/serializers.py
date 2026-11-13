"""
Every secret field (SMTP password, storage/payment API secrets) is
write_only here — a GET from an admin settings page never echoes the
real value back, only a `<field>_is_set` boolean the frontend can show
as "configured" / "not set" without ever holding the plaintext
client-side. This is a second, independent layer on top of
EncryptedTextField's at-rest encryption (fields.py): that one protects
a database dump, this one protects the browser network tab, React
DevTools state, and server logs of API responses. An admin who wants
to change a secret sends a new value; an admin who wants to leave it
alone sends nothing (PATCH, not PUT — see views.py) and the stored
value is untouched.
"""

from rest_framework import serializers

from .models import (
    EmailConfiguration,
    FeatureFlags,
    PaymentConfiguration,
    SEOConfiguration,
    SiteConfiguration,
    StorageConfiguration,
)
from .services import get_pricing_currency


class SiteConfigurationSerializer(serializers.ModelSerializer):
    # Read-only and derived: the currency is configured in Payment
    # Settings (see SiteConfiguration for why it is no longer stored
    # here), but the General Settings page and anything reading this
    # shape still want to show it.
    currency = serializers.SerializerMethodField()

    def get_currency(self, obj):
        return get_pricing_currency()

    class Meta:
        model = SiteConfiguration
        fields = [
            "website_name",
            "tagline",
            "description",
            "logo_url",
            "favicon_url",
            "footer_logo_url",
            "light_logo_url",
            "dark_logo_url",
            "primary_color",
            "secondary_color",
            "accent_color",
            "default_language",
            "timezone",
            "date_format",
            "currency",
            "contact_email",
            "support_email",
            "support_phone",
            "business_address",
            "social_links",
            "copyright_text",
            "footer_text",
            "updated_at",
        ]
        read_only_fields = [
            "updated_at", "logo_url", "favicon_url", "footer_logo_url", "light_logo_url", "dark_logo_url",
        ]
        # *_key fields (logo_key, favicon_key, ...) are deliberately
        # excluded: they're an internal implementation detail for
        # cleaning up the old file on re-upload (see services.py),
        # not something an admin form needs to see or edit directly.
        # Logo/favicon/footer_logo *_url fields are also read-only
        # here — they're only ever set via the dedicated upload
        # endpoint (SiteAssetUploadView), never by hand-typing a URL
        # into the general settings form.


class SEOConfigurationSerializer(serializers.ModelSerializer):
    class Meta:
        model = SEOConfiguration
        fields = [
            "site_title",
            "meta_description",
            "meta_keywords",
            "canonical_url",
            "robots_directive",
            "google_verification",
            "bing_verification",
            "og_title",
            "og_description",
            "facebook_domain_verification",
            "twitter_site",
            "twitter_card_type",
            "default_share_image_url",
            "json_ld_schema",
            "updated_at",
        ]
        read_only_fields = ["updated_at", "default_share_image_url"]


class StorageConfigurationSerializer(serializers.ModelSerializer):
    s3_secret_access_key = serializers.CharField(write_only=True, required=False, allow_blank=True)
    cloudinary_api_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    s3_secret_access_key_is_set = serializers.SerializerMethodField()
    cloudinary_api_secret_is_set = serializers.SerializerMethodField()

    class Meta:
        model = StorageConfiguration
        fields = [
            "active_provider",
            "s3_enabled",
            "cloudinary_enabled",
            "s3_access_key_id",
            "s3_secret_access_key",
            "s3_secret_access_key_is_set",
            "s3_bucket_name",
            "s3_region",
            "cloudinary_cloud_name",
            "cloudinary_api_key",
            "cloudinary_api_secret",
            "cloudinary_api_secret_is_set",
            "last_tested_at",
            "last_test_success",
            "updated_at",
        ]
        read_only_fields = ["last_tested_at", "last_test_success", "updated_at"]

    def get_s3_secret_access_key_is_set(self, obj):
        return bool(obj.s3_secret_access_key)

    def get_cloudinary_api_secret_is_set(self, obj):
        return bool(obj.cloudinary_api_secret)

    def update(self, instance, validated_data):
        # A blank submitted value means "leave the existing secret
        # alone", not "clear it" — an admin re-saving the S3 bucket
        # name shouldn't have to also re-paste the secret key every
        # time just because the form field renders empty (write_only
        # fields never come back from GET, so the form can't
        # pre-fill them).
        for secret_field in ("s3_secret_access_key", "cloudinary_api_secret"):
            if secret_field in validated_data and not validated_data[secret_field]:
                validated_data.pop(secret_field)
        return super().update(instance, validated_data)


class EmailConfigurationSerializer(serializers.ModelSerializer):
    smtp_password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    smtp_password_is_set = serializers.SerializerMethodField()

    class Meta:
        model = EmailConfiguration
        fields = [
            "smtp_host",
            "smtp_port",
            "smtp_username",
            "smtp_password",
            "smtp_password_is_set",
            "sender_name",
            "sender_email",
            "reply_email",
            "use_tls",
            "use_ssl",
            "last_tested_at",
            "last_test_success",
            "updated_at",
        ]
        read_only_fields = ["last_tested_at", "last_test_success", "updated_at"]

    def get_smtp_password_is_set(self, obj):
        return bool(obj.smtp_password)

    def validate(self, attrs):
        # Django's SMTP backend refuses to even be constructed with both
        # set — and now that real mail is sent through this
        # configuration, saving the combination would break every
        # verification and password-reset email until someone noticed.
        use_tls = attrs.get("use_tls", self.instance.use_tls if self.instance else False)
        use_ssl = attrs.get("use_ssl", self.instance.use_ssl if self.instance else False)
        if use_tls and use_ssl:
            raise serializers.ValidationError({"use_ssl": "Use either TLS or SSL, not both."})
        return attrs

    def update(self, instance, validated_data):
        if "smtp_password" in validated_data and not validated_data["smtp_password"]:
            validated_data.pop("smtp_password")
        return super().update(instance, validated_data)


class PaymentConfigurationSerializer(serializers.ModelSerializer):
    razorpay_key_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    razorpay_webhook_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    razorpay_key_secret_is_set = serializers.SerializerMethodField()
    razorpay_webhook_secret_is_set = serializers.SerializerMethodField()

    class Meta:
        model = PaymentConfiguration
        fields = [
            "razorpay_key_id",
            "razorpay_key_secret",
            "razorpay_key_secret_is_set",
            "razorpay_webhook_secret",
            "razorpay_webhook_secret_is_set",
            "default_currency",
            "mode",
            "is_enabled",
            "last_tested_at",
            "last_test_success",
            "updated_at",
        ]
        read_only_fields = ["last_tested_at", "last_test_success", "updated_at"]

    def get_razorpay_key_secret_is_set(self, obj):
        return bool(obj.razorpay_key_secret)

    def get_razorpay_webhook_secret_is_set(self, obj):
        return bool(obj.razorpay_webhook_secret)

    def validate(self, attrs):
        instance = self.instance
        if instance is not None:
            self._check_mode_matches_key(attrs, instance)
            self._check_gateway_stays_usable_while_payments_required(attrs, instance)
        return attrs

    @staticmethod
    def _check_mode_matches_key(attrs, instance):
        """Sandbox must mean a test key and Live must mean a live key.

        Razorpay issues `rzp_test_…` and `rzp_live_…` key ids, and
        nothing else in the system reads `mode`, so before this check
        the two were free to disagree: an admin could leave the mode on
        Sandbox, paste a live key, enable payments, and take real money
        while every screen said "Sandbox" — or choose Live and quietly
        keep running test checkouts. Only evaluated when one of the
        involved fields is part of the save, so an old row that already
        disagrees doesn't block unrelated edits (like rotating the
        webhook secret)."""
        if not {"mode", "razorpay_key_id", "is_enabled"} & attrs.keys():
            return
        key_id = attrs.get("razorpay_key_id", instance.razorpay_key_id)
        if not key_id:
            return
        mode = attrs.get("mode", instance.mode)
        expected_prefix = "rzp_live_" if mode == PaymentConfiguration.Mode.LIVE else "rzp_test_"
        if not key_id.startswith(("rzp_test_", "rzp_live_")):
            raise serializers.ValidationError(
                {"razorpay_key_id": "Razorpay key IDs start with rzp_test_ (test mode) or rzp_live_ (live mode)."}
            )
        if not key_id.startswith(expected_prefix):
            if mode == PaymentConfiguration.Mode.LIVE:
                message = "Live mode needs a live key ID (rzp_live_…); this looks like a test key."
            else:
                message = "Sandbox mode needs a test key ID (rzp_test_…); this looks like a live key."
            raise serializers.ValidationError({"mode": message})

    @staticmethod
    def _check_gateway_stays_usable_while_payments_required(attrs, instance):
        """Refuse a save that would leave FeatureFlags.payments_enabled
        on with a gateway nobody can pay through — switching the
        gateway off, or clearing its key id, while projects are
        required to be paid for. That combination deadlocks the
        project lifecycle (start_project and accept_delivery wait for
        a payment that can no longer be made), so it is rejected here
        rather than discovered by the first customer. A save that
        doesn't *cause* the problem (the gateway was already unusable)
        is left alone so unrelated edits aren't blocked by an
        inconsistency that predates them. Reads the other singleton
        straight from the database (not the per-process cache) since
        this is a write-path decision."""
        if not instance.is_ready:
            return

        key_secret = attrs.get("razorpay_key_secret") or instance.razorpay_key_secret
        still_ready = bool(
            attrs.get("is_enabled", instance.is_enabled)
            and attrs.get("razorpay_key_id", instance.razorpay_key_id)
            and key_secret
        )
        if not still_ready and FeatureFlags.load().payments_enabled:
            raise serializers.ValidationError(
                "Payments are required for projects (Feature Flags → Payments), so the payment "
                "gateway can't be switched off or left without API keys. Turn the Payments "
                "feature flag off first."
            )

    def update(self, instance, validated_data):
        for secret_field in ("razorpay_key_secret", "razorpay_webhook_secret"):
            if secret_field in validated_data and not validated_data[secret_field]:
                validated_data.pop(secret_field)
        return super().update(instance, validated_data)


class FeatureFlagsSerializer(serializers.ModelSerializer):
    def validate(self, attrs):
        """payments_enabled makes the project lifecycle require
        payment, so it can only be switched *on* while the payment
        gateway can actually take one — otherwise no advance could be
        paid and no project could ever start. See PaymentConfiguration
        for how the two switches relate. Only the off→on transition
        is checked; re-saving other flags never fails because of it."""
        turning_on = attrs.get("payments_enabled") and not (self.instance and self.instance.payments_enabled)
        if turning_on and not PaymentConfiguration.load().is_ready:
            raise serializers.ValidationError(
                {
                    "payments_enabled": (
                        "Enable the payment gateway and save its Razorpay API keys "
                        "(Payment Settings) before requiring payment for projects."
                    )
                }
            )
        return attrs

    class Meta:
        model = FeatureFlags
        fields = [
            "blog_enabled",
            "booking_enabled",
            "reviews_enabled",
            "support_enabled",
            "payments_enabled",
            "registration_enabled",
            "developer_signup_enabled",
            "customer_signup_enabled",
            "maintenance_mode",
            "updated_at",
        ]
        read_only_fields = ["updated_at"]