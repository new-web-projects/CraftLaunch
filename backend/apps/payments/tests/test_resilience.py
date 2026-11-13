# File Path: backend/apps/payments/tests/test_resilience.py
"""
Regression tests for the Part 6 re-audit's payment-flow findings — the
ways a *real* payment flow goes sideways that the happy-path tests never
exercised: a gateway that's off or unreachable at the moment of the
click, a customer retrying after a failed attempt, a transient
verification error for a payment that actually succeeded, and webhooks
arriving late or out of order. Razorpay's own API is mocked, as in the
neighbouring test modules; webhook signatures are computed for real.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import razorpay.errors
import requests
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from apps.bookings.models import Booking
from apps.configuration.models import PaymentConfiguration
from apps.payments.models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction, ProjectPriceSnapshot
from apps.payments.services import (
    PaymentCalculationService,
    PaymentOrderService,
    PaymentVerificationService,
    WebhookService,
)

from .test_order_creation import PaymentFixtureMixin
from .test_verification import _razorpay_payment_entity
from .test_webhooks import _payment_captured_payload, _signed_body

ADVANCE = Payment.Phase.ADVANCE_PAYMENT
GET_CLIENT = "apps.payments.services.RazorpayClientFactory.get_client"


class OrderCreationClaimRecoveryTests(PaymentFixtureMixin, TestCase):
    """Order creation claims the Payment ("an order is being created")
    before calling Razorpay. Every way that call can fail must hand the
    claim back — otherwise the customer is told forever that an order is
    "already being created" for one that will never exist."""

    def _create(self, booking):
        return PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)

    def test_disabled_gateway_does_not_claim_the_payment(self):
        booking = self._accepted_booking()
        self.payment_config.is_enabled = False
        self.payment_config.save()

        with self.assertRaises(ValidationError):
            self._create(booking)

        # Nothing was claimed, so there is nothing to get stuck on...
        self.assertFalse(Payment.objects.filter(booking=booking, status=Payment.Status.ORDER_CREATED).exists())

        # ...and once the admin re-enables the gateway, paying just works.
        self.payment_config.is_enabled = True
        self.payment_config.save()
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            order = self._create(booking)
        self.assertEqual(order.status, PaymentOrder.Status.CREATED)

    def test_unconfigured_gateway_does_not_claim_the_payment(self):
        booking = self._accepted_booking()
        self.payment_config.razorpay_key_secret = ""
        self.payment_config.save()

        with self.assertRaises(ValidationError):
            self._create(booking)
        self.assertFalse(Payment.objects.filter(booking=booking, status=Payment.Status.ORDER_CREATED).exists())

    def test_network_error_releases_the_claim_and_a_retry_succeeds(self):
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        client.order.create.side_effect = requests.exceptions.ConnectionError("connection dropped")

        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError) as ctx:
                self._create(booking)
        # A friendly, retryable message — not a raw transport error (a 500).
        self.assertIn("try again", ctx.exception.messages[0].lower())

        payment = Payment.objects.get(booking=booking, phase=ADVANCE)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertTrue(PaymentEvent.objects.filter(payment=payment, event_type=PaymentEvent.EventType.FAILED).exists())

        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            order = self._create(booking)
        self.assertEqual(order.payment_id, payment.id)

    def test_razorpay_error_releases_the_claim(self):
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        client.order.create.side_effect = razorpay.errors.ServerError("razorpay down")
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                self._create(booking)
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            self.assertEqual(self._create(booking).status, PaymentOrder.Status.CREATED)

    def test_unexpected_error_releases_the_claim_and_still_propagates(self):
        """A bug-shaped failure (not a gateway error) must not be
        swallowed into a friendly message — but it must not leave the
        Payment wedged either."""
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        client.order.create.side_effect = RuntimeError("unexpected")
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(RuntimeError):
                self._create(booking)
        self.assertEqual(Payment.objects.get(booking=booking, phase=ADVANCE).status, Payment.Status.FAILED)

        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            self.assertEqual(self._create(booking).status, PaymentOrder.Status.CREATED)

    def test_failure_recording_the_order_releases_the_claim(self):
        booking = self._accepted_booking()
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            with patch("apps.payments.services.PaymentOrder.objects.create", side_effect=RuntimeError("db hiccup")):
                with self.assertRaises(RuntimeError):
                    self._create(booking)
        payment = Payment.objects.get(booking=booking, phase=ADVANCE)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        # The customer-visible reason is the fixed sentence; the orphaned
        # Razorpay order stays traceable in the admin-only audit trail.
        self.assertNotIn("order_MOCKED123", payment.failure_reason)
        event = PaymentEvent.objects.get(payment=payment, event_type=PaymentEvent.EventType.FAILED)
        self.assertIn("order_MOCKED123", event.description)
        self.assertEqual(event.metadata["razorpay_order_id"], "order_MOCKED123")

    def test_fresh_claim_with_no_order_is_not_taken_over(self):
        """A claim younger than CLAIM_STALE_AFTER belongs to a request
        that may still be talking to Razorpay."""
        booking = self._accepted_booking()
        Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        client = self._mock_razorpay_client()
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError) as ctx:
                self._create(booking)
        self.assertIn("already being created", ctx.exception.messages[0])
        client.order.create.assert_not_called()

    def test_abandoned_claim_is_taken_over(self):
        """The request that made a claim died (killed worker, deploy
        mid-request) before recording an order: nothing would ever
        release it, so after CLAIM_STALE_AFTER the next request does."""
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        # update(), not save(): auto_now would stamp "now" over the backdate.
        Payment.objects.filter(pk=payment.pk).update(
            updated_at=timezone.now() - PaymentOrderService.CLAIM_STALE_AFTER - timedelta(seconds=5)
        )
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            order = self._create(booking)
        self.assertEqual(order.payment_id, payment.id)
        self.assertEqual(order.status, PaymentOrder.Status.CREATED)


class RetryAfterFailureTests(PaymentFixtureMixin, TestCase):
    def _order_then_fail(self, booking):
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client({"id": "order_FIRST", "status": "created"})):
            first = PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)
        Payment.objects.filter(pk=first.payment_id).update(status=Payment.Status.FAILED)
        return first

    def test_retry_retires_the_previous_order(self):
        """At most one active order per Payment must hold structurally:
        the failed attempt's order may not stay ACTIVE beside the new one."""
        booking = self._accepted_booking()
        first = self._order_then_fail(booking)

        with patch(GET_CLIENT, return_value=self._mock_razorpay_client({"id": "order_SECOND", "status": "created"})):
            second = PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)

        first.refresh_from_db()
        self.assertEqual(first.status, PaymentOrder.Status.CANCELLED)
        active = PaymentOrder.objects.filter(payment_id=second.payment_id, status__in=PaymentOrder.ACTIVE_STATUSES)
        self.assertEqual([o.id for o in active], [second.id])

    def test_duplicate_click_during_retry_is_not_handed_the_old_failed_order(self):
        booking = self._accepted_booking()
        first = self._order_then_fail(booking)

        # Simulate a retry that has claimed the Payment but not yet got
        # its order back from Razorpay: claim committed, old order
        # retired, no new order row yet.
        captured = {}

        def second_click_mid_flight(*args, **kwargs):
            try:
                PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)
            except ValidationError as exc:
                captured["error"] = exc.messages[0]
            return {"id": "order_SECOND", "status": "created"}

        client = MagicMock()
        client.order.create.side_effect = second_click_mid_flight
        with patch(GET_CLIENT, return_value=client):
            PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)

        self.assertIn("already being created", captured.get("error", ""))
        self.assertEqual(client.order.create.call_count, 1)
        first.refresh_from_db()
        self.assertEqual(first.status, PaymentOrder.Status.CANCELLED)

    def test_a_retired_order_can_still_be_paid_from_an_open_checkout_window(self):
        """Retiring an order only changes *our* bookkeeping — a payment
        the customer completes in a checkout window they left open is
        still found (by Razorpay order id) and recorded."""
        booking = self._accepted_booking()
        first = self._order_then_fail(booking)
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client({"id": "order_SECOND", "status": "created"})):
            PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)

        body, signature = _signed_body(_payment_captured_payload(order_id="order_FIRST", payment_id="pay_LATE"))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_retired_paid")

        first.refresh_from_db()
        self.assertEqual(first.status, PaymentOrder.Status.PAID)
        self.assertEqual(Payment.objects.get(pk=first.payment_id).status, Payment.Status.CAPTURED)


