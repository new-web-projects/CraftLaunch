# File Path: backend/apps/payments/tests/test_part7_workflow.py
"""
Part 7 — the 50/50 payment workflow, end to end: when the advance and the
final payment are due, what a verified, failed or pending payment of each
does, and when a project is completed.

Each scenario is driven the way it happens in production: Razorpay's side is
the fake gateway in part7_support (what the customer did at checkout), and
the backend learns of it through the real services — the checkout
verification, the signed webhook and the customer's status refresh — never
by writing a Payment's status directly.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from apps.bookings.models import BookingTimeline, NotificationEvent, ProjectDelivery
from apps.bookings.services import DeliveryService
from apps.payments import lifecycle
from apps.payments.models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction
from apps.payments.services import (
    CUSTOMER_VERIFICATION_FAILURE,
    PaymentCalculationService,
    PaymentFinalizationService,
    ProjectCompletionService,
    ReconciliationService,
)

from .part7_support import ADVANCE, FINAL, Part7Mixin

EV = PaymentEvent.EventType
CHANNELS = ("verify", "webhook", "refresh")


def summary_for(booking, viewer):
    return PaymentCalculationService.get_project_summary(booking, viewer=viewer)


# ---------------------------------------------------------------------------
# Advance
# ---------------------------------------------------------------------------


class AdvanceEligibilityTests(Part7Mixin, TestCase):
    def test_a_draft_project_cannot_be_paid(self):
        booking = self._draft_booking()
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("not yet eligible", str(ctx.exception))
        self.assertFalse(Payment.objects.filter(booking=booking).exists())
        self.assertEqual(self.gateway.orders, {}, "Razorpay must not be asked for an order that can't be paid")

    def test_a_draft_project_shows_the_advance_as_not_due(self):
        booking = self._draft_booking()
        summary = summary_for(booking, self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.NOT_DUE)
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("not yet eligible", summary["advance_blocked_reason"])

    def test_an_accepted_project_can_be_paid(self):
        booking = self._accepted_booking()
        summary = summary_for(booking, self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.DUE)
        self.assertTrue(summary["advance_can_pay"])
        self.assertIsNone(summary["advance_blocked_reason"])
        self.assertEqual(summary["final_state"], lifecycle.NOT_DUE)
        self.assertEqual(summary["project_payment_status"], lifecycle.ADVANCE_PENDING)
        self.assertFalse(summary["work_eligible"])

        order = self.create_order(booking, ADVANCE)
        self.assertEqual(order.amount, Decimal("500.00"))

    def test_work_cannot_start_until_the_advance_is_verified_paid(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError) as ctx:
            self.start_work(booking)
        self.assertIn("advance payment must be completed", str(ctx.exception))
        self.assertEqual(self.fresh(booking).status.code, "accepted")

    def test_an_order_that_exists_but_is_unpaid_does_not_make_the_project_eligible(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)
        self.assertFalse(summary_for(self.fresh(booking), self.customer)["work_eligible"])
        with self.assertRaises(ValidationError):
            self.start_work(self.fresh(booking))

    def test_an_authorized_but_uncaptured_advance_does_not_make_the_project_eligible(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.verify(order, self.checkout(order, status="authorized"))
        self.assertFalse(summary_for(self.fresh(booking), self.customer)["work_eligible"])
        with self.assertRaises(ValidationError):
            self.start_work(self.fresh(booking))

    def test_a_verified_advance_makes_the_project_eligible_and_work_can_start(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        self.assertTrue(summary_for(self.fresh(booking), self.customer)["work_eligible"])
        booking = self.start_work(self.fresh(booking))
        self.assertEqual(booking.status.code, "in_progress")

    def test_with_payments_switched_off_nothing_gates_work(self):
        self.set_payments_enabled(False)
        booking = self._accepted_booking()
        self.assertTrue(PaymentCalculationService.is_work_eligible(booking))
        self.assertEqual(self.start_work(booking).status.code, "in_progress")


class AdvanceSuccessTests(Part7Mixin, TestCase):
    def test_each_channel_settles_the_advance_the_same_way(self):
        for via in CHANNELS:
            with self.subTest(via=via):
                booking = self._accepted_booking()
                payment = self.pay_advance(booking, via=via)

                self.assertEqual(payment.status, Payment.Status.CAPTURED)
                self.assertTrue(payment.is_settled)
                self.assertIsNotNone(payment.captured_at)
                order = payment.orders.get()
                self.assertEqual(order.status, PaymentOrder.Status.PAID)
                txn = PaymentTransaction.objects.get(payment_order=order)
                self.assertEqual(txn.status, PaymentTransaction.Status.CAPTURED)
                self.assertIsNotNone(txn.verified_at)
                self.assertIsNotNone(txn.captured_at)

                summary = summary_for(self.fresh(booking), self.customer)
                self.assertEqual(summary["amount_paid"], Decimal("500.00"))
                self.assertEqual(summary["amount_due"], Decimal("500.00"))
                self.assertEqual(summary["percent_paid"], 50)
                self.assertEqual(summary["advance_state"], lifecycle.PAID)
                self.assertEqual(summary["project_payment_status"], lifecycle.ADVANCE_PAID)
                self.assertTrue(summary["work_eligible"])
                self.assertFalse(summary["is_fully_paid"])

    def test_the_ledger_records_a_verified_advance_in_order(self):
        booking = self._accepted_booking()
        payment = self.pay_advance(booking)
        self.assertEqual(
            self.event_types(payment),
            [
                EV.ORDER_CREATED, EV.VERIFICATION_ATTEMPTED, EV.SIGNATURE_VERIFIED,
                EV.PAYMENT_ATTEMPTED, EV.CAPTURED, EV.VERIFIED,
            ],
        )

    def test_the_ledger_records_an_advance_settled_by_webhook(self):
        booking = self._accepted_booking()
        payment = self.pay_advance(booking, via="webhook")
        self.assertEqual(
            self.event_types(payment), [EV.ORDER_CREATED, EV.WEBHOOK_RECEIVED, EV.PAYMENT_ATTEMPTED, EV.CAPTURED]
        )

    def test_the_razorpay_order_is_created_from_the_backends_own_figures(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        gateway_order = self.gateway.orders[order.razorpay_order_id]
        self.assertEqual(gateway_order["amount"], 50000)
        self.assertEqual(gateway_order["currency"], "INR")
        self.assertTrue(gateway_order["receipt"].startswith("adv_"))
        self.assertEqual(gateway_order["notes"]["booking_id"], str(booking.id))
        self.assertEqual(gateway_order["notes"]["phase"], ADVANCE)
        self.assertEqual(order.amount_paise, 50000)

    def test_the_advance_does_not_make_the_final_payment_due_while_work_is_still_to_do(self):
        booking = self._accepted_booking()
        payment = self.pay_advance(booking)
        self.assertEqual(self.count_events(payment, EV.FINAL_PAYMENT_ELIGIBLE), 0)
        self.assertEqual(summary_for(self.fresh(booking), self.customer)["final_state"], lifecycle.NOT_DUE)


class AdvanceFailureTests(Part7Mixin, TestCase):
    DECLINED = {"error_code": "BAD_REQUEST_ERROR", "error_description": "Your payment was declined by the bank."}

    def _failed_advance(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="failed", **self.DECLINED)
        self.webhook("payment.failed", order, payment_id, **self.DECLINED)
        return booking, order, payment_id

    def test_a_declined_payment_is_recorded_and_the_customer_may_try_again(self):
        booking, _order, payment_id = self._failed_advance()

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(payment.failure_code, "BAD_REQUEST_ERROR")
        self.assertEqual(payment.failure_reason, "Your payment was declined by the bank.")
        attempt = PaymentTransaction.objects.get(razorpay_payment_id=payment_id)
        self.assertEqual(attempt.status, PaymentTransaction.Status.FAILED)
        self.assertIsNone(attempt.verified_at)
        self.assertIn(EV.FAILED, self.event_types(payment))

        summary = summary_for(self.fresh(booking), self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.FAILED)
        self.assertTrue(summary["advance_can_pay"])
        self.assertFalse(summary["work_eligible"])
        self.assertEqual(summary["amount_paid"], Decimal("0.00"))

    def test_a_retry_replaces_the_old_order_and_can_succeed_without_deleting_any_history(self):
        booking, first_order, _failed_id = self._failed_advance()
        second_order = self.create_order(booking, ADVANCE)

        self.assertNotEqual(first_order.id, second_order.id)
        first_order.refresh_from_db()
        self.assertEqual(first_order.status, PaymentOrder.Status.CANCELLED)
        live = PaymentOrder.objects.filter(payment__booking=booking, status__in=PaymentOrder.ACTIVE_STATUSES)
        self.assertEqual(list(live), [second_order], "exactly one active order")

        self.verify(second_order, self.checkout(second_order))

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.failure_code, "")
        self.assertEqual(payment.failure_reason, "", "a paid payment must not carry the explanation of an earlier failure")
        self.assertEqual(PaymentOrder.objects.filter(payment=payment).count(), 2)
        self.assertEqual(PaymentTransaction.objects.filter(payment_order__payment=payment).count(), 2)
        self.assertIn(EV.FAILED, self.event_types(payment), "the failure stays in the ledger")

    def test_a_late_failure_cannot_unpay_a_captured_advance(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.verify(order, self.checkout(order))

        self.webhook("payment.failed", order, "pay_P7_an_earlier_attempt", **self.DECLINED)

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.failure_reason, "")
        self.assertTrue(
            PaymentTransaction.objects.filter(
                razorpay_payment_id="pay_P7_an_earlier_attempt", status=PaymentTransaction.Status.FAILED
            ).exists(),
            "the failed attempt is still recorded",
        )

    def test_a_late_failure_for_a_superseded_order_does_not_fail_the_live_retry(self):
        booking, first_order, _failed_id = self._failed_advance()
        second_order = self.create_order(booking, ADVANCE)

        # The customer's old checkout window reports another failed attempt.
        self.webhook("payment.failed", first_order, "pay_P7_second_try_on_old_order", **self.DECLINED)

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED, "the retry is still in flight")
        second_order.refresh_from_db()
        self.assertEqual(second_order.status, PaymentOrder.Status.CREATED)

    def test_a_forged_signature_is_a_failed_verification_and_the_customer_may_retry(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.gateway.signature_valid = False

        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertEqual(payment.failure_reason, CUSTOMER_VERIFICATION_FAILURE)
        self.assertIn(EV.SIGNATURE_FAILED, self.event_types(payment))
        self.assertIn(EV.VERIFICATION_FAILED, self.event_types(payment))
        self.assertFalse(PaymentTransaction.objects.exists(), "nothing is recorded as a payment")
        self.gateway.client.payment.fetch.assert_not_called()
        summary = summary_for(self.fresh(booking), self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.FAILED)
        self.assertTrue(summary["advance_can_pay"])

        self.gateway.signature_valid = True
        retry = self.create_order(booking, ADVANCE)
        self.verify(retry, self.checkout(retry))
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_a_payment_that_failed_verification_is_still_settled_when_razorpay_confirms_the_capture(self):
        """A verification failure is a statement about one check, not about
        the money: if Razorpay's own webhook then reports the capture (for the
        right order, amount and currency) the customer is paid, not stuck."""
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.gateway.signature_valid = False
        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)
        self.gateway.signature_valid = True

        self.webhook("payment.captured", order, payment_id)

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.failure_reason, "")


class AdvancePendingTests(Part7Mixin, TestCase):
    def test_a_payment_that_has_only_started_is_processing_not_failed(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="created")

        with self.assertRaises(ValidationError) as ctx:
            self.verify(order, payment_id)
        self.assertIn("still processing", str(ctx.exception))

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(payment.display_state, lifecycle.PROCESSING)
        self.assertFalse(payment.is_settled)
        self.assertEqual(payment.failure_reason, "")
        summary = summary_for(self.fresh(booking), self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.PROCESSING)
        self.assertFalse(summary["work_eligible"])
        self.assertFalse(PaymentTransaction.objects.exists(), "nothing has been paid, so nothing is recorded as a payment")

    def test_asking_to_pay_while_it_is_processing_hands_back_the_same_order(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        with self.assertRaises(ValidationError):
            self.verify(order, self.checkout(order, status="created"))

        again = self.create_order(booking, ADVANCE)

        self.assertEqual(again.id, order.id)
        self.assertEqual(len(self.gateway.orders), 1, "no second Razorpay order")

    def test_a_pending_payment_that_is_then_captured_is_settled(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="created")
        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)

        self.gateway.set_status(payment_id, "captured")
        self.webhook("payment.captured", order, payment_id)

        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_an_authorized_payment_is_verification_pending_and_blocks_a_second_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order, status="authorized")

        payment = self.verify(order, payment_id)  # authorized is not an error

        self.assertEqual(payment.status, Payment.Status.AUTHORIZED)
        self.assertEqual(payment.display_state, lifecycle.VERIFICATION_PENDING)
        self.assertEqual(payment.display_state_display, "Verification pending")
        self.assertFalse(payment.is_settled)
        summary = summary_for(self.fresh(booking), self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.VERIFICATION_PENDING)
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("being confirmed", summary["advance_blocked_reason"])
        self.assertFalse(summary["work_eligible"])
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("being confirmed", str(ctx.exception))
        self.assertEqual(len(self.gateway.orders), 1)

        self.gateway.set_status(payment_id, "captured")
        self.webhook("payment.captured", order, payment_id)

        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(self.start_work(self.fresh(booking)).status.code, "in_progress")


# ---------------------------------------------------------------------------
# Final
# ---------------------------------------------------------------------------


class FinalEligibilityTests(Part7Mixin, TestCase):
    def test_the_final_payment_is_not_due_while_the_work_is_in_progress(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        booking = self.start_work(self.fresh(booking))

        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, FINAL)
        self.assertIn("not yet eligible", str(ctx.exception))
        summary = summary_for(self.fresh(booking), self.customer)
        self.assertEqual(summary["final_state"], lifecycle.NOT_DUE)
        self.assertFalse(summary["final_can_pay"])
        self.assertEqual(summary["project_payment_status"], lifecycle.ADVANCE_PAID)

    def test_the_final_payment_needs_the_advance_first(self):
        # A project that reached delivery while payments were still switched
        # off, with no advance ever paid.
        self.set_payments_enabled(False)
        booking = self._accepted_booking()
        booking = self.make_ready(self.start_work(booking))
        self.set_payments_enabled(True)

        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, FINAL)
        self.assertIn("advance payment must be completed", str(ctx.exception))
        summary = summary_for(self.fresh(booking), self.customer)
        self.assertFalse(summary["final_can_pay"])
        self.assertIn("advance", summary["final_blocked_reason"])

    def test_the_final_payment_becomes_due_when_the_project_is_ready_for_delivery(self):
        booking = self.booking_ready_for_final()

        summary = summary_for(booking, self.customer)
        self.assertEqual(summary["final_state"], lifecycle.DUE)
        self.assertTrue(summary["final_can_pay"])
        self.assertEqual(summary["project_payment_status"], lifecycle.FINAL_PENDING)
        self.assertEqual(self.count_events(self.payment_of(booking, ADVANCE), EV.FINAL_PAYMENT_ELIGIBLE), 1)

    def test_the_final_payment_is_due_once_the_project_is_delivered(self):
        booking = self.booking_delivered_final_due()
        summary = summary_for(booking, self.customer)
        self.assertEqual(summary["final_state"], lifecycle.DUE)
        self.assertTrue(summary["final_can_pay"])
        self.assertEqual(self.create_order(booking, FINAL).amount, Decimal("500.00"))

    def test_eligibility_is_recorded_once_however_often_it_is_noticed(self):
        booking = self.booking_ready_for_final()
        booking = self.deliver(booking)  # delivery notices it again
        PaymentFinalizationService.mark_final_payment_eligible(booking)
        PaymentFinalizationService.mark_final_payment_eligible(booking)
        self.assertEqual(self.count_events(self.payment_of(booking, ADVANCE), EV.FINAL_PAYMENT_ELIGIBLE), 1)

    def test_eligibility_is_recorded_when_an_advance_is_paid_on_a_project_already_at_delivery(self):
        self.set_payments_enabled(False)
        booking = self._accepted_booking()
        booking = self.make_ready(self.start_work(booking))
        self.set_payments_enabled(True)

        self.pay_advance(booking)

        self.assertEqual(self.count_events(self.payment_of(booking, ADVANCE), EV.FINAL_PAYMENT_ELIGIBLE), 1)

    def test_nothing_is_written_to_the_payment_ledger_when_payments_are_off(self):
        self.set_payments_enabled(False)
        booking = self._accepted_booking()
        self.deliver(self.make_ready(self.start_work(booking)))
        self.assertFalse(PaymentEvent.objects.exists())

    def test_the_final_payment_is_not_offered_to_anyone_but_the_customer(self):
        booking = self.booking_ready_for_final()
        for viewer in (self.admin, self.other_customer, self.developer):
            with self.subTest(viewer=viewer.username):
                summary = summary_for(booking, viewer)
                self.assertFalse(summary["final_can_pay"])
                self.assertIn("customer who booked", summary["final_blocked_reason"])


class FinalSuccessTests(Part7Mixin, TestCase):
    def test_the_final_order_is_for_the_agreed_price_minus_what_was_verified_paid(self):
        booking = self.booking_ready_for_final()
        order = self.create_order(booking, FINAL)

        self.assertEqual(order.amount, Decimal("500.00"))
        self.assertEqual(order.amount_paise, 50000)
        gateway_order = self.gateway.orders[order.razorpay_order_id]
        self.assertEqual(gateway_order["amount"], 50000)
        self.assertTrue(gateway_order["receipt"].startswith("fin_"))
        self.assertEqual(self.payment_of(booking, FINAL).amount, Decimal("500.00"))

    def test_a_verified_final_payment_before_delivery_does_not_complete_the_project_yet(self):
        booking = self.booking_ready_for_final()

        payment = self.pay_final(booking)

        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        booking = self.fresh(booking)
        self.assertEqual(booking.status.code, "ready_for_delivery")
        summary = summary_for(booking, self.customer)
        self.assertTrue(summary["is_fully_paid"])
        self.assertEqual(summary["project_payment_status"], lifecycle.FULLY_PAID)
        self.assertEqual(summary["amount_due"], Decimal("0.00"))
        self.assertTrue(summary["completes_on_delivery"])
        self.assertEqual(self.count_events(payment, EV.PROJECT_PAYMENT_COMPLETED), 1)
        self.assertEqual(ProjectCompletionService.blocking_reason(booking), "The project has not been delivered.")

    def test_delivery_completes_a_project_whose_final_payment_was_already_verified(self):
        booking = self.booking_ready_for_final()
        self.pay_final(booking)

        booking = self.deliver(booking)

        self.assertEqual(booking.status.code, "completed")
        self.assertIsNotNone(ProjectDelivery.objects.get(booking=booking).accepted_at)

    def test_a_verified_final_payment_completes_a_delivered_project_by_each_channel(self):
        for via in CHANNELS:
            with self.subTest(via=via):
                booking = self.booking_delivered_final_due()
                self.assertEqual(booking.status.code, "delivered")

                payment = self.pay_final(booking, via=via)

                self.assertEqual(payment.status, Payment.Status.CAPTURED)
                self.assertEqual(self.fresh(booking).status.code, "completed")

    def test_the_final_payment_is_paid_in_full_or_not_at_all(self):
        booking = self.booking_delivered_final_due()
        payment = self.pay_final(booking)
        self.assertEqual(payment.amount, Decimal("500.00"))
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("1000.00"))
        self.assertEqual(PaymentCalculationService.remaining_balance(booking), Decimal("0.00"))


class FinalFailureAndPendingTests(Part7Mixin, TestCase):
    DECLINED = {"error_code": "BAD_REQUEST_ERROR", "error_description": "The card was declined."}

    def test_a_project_is_not_completed_by_a_failed_final_payment(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order, status="failed", **self.DECLINED)

        self.webhook("payment.failed", order, payment_id, **self.DECLINED)

        payment = self.payment_of(booking, FINAL)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        booking = self.fresh(booking)
        self.assertEqual(booking.status.code, "delivered")
        summary = summary_for(booking, self.customer)
        self.assertFalse(summary["is_fully_paid"])
        self.assertEqual(summary["final_state"], lifecycle.FAILED)
        self.assertTrue(summary["final_can_pay"], "the customer may try again")
        with self.assertRaises(ValidationError) as ctx:
            DeliveryService.accept_delivery(booking, customer=self.customer)
        self.assertIn("final payment must be completed", str(ctx.exception))

    def test_a_retry_after_a_failed_final_payment_completes_the_project(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        self.webhook("payment.failed", order, self.checkout(order, status="failed", **self.DECLINED), **self.DECLINED)

        retry = self.create_order(booking, FINAL)
        self.verify(retry, self.checkout(retry))

        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertEqual(self.payment_of(booking, FINAL).failure_reason, "")

    def test_a_final_payment_with_a_forged_signature_does_not_complete_the_project(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order)
        self.gateway.signature_valid = False

        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)

        self.assertEqual(self.payment_of(booking, FINAL).status, Payment.Status.VERIFICATION_FAILED)
        self.assertEqual(self.fresh(booking).status.code, "delivered")

    def test_an_authorized_but_uncaptured_final_payment_does_not_complete_the_project(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order, status="authorized")

        payment = self.verify(order, payment_id)

        self.assertEqual(payment.status, Payment.Status.AUTHORIZED)
        self.assertEqual(self.fresh(booking).status.code, "delivered")
        self.assertEqual(summary_for(self.fresh(booking), self.customer)["final_state"], lifecycle.VERIFICATION_PENDING)

        self.gateway.set_status(payment_id, "captured")
        self.webhook("payment.captured", order, payment_id)
        self.assertEqual(self.fresh(booking).status.code, "completed")

    def test_a_pending_final_payment_does_not_complete_the_project_until_it_is_captured(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order, status="created")
        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)

        self.assertEqual(self.payment_of(booking, FINAL).status, Payment.Status.PENDING)
        self.assertEqual(self.fresh(booking).status.code, "delivered")
        self.assertEqual(summary_for(self.fresh(booking), self.customer)["final_state"], lifecycle.PROCESSING)

        self.gateway.set_status(payment_id, "captured")
        self.refresh(booking)

        self.assertEqual(self.payment_of(booking, FINAL).status, Payment.Status.CAPTURED)
        self.assertEqual(self.fresh(booking).status.code, "completed")


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------


class ProjectCompletionTests(Part7Mixin, TestCase):
    def _completed(self):
        booking = self.booking_delivered_final_due()
        self.pay_final(booking)
        return self.fresh(booking)

    def test_completion_goes_through_the_state_machine_and_leaves_a_trail(self):
        booking = self._completed()

        self.assertEqual(booking.status.code, "completed")
        moved = BookingTimeline.objects.filter(
            booking=booking, event_type=BookingTimeline.EventType.STATUS_CHANGED, to_status__code="completed"
        )
        self.assertEqual(moved.count(), 1)
        self.assertIsNone(moved.get().actor_id, "completed by the verified payment, not by a person")
        self.assertEqual(moved.get().from_status.code, "delivered")

        for event_type in (BookingTimeline.EventType.DELIVERY_ACCEPTED, BookingTimeline.EventType.PROJECT_COMPLETED):
            with self.subTest(event_type=event_type):
                entries = BookingTimeline.objects.filter(booking=booking, event_type=event_type)
                self.assertEqual(entries.count(), 1)
                self.assertIsNone(entries.get().actor_id)
                self.assertEqual(entries.get().metadata, {"trigger": "final_payment_verified"})
        self.assertIsNotNone(ProjectDelivery.objects.get(booking=booking).accepted_at)

        summary = summary_for(booking, self.customer)
        self.assertTrue(summary["is_fully_paid"])
        self.assertEqual(summary["amount_due"], Decimal("0.00"))
        self.assertEqual(summary["project_payment_status"], lifecycle.FULLY_PAID)
        self.assertFalse(summary["completes_on_delivery"])

    def test_completion_notifies_the_customer_and_the_developer_without_amounts(self):
        booking = self._completed()

        notices = NotificationEvent.objects.filter(
            booking=booking, event_type=NotificationEvent.EventType.PROJECT_COMPLETED
        )
        self.assertEqual({n.recipient_id for n in notices}, {self.customer.id, self.developer.id})
        self.assertEqual(notices.count(), 2)
        developer_notice = notices.get(recipient=self.developer)
        self.assertNotRegex(developer_notice.message, r"\d", "no amount in what the developer is told")
        self.assertNotIn("₹", developer_notice.message)

    def test_no_further_payment_can_be_made_on_a_completed_project(self):
        booking = self._completed()

        for phase in (ADVANCE, FINAL):
            with self.subTest(phase=phase):
                with self.assertRaises(ValidationError) as ctx:
                    self.create_order(booking, phase)
                self.assertIn("already completed", str(ctx.exception))

        summary = summary_for(booking, self.customer)
        self.assertFalse(summary["advance_can_pay"])
        self.assertFalse(summary["final_can_pay"])
        self.assertEqual((summary["advance_state"], summary["final_state"]), (lifecycle.PAID, lifecycle.PAID))

    def test_a_second_trigger_cannot_complete_the_project_twice(self):
        booking = self._completed()
        timeline_before = BookingTimeline.objects.filter(booking=booking).count()
        notices_before = NotificationEvent.objects.filter(booking=booking).count()

        self.assertFalse(ProjectCompletionService.complete_if_ready(booking.id))
        final_order = self.payment_of(booking, FINAL).orders.get()
        final_payment_id = PaymentTransaction.objects.get(payment_order=final_order).razorpay_payment_id
        self.webhook("payment.captured", final_order, final_payment_id)  # Razorpay says it again
        self.refresh(booking)  # the customer reloads
        self.verify(final_order, final_payment_id)  # the browser reports success a second time

        self.assertEqual(BookingTimeline.objects.filter(booking=booking).count(), timeline_before)
        self.assertEqual(NotificationEvent.objects.filter(booking=booking).count(), notices_before)
        self.assertEqual(
            BookingTimeline.objects.filter(
                booking=booking, event_type=BookingTimeline.EventType.PROJECT_COMPLETED
            ).count(),
            1,
        )

    def test_the_customer_cannot_accept_a_project_the_payment_already_completed(self):
        booking = self._completed()
        with self.assertRaises(ValidationError) as ctx:
            DeliveryService.accept_delivery(booking, customer=self.customer)
        self.assertIn("no pending delivery", str(ctx.exception))

    def test_a_payment_waiting_for_review_holds_completion_until_an_admin_signs_it_off(self):
        booking = self.booking_delivered_final_due()
        # Razorpay captured a second payment against the advance: the books
        # and the gateway disagree, and a person has to look.
        advance_order = self.payment_of(booking, ADVANCE).orders.get()
        self.webhook("payment.captured", advance_order, self.checkout(advance_order))
        advance = self.payment_of(booking, ADVANCE)
        self.assertTrue(advance.needs_review)

        self.pay_final(booking)

        booking = self.fresh(booking)
        self.assertEqual(booking.status.code, "delivered", "completion waits for the review")
        self.assertEqual(
            ProjectCompletionService.blocking_reason(booking), "A payment for this project is waiting for review."
        )
        summary = summary_for(booking, self.customer)
        self.assertTrue(summary["needs_review"])
        self.assertEqual(summary["final_state"], lifecycle.PAID, "money received always shows as paid")

        ReconciliationService.resolve_review(advance, admin=self.admin, note="Second charge refunded in the dashboard.")

        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertEqual(self.count_events(advance, EV.REVIEW_RESOLVED), 1)
        self.assertEqual(
            BookingTimeline.objects.filter(
                booking=booking, event_type=BookingTimeline.EventType.PROJECT_COMPLETED
            ).count(),
            1,
        )

    def test_a_delivered_status_without_a_delivery_on_record_is_not_completed_by_payment(self):
        """The completion check does not take the status on trust: a project
        can read "delivered" with no delivery behind it (a status fixed by
        hand, data from before deliveries were recorded), and a payment
        must not complete that."""
        booking = self.booking_delivered_final_due()
        ProjectDelivery.objects.filter(booking=booking).delete()

        self.pay_final(booking)

        booking = self.fresh(booking)
        self.assertEqual(booking.status.code, "delivered")
        self.assertEqual(
            ProjectCompletionService.blocking_reason(booking), "There is no delivery on record for this project."
        )
        self.assertFalse(ProjectCompletionService.complete_if_ready(booking.id))
        self.assertFalse(
            BookingTimeline.objects.filter(
                booking=booking, event_type=BookingTimeline.EventType.PROJECT_COMPLETED
            ).exists()
        )

    def test_a_delivery_record_that_was_never_marked_delivered_does_not_count(self):
        booking = self.booking_delivered_final_due()
        ProjectDelivery.objects.filter(booking=booking).update(delivered_at=None)

        self.pay_final(booking)

        booking = self.fresh(booking)
        self.assertEqual(booking.status.code, "delivered")
        self.assertEqual(
            ProjectCompletionService.blocking_reason(booking), "There is no delivery on record for this project."
        )
        # Once the delivery really is recorded, the very next trigger completes the project.
        ProjectDelivery.objects.filter(booking=booking).update(delivered_at=timezone.now())
        self.assertTrue(ProjectCompletionService.complete_if_ready(booking.id))
        self.assertEqual(self.fresh(booking).status.code, "completed")

    def test_completion_needs_the_delivery_on_record(self):
        booking = self.booking_ready_for_final()
        self.pay_final(booking)
        # Paid, but the project is not delivered: nothing completes it.
        self.assertFalse(ProjectCompletionService.complete_if_ready(booking.id))
        self.assertEqual(self.fresh(booking).status.code, "ready_for_delivery")
