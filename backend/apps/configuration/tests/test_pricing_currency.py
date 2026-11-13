# File Path: backend/apps/configuration/tests/test_pricing_currency.py
"""
There is exactly one currency setting — PaymentConfiguration.
default_currency — and it is validated. These tests pin the three
things that went wrong when there were two free-text-ish ones: an
unsupported value being accepted (and later mis-scaling a charge), the
site "currency" setting existing without driving anything, and the
public config / catalog quoting a different currency from the one
customers are billed in.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.models import Package, ServiceCategory
from apps.configuration.models import SUPPORTED_CURRENCIES, PaymentConfiguration, SiteConfiguration
from apps.configuration.services import get_pricing_currency

User = get_user_model()
VALID_PASSWORD = "Str0ng!Passw0rd"


class PricingCurrencyTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="cur-admin", email="cur-admin@example.com", password=VALID_PASSWORD,
            role="ADMIN", is_staff=True, is_active=True, is_email_verified=True,
        )
        category = ServiceCategory.objects.create(name="Currency Svc", slug="currency-svc")
        Package.objects.create(
            service_category=category, tier="BASIC", name="Currency Pkg", slug="currency-pkg",
            description="x", starting_price="1000.00", delivery_days=7, revision_count=1,
            support_duration_days=30, status=Package.Status.PUBLISHED,
        )

    def tearDown(self):
        cache.clear()

    def _set_currency(self, code):
        config = PaymentConfiguration.load()
        config.default_currency = code
        config.save()

    # --- validation -------------------------------------------------

    def test_supported_currencies_are_all_two_decimal_currencies(self):
        """money.PAISE_PER_RUPEE is 100; a zero- or three-decimal
        currency in this list would be silently mis-scaled."""
        for zero_or_three_decimal in ("JPY", "KRW", "VND", "KWD", "BHD", "OMR"):
            self.assertNotIn(zero_or_three_decimal, SUPPORTED_CURRENCIES)

    def test_admin_can_choose_every_supported_currency(self):
        self.client.force_authenticate(self.admin)
        for code in SUPPORTED_CURRENCIES:
            with self.subTest(code=code):
                response = self.client.patch(reverse("configuration:payment"), {"default_currency": code}, format="json")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(PaymentConfiguration.load().default_currency, code)

    def test_unsupported_or_malformed_currency_is_rejected(self):
        self.client.force_authenticate(self.admin)
        for bad in ("JPY", "inr", "XYZ", "RS", "", "₹"):
            with self.subTest(bad=bad):
                response = self.client.patch(reverse("configuration:payment"), {"default_currency": bad}, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("default_currency", response.data)
        self.assertEqual(PaymentConfiguration.load().default_currency, "INR")

    # --- one source of truth ---------------------------------------

    def test_pricing_currency_follows_payment_configuration(self):
        self.assertEqual(get_pricing_currency(), "INR")
        self._set_currency("USD")
        self.assertEqual(get_pricing_currency(), "USD")

    def test_public_config_publishes_the_payment_currency(self):
        self._set_currency("EUR")
        response = self.client.get(reverse("configuration:public"))
        self.assertEqual(response.data["site"]["currency"], "EUR")

    def test_site_settings_report_the_payment_currency_and_ignore_writes(self):
        self.client.force_authenticate(self.admin)
        self._set_currency("GBP")
        response = self.client.get(reverse("configuration:site"))
        self.assertEqual(response.data["currency"], "GBP")

        response = self.client.patch(reverse("configuration:site"), {"currency": "USD", "tagline": "Hi"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["currency"], "GBP")
        self.assertEqual(PaymentConfiguration.load().default_currency, "GBP")
        self.assertEqual(SiteConfiguration.load().tagline, "Hi")

    def test_site_configuration_has_no_currency_column_of_its_own(self):
        self.assertNotIn("currency", [f.name for f in SiteConfiguration._meta.get_fields()])

    # --- catalog ----------------------------------------------------

    def test_catalog_quotes_prices_in_the_payment_currency(self):
        response = self.client.get(reverse("catalog:packages"))
        self.assertEqual(response.data["results"][0]["currency"], "INR")
        response = self.client.get(reverse("catalog:package-detail", args=["currency-pkg"]))
        self.assertEqual(response.data["currency"], "INR")

        self._set_currency("USD")
        response = self.client.get(reverse("catalog:packages"))
        self.assertEqual(response.data["results"][0]["currency"], "USD")
        response = self.client.get(reverse("catalog:package-detail", args=["currency-pkg"]))
        self.assertEqual(response.data["currency"], "USD")