class LateSuccessAfterFailureTests(PaymentFixtureMixin, TestCase):
    """"Failed" describes an attempt, not the order: Razorpay Checkout
    lets a customer retry in the same modal and succeed on the same
    order, and a transient verification error says nothing about whether
    money moved. Verified evidence of a successful payment must always
    be recordable."""

    def _make_order(self, payment_status):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=payment_status,
        )
        return PaymentOrder.objects.create(
            payment=payment, razorpay_order_id="order_MOCKED123", amount=Decimal("500.00"),
            amount_paise=50000, currency="INR", receipt="late-receipt-1", status=PaymentOrder.Status.CREATED,
        )

    def _verify(self, order, entity=None):
        client = MagicMock()
        client.payment.fetch.return_value = entity or _razorpay_payment_entity()
        with patch(GET_CLIENT, return_value=client):
            return PaymentVerificationService.verify_payment(
                order.id, razorpay_order_id="order_MOCKED123", razorpay_payment_id="pay_MOCKED456",
                razorpay_signature="sig", customer=self.customer,
            )

    def test_webhook_capture_after_a_failed_attempt_is_recorded(self):
        order = self._make_order(Payment.Status.FAILED)
        body, signature = _signed_body(_payment_captured_payload())
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_late_1")

        order.payment.refresh_from_db()
        self.assertEqual(order.payment.status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.filter(razorpay_payment_id="pay_MOCKED456").count(), 1)

    def test_verify_after_a_failed_attempt_captures(self):
        order = self._make_order(Payment.Status.FAILED)
        payment = self._verify(order)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)

    def test_verify_after_verification_failed_captures(self):
        order = self._make_order(Payment.Status.VERIFICATION_FAILED)
        payment = self._verify(order)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)

    def test_transient_razorpay_error_during_verify_is_not_a_verification_failure(self):
        order = self._make_order(Payment.Status.ORDER_CREATED)
        client = MagicMock()
        client.payment.fetch.side_effect = requests.exceptions.Timeout("slow")
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError) as ctx:
                PaymentVerificationService.verify_payment(
                    order.id, razorpay_order_id="order_MOCKED123", razorpay_payment_id="pay_MOCKED456",
                    razorpay_signature="sig", customer=self.customer,
                )
        self.assertIn("try again", ctx.exception.messages[0].lower())

        order.payment.refresh_from_db()
        self.assertEqual(order.payment.status, Payment.Status.ORDER_CREATED)  # untouched — not VERIFICATION_FAILED
        self.assertTrue(
            PaymentEvent.objects.filter(
                payment=order.payment, event_type=PaymentEvent.EventType.VERIFICATION_ATTEMPTED,
                description__startswith="Could not fetch payment details",
            ).exists()
        )

        # The customer's next attempt, once Razorpay answers, goes through.
        self.assertEqual(self._verify(order).status, Payment.Status.CAPTURED)

    def test_razorpay_api_error_during_verify_is_not_a_verification_failure_either(self):
        order = self._make_order(Payment.Status.ORDER_CREATED)
        client = MagicMock()
        client.payment.fetch.side_effect = razorpay.errors.ServerError("down")
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                PaymentVerificationService.verify_payment(
                    order.id, razorpay_order_id="order_MOCKED123", razorpay_payment_id="pay_MOCKED456",
                    razorpay_signature="sig", customer=self.customer,
                )
        order.payment.refresh_from_db()
        self.assertEqual(order.payment.status, Payment.Status.ORDER_CREATED)

    def test_a_refunded_payment_cannot_be_recaptured(self):
        """The widened graph must not reopen terminal states."""
        order = self._make_order(Payment.Status.REFUNDED)
        with self.assertRaises(ValidationError):
            self._verify(order)
        order.payment.refresh_from_db()
        self.assertEqual(order.payment.status, Payment.Status.REFUNDED)


