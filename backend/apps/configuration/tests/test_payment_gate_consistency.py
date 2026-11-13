# File Path: backend/apps/configuration/tests/test_payment_gate_consistency.py
"""
FeatureFlags.payments_enabled (projects require payment) and
PaymentConfiguration.is_enabled (the gateway is on) are separate
switches, but the first is only coherent while the second is usable:
with the flag on and no way to pay, start_project and accept_delivery
would wait forever for a payment nobody can make. The two admin
serializers refuse the transitions that would create that state; these
tests pin both directions, plus the "don't block unrelated edits"
behavior that keeps the rule from becoming a trap.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.configuration.models import FeatureFlags, PaymentConfiguration

User = get_user_model()
VALID_PASSWORD = "Str0ng!Passw0rd"


class PaymentGateConsistencyTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="gate-admin", email="gate-admin@example.com", password=VALID_PASSWORD,
            role="ADMIN", is_staff=True, is_active=True, is_email_verified=True,
        )
        self.client.force_authenticate(self.admin)

    def tearDown(self):
        cache.clear()

    @staticmethod
    def _set_gateway(*, enabled=True, key_id="rzp_test_key", key_secret="rzp_secret"):
        config = PaymentConfiguration.load()
        config.is_enabled = enabled
        config.razorpay_key_id = key_id
        config.razorpay_key_secret = key_secret
        config.save()
        return config

    @staticmethod
    def _set_flag(value):
        flags = FeatureFlags.load()
        flags.payments_enabled = value
        flags.save()

    def _patch_flags(self, data):
        return self.client.patch(reverse("configuration:feature-flags"), data, format="json")

    def _patch_payment(self, data):
        return self.client.patch(reverse("configuration:payment"), data, format="json")

    # --- the model's own definition of "usable" --------------------

    def test_is_ready_needs_enabled_and_both_credentials(self):
        self.assertTrue(self._set_gateway().is_ready)
        self.assertFalse(self._set_gateway(enabled=False).is_ready)
        self.assertFalse(self._set_gateway(key_id="").is_ready)
        self.assertFalse(self._set_gateway(key_secret="").is_ready)

    # --- turning the flag on ---------------------------------------

    def test_flag_cannot_be_turned_on_while_gateway_is_off(self):
        self._set_gateway(enabled=False)
        response = self._patch_flags({"payments_enabled": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("payments_enabled", response.data)
        self.assertFalse(FeatureFlags.load().payments_enabled)

    def test_flag_cannot_be_turned_on_without_api_keys(self):
        self._set_gateway(enabled=True, key_id="", key_secret="")
        response = self._patch_flags({"payments_enabled": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(FeatureFlags.load().payments_enabled)

    def test_flag_can_be_turned_on_once_gateway_is_ready(self):
        self._set_gateway()
        response = self._patch_flags({"payments_enabled": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(FeatureFlags.load().payments_enabled)

    def test_flag_can_always_be_turned_off(self):
        self._set_gateway(enabled=False)
        self._set_flag(True)  # legacy / hand-edited inconsistent state
        response = self._patch_flags({"payments_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(FeatureFlags.load().payments_enabled)

    def test_unrelated_flag_edits_are_not_blocked_by_an_existing_inconsistency(self):
        self._set_gateway(enabled=False)
        self._set_flag(True)
        response = self._patch_flags({"blog_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # …and so is re-sending the value it already has.
        response = self._patch_flags({"payments_enabled": True, "blog_enabled": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    # --- breaking the gateway while the flag is on ------------------

    def test_gateway_cannot_be_disabled_while_flag_is_on(self):
        self._set_gateway()
        self._set_flag(True)
        response = self._patch_payment({"is_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Payments feature flag", str(response.data))
        self.assertTrue(PaymentConfiguration.load().is_enabled)

    def test_key_id_cannot_be_cleared_while_flag_is_on(self):
        self._set_gateway()
        self._set_flag(True)
        response = self._patch_payment({"razorpay_key_id": ""})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PaymentConfiguration.load().razorpay_key_id, "rzp_test_key")

    def test_gateway_can_be_disabled_once_flag_is_off(self):
        self._set_gateway()
        self._set_flag(False)
        response = self._patch_payment({"is_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(PaymentConfiguration.load().is_enabled)

    def test_rotating_credentials_while_flag_is_on_is_allowed(self):
        """Changing the keys (a normal operation — rotation, switching
        sandbox to live) never leaves the gateway unusable, so it must
        not be refused just because the flag is on. A blank secret in
        the form means "unchanged", not "cleared"."""
        self._set_gateway()
        self._set_flag(True)
        response = self._patch_payment(
            {"mode": "LIVE", "razorpay_key_id": "rzp_live_new", "razorpay_key_secret": "new-secret"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self._patch_payment({"razorpay_key_id": "rzp_live_newer", "razorpay_key_secret": ""})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        config = PaymentConfiguration.load()
        self.assertEqual(config.razorpay_key_id, "rzp_live_newer")
        self.assertEqual(config.razorpay_key_secret, "new-secret")
        self.assertTrue(config.is_ready)

    def test_unrelated_payment_edits_are_allowed_while_flag_is_on(self):
        self._set_gateway()
        self._set_flag(True)
        response = self._patch_payment({"default_currency": "USD"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_already_unusable_gateway_can_still_be_edited_while_flag_is_on(self):
        self._set_gateway(enabled=False)
        self._set_flag(True)  # legacy inconsistent state
        response = self._patch_payment({"razorpay_key_id": "rzp_test_other"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_both_switches_off_by_default_and_independent_of_each_other(self):
        """The gateway may be on with projects still free — the rule is
        one-directional."""
        self._set_gateway()
        self.assertFalse(FeatureFlags.load().payments_enabled)
        response = self._patch_payment({"is_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class PaymentModeKeyMatchTests(APITestCase):
    """Mode and key id must agree — see PaymentConfigurationSerializer.
    _check_mode_matches_key for the money-safety reasoning."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username="mode-admin", email="mode-admin@example.com", password=VALID_PASSWORD,
            role="ADMIN", is_staff=True, is_active=True, is_email_verified=True,
        )
        self.client.force_authenticate(self.admin)

    def tearDown(self):
        cache.clear()

    def _patch(self, data):
        return self.client.patch(reverse("configuration:payment"), data, format="json")

    def test_test_key_in_sandbox_and_live_key_in_live_are_accepted(self):
        self.assertEqual(self._patch({"mode": "SANDBOX", "razorpay_key_id": "rzp_test_abc"}).status_code, 200)
        self.assertEqual(self._patch({"mode": "LIVE", "razorpay_key_id": "rzp_live_abc"}).status_code, 200)

    def test_live_key_cannot_be_saved_in_sandbox_mode(self):
        response = self._patch({"mode": "SANDBOX", "razorpay_key_id": "rzp_live_abc"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("mode", response.data)
        self.assertEqual(PaymentConfiguration.load().razorpay_key_id, "")

    def test_test_key_cannot_be_saved_in_live_mode(self):
        response = self._patch({"mode": "LIVE", "razorpay_key_id": "rzp_test_abc"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("mode", response.data)

    def test_switching_mode_alone_is_checked_against_the_saved_key(self):
        PaymentConfiguration.objects.filter(pk=1).update(razorpay_key_id="rzp_test_abc", mode="SANDBOX")
        response = self._patch({"mode": "LIVE"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PaymentConfiguration.load().mode, "SANDBOX")

    def test_enabling_the_gateway_is_checked_too(self):
        PaymentConfiguration.objects.filter(pk=1).update(razorpay_key_id="rzp_live_abc", mode="SANDBOX")
        response = self._patch({"is_enabled": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(PaymentConfiguration.load().is_enabled)

    def test_key_without_the_razorpay_prefix_is_rejected(self):
        response = self._patch({"razorpay_key_id": "some-random-key"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("razorpay_key_id", response.data)

    def test_clearing_the_key_id_needs_no_prefix(self):
        PaymentConfiguration.objects.filter(pk=1).update(razorpay_key_id="rzp_test_abc")
        self.assertEqual(self._patch({"razorpay_key_id": ""}).status_code, 200)

    def test_unrelated_edits_are_not_blocked_by_an_existing_mismatch(self):
        """An old row (seeded from env, or edited in the Django admin)
        that already disagrees must not stop an admin rotating the
        webhook secret or changing the currency."""
        PaymentConfiguration.objects.filter(pk=1).update(razorpay_key_id="rzp_live_abc", mode="SANDBOX")
        response = self._patch({"razorpay_webhook_secret": "whsec", "default_currency": "USD"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)