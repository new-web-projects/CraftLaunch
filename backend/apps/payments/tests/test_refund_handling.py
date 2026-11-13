# File Path: backend/apps/payments/tests/test_refund_handling.py
"""
Regression tests for how refund webhooks change a Payment. Razorpay does
not promise delivery order (a refund.created can arrive after the
refund.processed that followed it), can report a refund as failed, and
can deliver the same event twice — and a *partial* refund must not turn
an already-paid phase back into "unpaid", because the project lifecycle
gates and the final-payment prerequisite read that state. Signatures
are computed for real, as in test_webhooks.py. No refund is ever
*initiated* here: refund automation is out of scope for this part, this
only covers recording what Razorpay reports.
"""

from decimal import Decimal
from itertools import count

from django.test import TestCase
from django.utils import timezone

from apps.bookings.models import Booking, ProjectStatus
from apps.payments.models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction, Refund
from apps.payments.services import PaymentCalculationService, PaymentOrderService, WebhookService

from .test_order_creation import PaymentFixtureMixin
from .test_webhooks import _signed_body

ADVANCE = Payment.Phase.ADVANCE_PAYMENT
FINAL = Payment.Phase.FINAL_PAYMENT
RAZORPAY_PAYMENT_ID = "pay_REFUND1"


def _refund_payload(event, *, refund_id="rfnd_1", payment_id=RAZORPAY_PAYMENT_ID, amount=50000):
    return {
        "entity": "event",
        "event": event,
        "payload": {"refund": {"entity": {"id": refund_id, "payment_id": payment_id, "amount": amount}}},
        "created_at": 1700000000,
    }


class RefundFixtureMixin(PaymentFixtureMixin):
    """A captured advance payment (INR 500.00 = 50000 paise) with the
    order and Razorpay transaction a real capture leaves behind."""

    def setUp(self):
        super().setUp()
        self._event_numbers = count(1)
        self.booking = self._accepted_booking()
        self.payment = Payment.objects.create(
            booking=self.booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.CAPTURED, captured_at=timezone.now(),
        )
        self.order = PaymentOrder.objects.create(
            payment=self.payment, razorpay_order_id="order_REFUND1", amount=Decimal("500.00"),
            amount_paise=50000, currency="INR", receipt="refund-receipt-1", status=PaymentOrder.Status.PAID,
        )
        self.transaction = PaymentTransaction.objects.create(
            payment_order=self.order, razorpay_payment_id=RAZORPAY_PAYMENT_ID,
            status=PaymentTransaction.Status.CAPTURED, captured_at=timezone.now(),
        )

    def _deliver(self, event, *, event_id=None, **payload_kwargs):
        body, signature = _signed_body(_refund_payload(event, **payload_kwargs))
        return WebhookService.process_webhook(
            raw_body=body, signature=signature, event_id=event_id or f"evt_refund_{next(self._event_numbers)}"
        )

    def _payment(self):
        self.payment.refresh_from_db()
        return self.payment

    def _events(self, event_type):
        return PaymentEvent.objects.filter(payment=self.payment, event_type=event_type)


class RefundOutcomeTests(RefundFixtureMixin, TestCase):
    def test_a_full_refund_marks_the_payment_refunded(self):
        self._deliver("refund.processed", amount=50000)

        self.assertEqual(self._payment().status, Payment.Status.REFUNDED)
        refund = Refund.objects.get(razorpay_refund_id="rfnd_1")
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.amount, Decimal("500.00"))
        self.assertIsNotNone(refund.processed_at)
        self.assertEqual(self._events(PaymentEvent.EventType.REFUND_PROCESSED).count(), 1)

    def test_a_partial_refund_marks_the_payment_partially_refunded(self):
        self._deliver("refund.processed", amount=20000)
        self.assertEqual(self._payment().status, Payment.Status.PARTIALLY_REFUNDED)
        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").amount, Decimal("200.00"))

    def test_two_partial_refunds_that_add_up_to_the_whole_make_a_full_refund(self):
        self._deliver("refund.processed", refund_id="rfnd_a", amount=20000)
        self.assertEqual(self._payment().status, Payment.Status.PARTIALLY_REFUNDED)

        self._deliver("refund.processed", refund_id="rfnd_b", amount=30000)
        self.assertEqual(self._payment().status, Payment.Status.REFUNDED)

    def test_two_partial_refunds_that_fall_short_stay_partial(self):
        self._deliver("refund.processed", refund_id="rfnd_a", amount=10000)
        self._deliver("refund.processed", refund_id="rfnd_b", amount=10000)
        self.assertEqual(self._payment().status, Payment.Status.PARTIALLY_REFUNDED)

    def test_only_processed_refunds_count_towards_the_total(self):
        """A refund Razorpay merely announced (or failed) has moved no
        money — it must not push a payment towards REFUNDED."""
        self._deliver("refund.processed", refund_id="rfnd_a", amount=20000)
        self._deliver("refund.created", refund_id="rfnd_b", amount=30000)
        self._deliver("refund.created", refund_id="rfnd_c", amount=30000)
        self._deliver("refund.failed", refund_id="rfnd_c", amount=30000)
        self.assertEqual(self._payment().status, Payment.Status.PARTIALLY_REFUNDED)


