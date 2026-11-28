# File Path: backend/apps/payments/tests/test_part7_refresh.py
"""
Part 7 — pending-payment support and the secure status refresh, including a
browser refresh in the middle of a payment and a network interruption.

The refresh is the customer's way back when a tab was closed, a connection
dropped or a webhook is running late. It asks Razorpay what happened (the
browser supplies nothing but "look again") and records the answer through the
same settlement path as a webhook, so it can run any number of times.
"""

import inspect
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.payments import lifecycle
from apps.payments.models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction
from apps.payments.services import (
    CUSTOMER_ORDER_FAILURE,
    PaymentCalculationService,
    PaymentRefreshService,
)

from .part7_support import ADVANCE, FINAL, Part7Mixin

EV = PaymentEvent.EventType


class RefreshServiceTests(Part7Mixin, TestCase):
    def test_there_is_nothing_to_check_when_no_payment_has_been_started(self):
        booking = self._accepted_booking()

        result = self.refresh(booking)

        self.assertEqual(result, {"status": "nothing_to_check", "refreshed": False})
        self.gateway.client.order.payments.assert_not_called()

    def test_there_is_nothing_to_check_when_everything_is_already_paid(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        self.gateway.client.order.payments.reset_mock()

        self.assertEqual(self.refresh(booking), {"status": "nothing_to_check", "refreshed": False})
        self.gateway.client.order.payments.assert_not_called()

    def test_a_capture_the_webhook_never_delivered_is_found_by_the_refresh(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)  # paid at Razorpay; the browser closed and no webhook arrived

        result = self.refresh(booking)

        self.assertEqual(result, {"status": "updated", "refreshed": True})
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertTrue(PaymentCalculationService.is_work_eligible(booking))

    def test_a_refresh_that_finds_nothing_new_says_so(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)

        result = self.refresh(booking)

        self.assertEqual(result, {"status": "unchanged", "refreshed": True})
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)

    def test_an_attempt_that_has_only_started_becomes_pending(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order, status="created")

        result = self.refresh(booking)

        self.assertEqual(result, {"status": "updated", "refreshed": True})
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(payment.display_state, lifecycle.PROCESSING)

    def test_an_authorized_attempt_becomes_verification_pending_and_then_paid(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="authorized")

        self.refresh(booking)
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.AUTHORIZED)
        self.assertEqual(payment.display_state, lifecycle.VERIFICATION_PENDING)

        self.gateway.set_status(payment_id, "captured")
        self.refresh(booking)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_a_failed_attempt_is_recorded_as_a_failure_with_razorpays_reason(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(
            order, status="failed", error_code="BAD_REQUEST_ERROR", error_description="The card has expired."
        )

        result = self.refresh(booking)

        self.assertEqual(result, {"status": "updated", "refreshed": True})
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(payment.failure_reason, "The card has expired.")

    def test_a_refresh_can_be_repeated_without_changing_anything_further(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)

        results = [self.refresh(booking)["status"] for _ in range(4)]

        self.assertEqual(results, ["updated", "nothing_to_check", "nothing_to_check", "nothing_to_check"])
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(self.count_events(self.payment_of(booking, ADVANCE), EV.CAPTURED), 1)

    def test_a_payment_made_in_an_old_checkout_window_after_a_retry_is_still_found(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        self.webhook(
            "payment.failed", first, self.checkout(first, status="failed"),
            error_code="BAD_REQUEST_ERROR", error_description="declined",
        )
        self.create_order(booking, ADVANCE)  # the retry; the first order is retired
        self.checkout(first)  # but the customer pays from the old window

        self.refresh(booking)

        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_only_the_five_newest_orders_of_a_payment_are_asked_about(self):
        booking = self._accepted_booking()
        for attempt in range(6):
            order = self.create_order(booking, ADVANCE)
            self.webhook(
                "payment.failed", order, self.checkout(order, status="failed"),
                error_code="BAD_REQUEST_ERROR", error_description=f"declined {attempt}",
            )
        self.assertEqual(PaymentOrder.objects.filter(payment__booking=booking).count(), 6)
        self.gateway.client.order.payments.reset_mock()

        self.refresh(booking)

        self.assertEqual(self.gateway.client.order.payments.call_count, PaymentRefreshService.MAX_ORDERS_CHECKED)

    def test_the_final_payment_can_be_refreshed_to_completion(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        self.checkout(order)

        self.refresh(booking)

        self.assertEqual(self.fresh(booking).status.code, "completed")

    def test_a_refresh_takes_nothing_from_the_browser(self):
        """The signature has no field for a status, an amount or a payment id."""
        self.assertEqual(set(inspect.signature(PaymentRefreshService.refresh).parameters), {"booking", "customer"})

    def test_a_payment_of_the_wrong_amount_found_by_a_refresh_is_flagged_not_settled(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order, amount=1)

        result = self.refresh(booking)

        self.assertEqual(result["status"], "unchanged")
        payment = self.payment_of(booking, ADVANCE)
        self.assertFalse(payment.is_settled)
        self.assertTrue(payment.needs_review)

    def test_a_refresh_by_the_customer_is_recorded_against_the_customer(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)

        self.refresh(booking)

        captured = PaymentEvent.objects.get(event_type=EV.CAPTURED)
        self.assertEqual(captured.actor_id, self.customer.id)


class BrowserRefreshDuringPaymentTests(Part7Mixin, TestCase):
    def test_looking_at_the_project_twice_creates_nothing(self):
        booking = self._accepted_booking()
        for _ in range(2):
            PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.gateway.orders, {})

    def test_reloading_the_page_while_an_order_is_open_reuses_it(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        again_after_reload = self.create_order(booking, ADVANCE)
        self.assertEqual(first.razorpay_order_id, again_after_reload.razorpay_order_id)
        self.assertEqual(len(self.gateway.orders), 1)

    def test_reporting_the_same_success_three_times_is_one_payment_and_one_completion(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order)

        for _ in range(3):
            returned = self.verify(order, payment_id)
            self.assertEqual(returned.status, Payment.Status.CAPTURED)

        self.assertEqual(PaymentTransaction.objects.filter(payment_order=order).count(), 1)
        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertFalse(self.payment_of(booking, FINAL).needs_review)

    def test_reloading_in_the_middle_of_processing_and_checking_again_completes_the_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="created")
        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)  # the page was told "still processing"

        self.gateway.set_status(payment_id, "captured")  # the customer reloads a minute later
        result = self.refresh(booking)

        self.assertEqual(result["status"], "updated")
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)


