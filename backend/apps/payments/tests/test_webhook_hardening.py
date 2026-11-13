# File Path: backend/apps/payments/tests/test_webhook_hardening.py
"""
Regression tests for the Part 6 re-audit's findings on the webhook
endpoint — the one view in this app that is open to the whole internet.
Everything here is about what a stranger (or a misbehaving proxy) can
send before the signature has been checked, and what the endpoint is
allowed to do with it: answer with a 4xx instead of crashing, store
nothing from an unverified body, and never be throttled like a browsing
visitor. Signatures are computed for real, as in test_webhooks.py.
"""

import hashlib
import hmac
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.payments.models import PaymentEvent, WebhookEvent
from apps.payments.views import PaymentWebhookThrottle, RazorpayWebhookView

from .test_order_creation import PaymentFixtureMixin
from .test_webhooks import WEBHOOK_SECRET, _payment_captured_payload, _signed_body


def _sign(body) -> str:
    raw = body.encode() if isinstance(body, str) else body
    return hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()


class WebhookEndpointInputTests(PaymentFixtureMixin, APITestCase):
    def _post(self, body, *, signature=None, event_id="evt_h1"):
        headers = {"HTTP_X_RAZORPAY_EVENT_ID": event_id}
        if signature is not None:
            headers["HTTP_X_RAZORPAY_SIGNATURE"] = signature
        return self.client.post(
            reverse("payments:webhook"), data=body, content_type="application/json", **headers
        )

    # --- things that used to be a 500 --------------------------------

    def test_a_body_that_is_not_utf8_is_a_400(self):
        response = self._post(b"\xff\xfe\x00{", signature="irrelevant")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_non_ascii_signature_is_a_400_not_a_crash(self):
        """The SDK's constant-time compare raises TypeError on non-ASCII
        text; a header value is something a stranger controls."""
        body, _ = _signed_body(_payment_captured_payload())
        response = self._post(body, signature="é" * 64)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(WebhookEvent.objects.filter(razorpay_event_id="evt_h1", signature_verified=False).exists())

    def test_an_overlong_event_id_is_a_400(self):
        body, signature = _signed_body(_payment_captured_payload())
        response = self._post(body, signature=signature, event_id="e" * 65)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    def test_a_json_array_with_a_bad_signature_is_a_400(self):
        response = self._post("[1, 2, 3]", signature="nope")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # --- verified bodies that aren't what Razorpay sends ----------------

    def test_a_verified_body_that_is_not_an_object_is_acknowledged_as_unknown(self):
        body = "[1, 2, 3]"
        response = self._post(body, signature=_sign(body))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = WebhookEvent.objects.get(razorpay_event_id="evt_h1")
        self.assertEqual(event.event_type, "unknown")
        self.assertTrue(event.processed)

    def test_a_verified_body_too_deeply_nested_to_parse_is_survived(self):
        body = "[" * 100_000 + "]" * 100_000  # json.loads raises RecursionError on this
        response = self._post(body, signature=_sign(body))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(WebhookEvent.objects.get(razorpay_event_id="evt_h1").event_type, "unknown")

    def test_an_event_name_that_is_not_a_string_is_recorded_as_unknown(self):
        body = '{"event": {"nested": "object"}}'
        response = self._post(body, signature=_sign(body))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(WebhookEvent.objects.get(razorpay_event_id="evt_h1").event_type, "unknown")

    def test_an_overlong_event_name_is_clipped_to_its_column(self):
        body = '{"event": "%s"}' % ("x" * 500)
        response = self._post(body, signature=_sign(body))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        max_length = WebhookEvent._meta.get_field("event_type").max_length
        self.assertLessEqual(len(WebhookEvent.objects.get(razorpay_event_id="evt_h1").event_type), max_length)

    # --- an unverified body is never trusted, and never stored -----------

    def test_an_unverified_delivery_stores_nothing_from_its_body(self):
        forged = _payment_captured_payload(order_id="order_FORGED")
        forged["padding"] = "x" * 5000
        body, _ = _signed_body(forged)
        response = self._post(body, signature="forged")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        event = WebhookEvent.objects.get(razorpay_event_id="evt_h1")
        self.assertEqual(event.event_type, "unverified")
        self.assertEqual(event.payload, {})
        self.assertFalse(event.signature_verified)
        audit = PaymentEvent.objects.get(event_type=PaymentEvent.EventType.WEBHOOK_VERIFICATION_FAILED)
        self.assertNotIn("payment.captured", audit.description)
        self.assertNotIn("order_FORGED", audit.description)

    def test_a_forged_replay_cannot_overwrite_a_verified_unprocessed_event(self):
        """A real event whose processing failed waits for Razorpay's
        retry. A stranger replaying its id must not erase what was
        recorded."""
        WebhookEvent.objects.create(
            razorpay_event_id="evt_keep", event_type="payment.captured", payload={"event": "payment.captured"},
            signature_verified=True, processed=False, error_message="boom",
        )
        response = self._post("{}", signature="forged", event_id="evt_keep")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        event = WebhookEvent.objects.get(razorpay_event_id="evt_keep")
        self.assertEqual(event.event_type, "payment.captured")
        self.assertEqual(event.payload, {"event": "payment.captured"})
        self.assertTrue(event.signature_verified)
        self.assertEqual(event.error_message, "boom")

    def test_a_verified_retry_clears_the_stale_error_of_the_failed_attempt(self):
        WebhookEvent.objects.create(
            razorpay_event_id="evt_retry", event_type="payment.captured", payload={},
            signature_verified=True, processed=False, error_message="boom",
        )
        body, signature = _signed_body(_payment_captured_payload(order_id="order_NOT_OURS"))
        response = self._post(body, signature=signature, event_id="evt_retry")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        event = WebhookEvent.objects.get(razorpay_event_id="evt_retry")
        self.assertTrue(event.processed)
        self.assertEqual(event.error_message, "")