class RefundOrderingTests(RefundFixtureMixin, TestCase):
    def test_created_then_processed_moves_forward(self):
        self._deliver("refund.created")
        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.INITIATED)
        # An announced refund has moved no money yet.
        self.assertEqual(self._payment().status, Payment.Status.CAPTURED)
        self.assertEqual(self._events(PaymentEvent.EventType.REFUND_INITIATED).count(), 1)

        self._deliver("refund.processed")
        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.PROCESSED)
        self.assertEqual(self._payment().status, Payment.Status.REFUNDED)

    def test_a_late_created_event_never_rolls_a_processed_refund_back(self):
        self._deliver("refund.processed")
        self._deliver("refund.created")  # arrives out of order, after the one that followed it

        refund = Refund.objects.get(razorpay_refund_id="rfnd_1")
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(self._payment().status, Payment.Status.REFUNDED)
        self.assertFalse(self._payment().needs_review)  # out-of-order is normal, not a discrepancy
        self.assertEqual(Refund.objects.count(), 1)

    def test_a_late_created_event_does_not_unsettle_a_partially_refunded_payment(self):
        self._deliver("refund.processed", amount=20000)
        self._deliver("refund.created", amount=20000)
        self.assertEqual(self._payment().status, Payment.Status.PARTIALLY_REFUNDED)
        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.PROCESSED)


class FailedRefundTests(RefundFixtureMixin, TestCase):
    def test_a_failed_refund_is_recorded_and_the_payment_is_untouched(self):
        self._deliver("refund.created")
        self._deliver("refund.failed")

        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.FAILED)
        self.assertEqual(self._events(PaymentEvent.EventType.REFUND_FAILED).count(), 1)
        payment = self._payment()
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertFalse(payment.needs_review)

    def test_a_failed_refund_arriving_alone_is_recorded_too(self):
        self._deliver("refund.failed")
        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.FAILED)
        self.assertEqual(self._payment().status, Payment.Status.CAPTURED)

    def test_failed_after_processed_is_flagged_and_does_not_undo_the_refund(self):
        """Two contradictory final outcomes for one refund can't both be
        true. Neither is silently trusted over the other — the first
        stays, the discrepancy is put in front of an admin."""
        self._deliver("refund.processed")
        self._deliver("refund.failed")

        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.PROCESSED)
        payment = self._payment()
        self.assertEqual(payment.status, Payment.Status.REFUNDED)
        self.assertTrue(payment.needs_review)
        self.assertIn("rfnd_1", payment.review_reason)
        self.assertTrue(self._events(PaymentEvent.EventType.RECONCILIATION_MISMATCH).exists())

    def test_processed_after_failed_is_flagged_and_does_not_pay_out_a_failed_refund(self):
        self._deliver("refund.failed")
        self._deliver("refund.processed")

        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.FAILED)
        payment = self._payment()
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertTrue(payment.needs_review)


class RefundInputTests(RefundFixtureMixin, TestCase):
    """A verified signature says Razorpay sent it, not that every field
    is present; a body that can't be recorded is acknowledged, not
    retried forever."""

    def _assert_ignored(self, payload):
        body, signature = _signed_body(payload)
        event = WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_ignored")
        self.assertTrue(event.processed)
        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(self._payment().status, Payment.Status.CAPTURED)

    def test_a_refund_without_an_id_is_ignored(self):
        self._assert_ignored(_refund_payload("refund.processed", refund_id=None))

    def test_a_refund_without_a_payment_id_is_ignored(self):
        self._assert_ignored(_refund_payload("refund.processed", payment_id=None))

    def test_a_refund_without_an_amount_is_ignored(self):
        self._assert_ignored(_refund_payload("refund.processed", amount=None))

    def test_a_zero_or_negative_amount_is_ignored(self):
        self._assert_ignored(_refund_payload("refund.processed", amount=0))
        self.assertEqual(Refund.objects.count(), 0)
        body, signature = _signed_body(_refund_payload("refund.processed", amount=-100))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_negative")
        self.assertEqual(Refund.objects.count(), 0)

    def test_a_non_numeric_amount_is_ignored(self):
        self._assert_ignored(_refund_payload("refund.processed", amount="50000"))

    def test_a_boolean_amount_is_ignored(self):
        """True is an int in Python; it is not a refund of one paisa."""
        self._assert_ignored(_refund_payload("refund.processed", amount=True))

    def test_a_refund_body_with_no_refund_object_is_ignored(self):
        self._assert_ignored({"event": "refund.processed", "payload": {}})

    def test_a_refund_for_an_unknown_payment_is_logged_and_ignored(self):
        body, signature = _signed_body(_refund_payload("refund.processed", payment_id="pay_NOT_OURS"))
        event = WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_unknown")
        self.assertTrue(event.processed)
        self.assertEqual(Refund.objects.count(), 0)
        self.assertTrue(
            PaymentEvent.objects.filter(
                event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED, description__contains="pay_NOT_OURS"
            ).exists()
        )