class WebhookOrderingTests(PaymentFixtureMixin, TestCase):
    def _two_orders(self):
        """A Payment that has been retried: order_OLD (retired) then
        order_NEW (the live attempt)."""
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        old = PaymentOrder.objects.create(
            payment=payment, razorpay_order_id="order_OLD", amount=Decimal("500.00"), amount_paise=50000,
            currency="INR", receipt="ord-old", status=PaymentOrder.Status.CANCELLED,
        )
        new = PaymentOrder.objects.create(
            payment=payment, razorpay_order_id="order_NEW", amount=Decimal("500.00"), amount_paise=50000,
            currency="INR", receipt="ord-new", status=PaymentOrder.Status.CREATED,
        )
        return payment, old, new

    @staticmethod
    def _failed_payload(order_id):
        return {
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_X", "order_id": order_id, "error_code": "BAD_REQUEST_ERROR",
                        "error_description": "Card declined.",
                    }
                }
            },
        }

    def test_late_failure_for_a_superseded_order_does_not_fail_the_live_retry(self):
        payment, _old, _new = self._two_orders()
        body, signature = _signed_body(self._failed_payload("order_OLD"))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_old_fail")

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)  # the new attempt is still alive

    def test_failure_for_the_latest_order_still_fails_the_payment(self):
        payment, _old, _new = self._two_orders()
        body, signature = _signed_body(self._failed_payload("order_NEW"))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_new_fail")

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.FAILED)

    def test_currency_mismatch_does_not_capture(self):
        payment, _old, _new = self._two_orders()
        body, signature = _signed_body(_payment_captured_payload(order_id="order_NEW", currency="USD"))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_usd")

        payment.refresh_from_db()
        self.assertNotEqual(payment.status, Payment.Status.CAPTURED)
        self.assertTrue(
            PaymentEvent.objects.filter(
                payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH,
                description__contains="currency",
            ).exists()
        )

    def test_a_second_capture_for_an_already_paid_payment_is_flagged_not_absorbed(self):
        payment, _old, _new = self._two_orders()
        first_body, first_sig = _signed_body(_payment_captured_payload(order_id="order_NEW", payment_id="pay_ONE"))
        WebhookService.process_webhook(raw_body=first_body, signature=first_sig, event_id="evt_pay_one")
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CAPTURED)

        # The customer also paid the retired order from a window they left open.
        second_body, second_sig = _signed_body(_payment_captured_payload(order_id="order_OLD", payment_id="pay_TWO"))
        WebhookService.process_webhook(raw_body=second_body, signature=second_sig, event_id="evt_pay_two")

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CAPTURED)  # unchanged
        self.assertTrue(
            PaymentEvent.objects.filter(
                payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH,
                description__contains="charged twice",
            ).exists()
        )

    def test_redelivery_of_the_same_capture_is_not_flagged_as_a_duplicate(self):
        payment, _old, _new = self._two_orders()
        body, signature = _signed_body(_payment_captured_payload(order_id="order_NEW", payment_id="pay_ONE"))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_a")
        # Same payment, delivered again under a different event id (e.g. payment.captured after order.paid).
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_b")

        self.assertFalse(
            PaymentEvent.objects.filter(
                payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH,
                description__contains="charged twice",
            ).exists()
        )