class WebhookThrottleTests(PaymentFixtureMixin, APITestCase):
    """The rest of the suite switches throttling off (settings/test.py),
    so this is the one place the webhook's own scope is exercised."""

    def setUp(self):
        super().setUp()
        cache.clear()
        patcher = mock.patch.dict(PaymentWebhookThrottle.THROTTLE_RATES, {"payment_webhook": "3/min"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

    def _forged(self):
        return self.client.post(
            reverse("payments:webhook"), data="{}", content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="forged", HTTP_X_RAZORPAY_EVENT_ID="evt_t",
        )

    def test_a_flood_of_deliveries_from_one_address_is_throttled(self):
        for _ in range(3):
            self.assertNotEqual(self._forged().status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(self._forged().status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_another_address_is_not_affected(self):
        for _ in range(4):
            self._forged()
        other = self.client.post(
            reverse("payments:webhook"), data="{}", content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="forged", HTTP_X_RAZORPAY_EVENT_ID="evt_t", REMOTE_ADDR="203.0.113.9",
        )
        self.assertNotEqual(other.status_code, status.HTTP_429_TOO_MANY_REQUESTS)


class WebhookThrottleConfigurationTests(SimpleTestCase):
    def test_the_view_uses_its_own_scope_not_the_anonymous_default(self):
        self.assertEqual(RazorpayWebhookView.throttle_classes, [PaymentWebhookThrottle])

    def test_the_production_rate_is_defined_and_generous(self):
        """Missing, DRF would raise at request time in production (the
        test settings blank every rate, so nothing else would notice);
        too low, real events would be refused on a busy day — it was
        the anonymous 100/hour before."""
        from config.settings import base

        rate = base.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["payment_webhook"]
        requests, seconds = PaymentWebhookThrottle().parse_rate(rate)
        anonymous_requests, anonymous_seconds = PaymentWebhookThrottle().parse_rate(
            base.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["anon"]
        )
        self.assertGreaterEqual(requests / seconds, 100 * anonymous_requests / anonymous_seconds)