class NetworkInterruptionTests(Part7Mixin, TestCase):
    def test_an_outage_during_verification_does_not_fail_the_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.gateway.outage = True

        with self.assertRaises(ValidationError) as ctx:
            self.verify(order, payment_id)

        self.assertIn("Could not confirm", str(ctx.exception))
        self.assertNotIn("simulated", str(ctx.exception), "no gateway internals reach the customer")
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED, "an outage is not a failed payment")
        self.assertEqual(payment.failure_reason, "")
        self.assertFalse(payment.needs_review)
        attempt = payment.events.filter(event_type=EV.VERIFICATION_ATTEMPTED).latest("id")
        self.assertIn("error", attempt.metadata)

        self.gateway.outage = False  # the connection comes back; the browser reports success again
        self.assertEqual(self.verify(order, payment_id).status, Payment.Status.CAPTURED)

    def test_an_outage_during_a_refresh_changes_nothing_and_says_so(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)
        self.gateway.outage = True

        result = self.refresh(booking)

        self.assertEqual(result, {"status": "unavailable", "refreshed": False})
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)
        self.assertFalse(payment.needs_review)

        self.gateway.outage = False
        self.assertEqual(self.refresh(booking)["status"], "updated")
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_an_outage_while_creating_an_order_releases_the_claim_so_the_customer_can_retry(self):
        booking = self._accepted_booking()
        self.gateway.outage = True

        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)

        self.assertIn("Could not create a payment order right now", str(ctx.exception))
        self.assertNotIn("simulated", str(ctx.exception))
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(payment.failure_reason, CUSTOMER_ORDER_FAILURE, "a fixed sentence, not the exception text")
        self.assertFalse(PaymentOrder.objects.exists())

        self.gateway.outage = False
        order = self.create_order(booking, ADVANCE)
        self.assertEqual(PaymentOrder.objects.filter(payment=payment).count(), 1)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)
        self.verify(order, self.checkout(order))
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_with_the_gateway_switched_off_a_refresh_is_unavailable_and_an_order_is_refused(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)

        with self.gateway_switched_off():
            self.assertEqual(self.refresh(booking), {"status": "unavailable", "refreshed": False})
            with self.assertRaises(ValidationError) as ctx:
                self.create_order(booking, ADVANCE)
        self.assertIn("not currently enabled", str(ctx.exception))
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)

    def test_an_unavailable_gateway_still_lets_the_project_catch_up_on_a_settled_payment(self):
        """The healing pass runs whether or not Razorpay could be reached: a
        payment that settled while the process died before finishing the
        project is finished on the customer's next visit."""
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order)
        with patch("apps.payments.services.PaymentFinalizationService.after_payment_change"):
            self.verify(order, payment_id)  # settles; the process "dies" before the project is finished
        self.assertEqual(self.payment_of(booking, FINAL).status, Payment.Status.CAPTURED)
        self.assertEqual(self.fresh(booking).status.code, "delivered")
        self.gateway.outage = True

        result = self.refresh(booking)

        self.assertEqual(result["refreshed"], False)
        self.assertEqual(self.fresh(booking).status.code, "completed")