class RefundIdempotencyTests(RefundFixtureMixin, TestCase):
    def test_the_same_delivery_twice_changes_nothing_the_second_time(self):
        self._deliver("refund.processed", event_id="evt_same")
        self._deliver("refund.processed", event_id="evt_same")

        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(self._events(PaymentEvent.EventType.REFUND_PROCESSED).count(), 1)
        self.assertEqual(self._payment().status, Payment.Status.REFUNDED)

    def test_the_same_refund_under_a_second_event_id_is_still_one_refund(self):
        self._deliver("refund.processed")
        self._deliver("refund.processed")

        self.assertEqual(Refund.objects.count(), 1)
        payment = self._payment()
        self.assertEqual(payment.status, Payment.Status.REFUNDED)
        self.assertFalse(payment.needs_review)

    def test_a_partial_refund_delivered_twice_is_not_counted_twice(self):
        """If it were, 2 x 300 would pass the 500 total and the payment
        would be called fully refunded."""
        self._deliver("refund.processed", amount=30000)
        self._deliver("refund.processed", amount=30000)
        self.assertEqual(self._payment().status, Payment.Status.PARTIALLY_REFUNDED)


class RefundOnAnUnrefundablePaymentTests(RefundFixtureMixin, TestCase):
    def test_a_processed_refund_for_a_payment_that_was_never_paid_is_flagged_not_applied(self):
        Payment.objects.filter(pk=self.payment.pk).update(status=Payment.Status.FAILED)

        self._deliver("refund.processed")

        payment = self._payment()
        self.assertEqual(payment.status, Payment.Status.FAILED)  # the money history isn't rewritten
        self.assertTrue(payment.needs_review)
        # The refund itself is still recorded — it happened on Razorpay's side.
        self.assertEqual(Refund.objects.get(razorpay_refund_id="rfnd_1").status, Refund.Status.PROCESSED)


class RefundAndLifecycleGateTests(RefundFixtureMixin, TestCase):
    """What a refund does to the rules that read "has this phase been
    paid" — the start-work gate, the final-payment prerequisite, and
    whether the customer is offered Pay again."""

    def _move_booking_to(self, code):
        Booking.objects.filter(pk=self.booking.pk).update(status=ProjectStatus.objects.get(code=code))
        self.booking = Booking.objects.select_related("status", "package").get(pk=self.booking.pk)

    def test_a_partial_refund_leaves_the_phase_paid(self):
        self._deliver("refund.processed", amount=20000)

        self.assertTrue(PaymentCalculationService.is_advance_captured(self.booking))
        summary = PaymentCalculationService.get_project_summary(self.booking)
        self.assertTrue(summary["is_advance_captured"])
        self.assertEqual(summary["amount_paid"], Decimal("500.00"))
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("already been completed", summary["advance_blocked_reason"])

    def test_a_partial_refund_does_not_lock_the_customer_out_of_the_final_payment(self):
        self._deliver("refund.processed", amount=20000)
        self._move_booking_to("ready_for_delivery")

        self.assertIsNone(PaymentOrderService.blocked_reason(self.booking, FINAL))
        summary = PaymentCalculationService.get_project_summary(self.booking, viewer=self.customer)
        self.assertTrue(summary["final_can_pay"])
        self.assertEqual(summary["current_phase"], FINAL)

    def test_a_full_refund_unsettles_the_phase(self):
        self._deliver("refund.processed", amount=50000)

        self.assertFalse(PaymentCalculationService.is_advance_captured(self.booking))
        summary = PaymentCalculationService.get_project_summary(self.booking)
        self.assertFalse(summary["is_advance_captured"])
        self.assertEqual(summary["amount_paid"], Decimal("0.00"))

    def test_a_fully_refunded_phase_is_not_offered_for_payment_again(self):
        """It cannot be paid again through checkout (a new order on a
        REFUNDED payment has no legal status move), so the page must
        say why instead of showing a Pay button that always fails."""
        self._deliver("refund.processed", amount=50000)

        summary = PaymentCalculationService.get_project_summary(self.booking, viewer=self.customer)
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("refunded", summary["advance_blocked_reason"])
        self.assertIn("contact support", summary["advance_blocked_reason"])

    def test_create_order_gives_the_same_answer_for_a_fully_refunded_phase(self):
        from django.core.exceptions import ValidationError

        self._deliver("refund.processed", amount=50000)
        with self.assertRaises(ValidationError) as caught:
            PaymentOrderService.create_order(self.booking, phase=ADVANCE, customer=self.customer)
        self.assertIn("refunded", caught.exception.messages[0])