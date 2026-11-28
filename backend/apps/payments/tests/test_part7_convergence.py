# File Path: backend/apps/payments/tests/test_part7_convergence.py
"""
Part 7 — webhook, frontend verification and status refresh converge on one
state, and no event is ever processed twice.

A payment can reach the backend three ways (the browser's verification call,
Razorpay's webhook, the customer's status refresh), in any order, any number
of times, sometimes at the same instant. They all validate what is specific
to their channel and then hand a validated observation to the one settlement
path. These tests drive every ordering and every repeat and assert the same
end state: one transaction, one capture on the ledger, one project
completion.
"""

import itertools
import json
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.bookings.models import BookingTimeline, NotificationEvent
from apps.payments.models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction, WebhookEvent
from apps.payments.services import (
    SOURCE_WEBHOOK,
    PaymentCalculationService,
    PaymentSettlementService,
    WebhookService,
)

from .part7_support import ADVANCE, FINAL, Part7Mixin, sign, signed_webhook

EV = PaymentEvent.EventType
CHANNELS = ("verify", "webhook", "refresh")


class WebhookRetryTests(Part7Mixin, TestCase):
    def test_a_redelivered_event_is_acknowledged_and_changes_nothing(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        first = self.webhook("payment.captured", order, payment_id, event_id="evt_same_delivery")
        events_after_first = self.event_types(self.payment_of(booking, ADVANCE))
        second = self.webhook("payment.captured", order, payment_id, event_id="evt_same_delivery")

        self.assertEqual(first.pk, second.pk)
        self.assertTrue(second.processed)
        self.assertEqual(WebhookEvent.objects.filter(razorpay_event_id="evt_same_delivery").count(), 1)
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(self.event_types(payment), events_after_first, "nothing new on the payment's own ledger")
        self.assertEqual(self.count_events(payment, EV.CAPTURED), 1)
        duplicates = PaymentEvent.objects.filter(event_type=EV.WEBHOOK_DUPLICATE)
        self.assertEqual(duplicates.count(), 1)
        self.assertEqual(duplicates.get().metadata, {"razorpay_event_id": "evt_same_delivery"})

    def test_a_flood_of_redeliveries_is_still_one_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        for _ in range(6):
            self.webhook("payment.captured", order, payment_id, event_id="evt_retried_six_times")

        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(self.count_events(self.payment_of(booking, ADVANCE), EV.CAPTURED), 1)
        self.assertEqual(PaymentEvent.objects.filter(event_type=EV.WEBHOOK_DUPLICATE).count(), 5)
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), 500)

    def test_a_forged_replay_of_a_known_event_id_writes_nothing_to_the_ledger(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.webhook("payment.captured", order, payment_id, event_id="evt_known")
        ledger_size = PaymentEvent.objects.count()
        body, _signature = signed_webhook(
            "payment.captured", order_id=order.razorpay_order_id, payment_id=payment_id, amount=50000
        )

        replayed = WebhookService.process_webhook(raw_body=body, signature="0" * 64, event_id="evt_known")

        self.assertTrue(replayed.processed)
        self.assertEqual(PaymentEvent.objects.count(), ledger_size, "a stranger replaying an id leaves no trace")

    def test_a_delivery_that_failed_is_retried_and_its_effects_land_exactly_once(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        with patch(
            "apps.payments.services.PaymentSettlementService.record_payment", side_effect=RuntimeError("database went away")
        ), self.assertRaises(RuntimeError):
            self.webhook("payment.captured", order, payment_id, event_id="evt_flaky")

        event = WebhookEvent.objects.get(razorpay_event_id="evt_flaky")
        self.assertFalse(event.processed)
        self.assertIn("database went away", event.error_message)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)
        self.assertEqual(
            self.count_events(self.payment_of(booking, ADVANCE), EV.WEBHOOK_RECEIVED), 0,
            "the handler's own ledger row rolls back with the failed processing",
        )

        self.webhook("payment.captured", order, payment_id, event_id="evt_flaky")  # Razorpay retries

        event.refresh_from_db()
        self.assertTrue(event.processed)
        self.assertEqual(event.error_message, "")
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(self.count_events(payment, EV.CAPTURED), 1)
        self.assertEqual(self.count_events(payment, EV.WEBHOOK_RECEIVED), 1)
        self.assertEqual(WebhookEvent.objects.filter(razorpay_event_id="evt_flaky").count(), 1)


class WebhookAuthenticityTests(Part7Mixin, TestCase):
    def _delivery(self, order, payment_id, *, amount=50000):
        return signed_webhook(
            "payment.captured", order_id=order.razorpay_order_id, payment_id=payment_id, amount=amount
        )

    def test_a_forged_signature_is_refused_and_nothing_from_the_body_is_stored_or_trusted(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        body, _ = self._delivery(order, self.checkout(order))

        with self.assertRaises(ValidationError):
            WebhookService.process_webhook(raw_body=body, signature="0" * 64, event_id="evt_forged")

        stored = WebhookEvent.objects.get(razorpay_event_id="evt_forged")
        self.assertFalse(stored.signature_verified)
        self.assertEqual(stored.event_type, "unverified")
        self.assertEqual(stored.payload, {}, "an unverified body is not kept")
        self.assertFalse(self.payment_of(booking, ADVANCE).is_settled)
        self.assertTrue(PaymentEvent.objects.filter(event_type=EV.WEBHOOK_VERIFICATION_FAILED).exists())

    def test_a_body_changed_after_signing_is_refused(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        body, signature = self._delivery(order, payment_id, amount=50000)
        tampered = body.replace("50000", "1")

        with self.assertRaises(ValidationError):
            WebhookService.process_webhook(raw_body=tampered, signature=signature, event_id="evt_tampered")

        self.assertFalse(self.payment_of(booking, ADVANCE).is_settled)

    def test_a_non_ascii_signature_header_is_refused_not_a_server_error(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        body, _ = self._delivery(order, self.checkout(order))
        with self.assertRaises(ValidationError):
            WebhookService.process_webhook(raw_body=body, signature="sïgnature", event_id="evt_unicode")

    def test_with_no_webhook_secret_configured_every_delivery_is_refused(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        body, signature = self._delivery(order, self.checkout(order))

        with patch(
            "apps.payments.services.RazorpayClientFactory.get_config", return_value=MagicMock(razorpay_webhook_secret="")
        ), self.assertRaises(ValidationError) as ctx:
            WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_no_secret")

        self.assertIn("not configured", str(ctx.exception))
        self.assertFalse(WebhookEvent.objects.filter(razorpay_event_id="evt_no_secret").exists())

    def test_a_missing_or_oversized_event_id_is_refused_before_anything_is_stored(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        body, signature = self._delivery(order, self.checkout(order))
        for event_id in ("", "e" * 500):
            with self.subTest(length=len(event_id)), self.assertRaises(ValidationError):
                WebhookService.process_webhook(raw_body=body, signature=signature, event_id=event_id)
        self.assertFalse(WebhookEvent.objects.exists())

    def test_an_event_type_the_app_does_not_act_on_is_acknowledged_and_noted(self):
        body = json.dumps({"event": "subscription.charged", "payload": {}})

        event = WebhookService.process_webhook(raw_body=body, signature=sign(body), event_id="evt_unhandled")

        self.assertTrue(event.processed)
        noted = PaymentEvent.objects.get(event_type=EV.WEBHOOK_RECEIVED)
        self.assertIn("unhandled webhook event type: subscription.charged", noted.description)

    def test_a_verified_body_that_is_not_json_is_acknowledged_as_unknown(self):
        body = "this is not json"
        event = WebhookService.process_webhook(raw_body=body, signature=sign(body), event_id="evt_not_json")
        self.assertTrue(event.processed)
        self.assertEqual(event.event_type, "unknown")


class ConvergenceTests(Part7Mixin, TestCase):
    def _apply(self, channel, booking, order, payment_id):
        if channel == "verify":
            return self.verify(order, payment_id)
        if channel == "webhook":
            return self.webhook("payment.captured", order, payment_id)
        return self.refresh(booking)

    def test_a_webhook_arriving_before_the_browser_verification_settles_once(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        self.webhook("payment.captured", order, payment_id)
        returned = self.verify(order, payment_id)  # the browser reports success afterwards

        self.assertEqual(returned.status, Payment.Status.CAPTURED, "the late verification gets a success, not an error")
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(self.count_events(payment, EV.CAPTURED), 1)
        self.assertEqual(self.count_events(payment, EV.VERIFIED), 1)
        self.assertFalse(payment.needs_review)
        self.assertEqual(
            self.event_types(payment),
            [
                EV.ORDER_CREATED, EV.WEBHOOK_RECEIVED, EV.PAYMENT_ATTEMPTED, EV.CAPTURED,
                EV.VERIFICATION_ATTEMPTED, EV.SIGNATURE_VERIFIED, EV.VERIFIED,
            ],
        )

    def test_a_browser_verification_arriving_before_the_webhook_settles_once(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        self.verify(order, payment_id)
        self.webhook("payment.captured", order, payment_id)  # Razorpay's webhook, later

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(self.count_events(payment, EV.CAPTURED), 1)
        self.assertEqual(self.count_events(payment, EV.WEBHOOK_RECEIVED), 1)
        self.assertFalse(payment.needs_review)

    def test_every_ordering_of_the_three_channels_settles_an_advance_the_same_way(self):
        for ordering in itertools.permutations(CHANNELS):
            with self.subTest(ordering=ordering):
                booking = self._accepted_booking()
                order = self.create_order(booking, ADVANCE)
                payment_id = self.checkout(order)

                for channel in ordering:
                    self._apply(channel, booking, order, payment_id)

                payment = self.payment_of(booking, ADVANCE)
                order.refresh_from_db()
                self.assertEqual(payment.status, Payment.Status.CAPTURED)
                self.assertEqual(order.status, PaymentOrder.Status.PAID)
                self.assertEqual(PaymentTransaction.objects.filter(payment_order=order).count(), 1)
                self.assertEqual(self.count_events(payment, EV.CAPTURED), 1)
                self.assertFalse(payment.needs_review)
                self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), 500)
                self.assertEqual(PaymentCalculationService.overpaid_amount(booking), 0)

    def test_every_ordering_of_the_three_channels_completes_a_delivered_project_exactly_once(self):
        for ordering in itertools.permutations(CHANNELS):
            with self.subTest(ordering=ordering):
                booking = self.booking_delivered_final_due()
                order = self.create_order(booking, FINAL)
                payment_id = self.checkout(order)

                for channel in ordering:
                    self._apply(channel, booking, order, payment_id)

                self.assertEqual(self.fresh(booking).status.code, "completed")
                self.assertEqual(
                    BookingTimeline.objects.filter(
                        booking=booking, event_type=BookingTimeline.EventType.PROJECT_COMPLETED
                    ).count(),
                    1,
                )
                self.assertEqual(
                    NotificationEvent.objects.filter(
                        booking=booking, event_type=NotificationEvent.EventType.PROJECT_COMPLETED
                    ).count(),
                    2,
                    "one for the customer, one for the developer",
                )
                self.assertEqual(self.count_events(self.payment_of(booking, FINAL), EV.CAPTURED), 1)

    def test_a_late_authorization_never_downgrades_a_capture(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="authorized")

        self.webhook("payment.authorized", order, payment_id)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.AUTHORIZED)
        self.gateway.set_status(payment_id, "captured")
        self.webhook("payment.captured", order, payment_id)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

        self.webhook("payment.authorized", order, payment_id)  # a delayed, out-of-order delivery

        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.get().status, PaymentTransaction.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.count(), 1)

    def test_a_late_failure_never_downgrades_a_capture(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.webhook("payment.captured", order, payment_id)

        self.webhook(
            "payment.failed", order, payment_id, error_code="GATEWAY_ERROR", error_description="a stale failure"
        )

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.get().status, PaymentTransaction.Status.CAPTURED)

    def test_the_gateway_being_down_does_not_stop_a_webhook_from_settling(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.gateway.outage = True  # webhooks come to us; they need nothing from Razorpay's API

        self.webhook("payment.captured", order, payment_id)

        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_two_payments_settling_two_projects_do_not_interfere(self):
        first = self._accepted_booking()
        second = self._accepted_booking(customer=self.other_customer)
        first_order = self.create_order(first, ADVANCE)
        second_order = self.create_order(second, ADVANCE)
        first_payment_id = self.checkout(first_order)
        second_payment_id = self.checkout(second_order)

        self.webhook("payment.captured", second_order, second_payment_id)
        self.verify(first_order, first_payment_id)

        self.assertEqual(self.payment_of(first, ADVANCE).status, Payment.Status.CAPTURED)
        self.assertEqual(self.payment_of(second, ADVANCE).status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.count(), 2)
        self.assertEqual(
            PaymentTransaction.objects.get(razorpay_payment_id=first_payment_id).payment_order_id, first_order.id
        )


class SettlementContractTests(Part7Mixin, TestCase):
    """What PaymentSettlementService tells its callers — the three
    channels act on `settled` and `changed`, so the answer has to be right
    even when the observation changes nothing."""

    def _paid_advance(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.verify(order, payment_id)
        return booking, order, payment_id

    def test_a_failure_reported_for_a_paid_payment_is_kept_as_an_attempt_and_changes_nothing(self):
        booking, order, _paid_id = self._paid_advance()
        payment = self.payment_of(booking, ADVANCE)
        ledger_before = self.count_events(payment, EV.PAYMENT_ATTEMPTED)

        result = PaymentSettlementService.record_failure(
            order.id, razorpay_payment_id="pay_an_earlier_declined_attempt",
            entity={"error_code": "GATEWAY_ERROR", "error_description": "A declined earlier attempt."},
            source=SOURCE_WEBHOOK,
        )

        self.assertTrue(result.settled, "the payment is paid, and the caller is told so")
        self.assertFalse(result.changed)
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.failure_reason, "")
        self.assertEqual(self.count_events(payment, EV.FAILED), 0)
        # The attempt itself is on record — as an attempt — and nowhere else.
        self.assertEqual(self.count_events(payment, EV.PAYMENT_ATTEMPTED), ledger_before + 1)
        self.assertEqual(
            PaymentTransaction.objects.get(razorpay_payment_id="pay_an_earlier_declined_attempt").status,
            PaymentTransaction.Status.FAILED,
        )

    def test_recording_the_same_capture_again_reports_settled_and_changes_nothing(self):
        booking, order, payment_id = self._paid_advance()
        fields = {"method": "upi"}

        again = PaymentSettlementService.record_payment(
            order.id, razorpay_payment_id=payment_id, razorpay_status="captured", safe_fields=fields,
            source=SOURCE_WEBHOOK,
        )

        self.assertTrue(again.settled)
        self.assertFalse(again.changed)
        self.assertFalse(again.duplicate_capture)
        self.assertFalse(again.invalid_transition)
        self.assertEqual(self.count_events(self.payment_of(booking, ADVANCE), EV.CAPTURED), 1)

    def test_a_pending_observation_cannot_move_a_paid_payment_back(self):
        booking, order, payment_id = self._paid_advance()

        moved = PaymentSettlementService.record_pending(order.id, razorpay_payment_id=payment_id, source=SOURCE_WEBHOOK)

        self.assertFalse(moved)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)