class SnapshotRaceTests(PaymentFixtureMixin, TestCase):
    def test_losing_the_snapshot_race_reads_the_winners_row_instead_of_erroring(self):
        booking = self._accepted_booking()
        stale = Booking.objects.get(pk=booking.pk)
        with self.assertRaises(ProjectPriceSnapshot.DoesNotExist):
            stale.price_snapshot  # caches "no snapshot" on this instance — what the losing request sees

        # The winning request commits its snapshot in the meantime.
        winner = ProjectPriceSnapshot.objects.create(booking=booking, agreed_price=Decimal("1234.00"), currency="INR")

        snapshot = PaymentCalculationService.get_or_create_snapshot(stale)
        self.assertEqual(snapshot.pk, winner.pk)
        self.assertEqual(ProjectPriceSnapshot.objects.filter(booking=booking).count(), 1)


class SummaryPayabilityTests(PaymentFixtureMixin, TestCase):
    """The summary tells the UI what's payable — the one definition of
    eligibility, so the frontend keeps no status lists of its own."""

    def _summary(self, booking):
        return PaymentCalculationService.get_project_summary(booking)

    def test_accepted_project_can_pay_advance_but_not_final(self):
        summary = self._summary(self._accepted_booking())
        self.assertTrue(summary["gateway_enabled"])
        self.assertTrue(summary["advance_can_pay"])
        self.assertIsNone(summary["advance_blocked_reason"])
        self.assertFalse(summary["final_can_pay"])
        self.assertIn("not yet eligible", summary["final_blocked_reason"])

    def test_summary_agrees_with_create_order_for_every_booking_status(self):
        """The property that actually matters: for every status, the
        summary's can_pay is exactly whether create_order would accept."""
        booking = self._accepted_booking()
        codes = (
            PaymentOrderService.ADVANCE_ELIGIBLE_STATUSES
            | PaymentOrderService.FINAL_ELIGIBLE_STATUSES
            | {"draft", "submitted", "awaiting_developer", "completed", "cancelled", "rejected"}
        )
        from apps.bookings.models import ProjectStatus

        for code in sorted(codes):
            Booking.objects.filter(pk=booking.pk).update(status=ProjectStatus.objects.get(code=code))
            fresh = Booking.objects.select_related("status").get(pk=booking.pk)
            summary = self._summary(fresh)
            self.assertEqual(
                summary["advance_can_pay"], PaymentOrderService.blocked_reason(fresh, ADVANCE) is None, code
            )
            # Final also requires the advance to be captured, which it isn't here.
            self.assertFalse(summary["final_can_pay"], code)

    def test_delivered_and_completed_projects_cannot_pay_advance(self):
        """The payment page used to offer an advance Pay button for
        these — create_order always refused it."""
        from apps.bookings.models import ProjectStatus

        booking = self._accepted_booking()
        for code in ("delivered", "completed"):
            Booking.objects.filter(pk=booking.pk).update(status=ProjectStatus.objects.get(code=code))
            fresh = Booking.objects.select_related("status").get(pk=booking.pk)
            self.assertFalse(self._summary(fresh)["advance_can_pay"], code)

    def test_disabled_gateway_is_reported_not_silently_offered(self):
        booking = self._accepted_booking()
        self.payment_config.is_enabled = False
        self.payment_config.save()
        summary = self._summary(booking)
        self.assertFalse(summary["gateway_enabled"])
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("not available", summary["advance_blocked_reason"])

    def test_captured_phase_cannot_be_paid_again(self):
        booking = self._accepted_booking()
        Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.CAPTURED,
        )
        summary = self._summary(booking)
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("already been completed", summary["advance_blocked_reason"])

    def test_currency_before_a_snapshot_exists_follows_the_configured_default(self):
        booking = self._accepted_booking()
        self.payment_config.default_currency = "USD"
        self.payment_config.save()
        summary = self._summary(booking)
        self.assertFalse(summary["has_snapshot"])
        self.assertEqual(summary["currency"], "USD")


class PricingCurrencyGuardTests(PaymentFixtureMixin, TestCase):
    """The snapshot is where a currency becomes a charge, so it is
    where an unsupported one must be stopped: a currency whose minor
    unit isn't 1/100 would be mis-scaled by money.to_paise."""

    def _set_currency_directly(self, code):
        # Bypasses the settings API (which would refuse it) the way a
        # Django-admin edit or a script could.
        PaymentConfiguration.objects.filter(pk=1).update(default_currency=code)
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_snapshot_is_created_in_the_configured_currency(self):
        self._set_currency_directly("USD")
        booking = self._accepted_booking()
        snapshot = PaymentCalculationService.get_or_create_snapshot(booking)
        self.assertEqual(snapshot.currency, "USD")

    def test_unsupported_currency_never_becomes_a_snapshot_or_an_order(self):
        self._set_currency_directly("JPY")
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        with patch("apps.payments.services.RazorpayClientFactory.get_client", return_value=client):
            with self.assertRaises(ValidationError):
                PaymentOrderService.create_order(booking, phase=Payment.Phase.ADVANCE_PAYMENT, customer=self.customer)
        client.order.create.assert_not_called()
        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())

    def test_summary_before_a_snapshot_uses_the_same_currency_a_snapshot_would(self):
        self._set_currency_directly("EUR")
        booking = self._accepted_booking()
        summary = PaymentCalculationService.get_project_summary(booking)
        self.assertEqual(summary["currency"], "EUR")
        self.assertEqual(PaymentCalculationService.get_or_create_snapshot(booking).currency, "EUR")

    def test_existing_snapshot_keeps_its_currency_when_the_setting_changes(self):
        booking = self._accepted_booking()
        PaymentCalculationService.get_or_create_snapshot(booking)
        self._set_currency_directly("USD")
        booking.refresh_from_db()
        summary = PaymentCalculationService.get_project_summary(booking)
        self.assertEqual(summary["currency"], "INR")