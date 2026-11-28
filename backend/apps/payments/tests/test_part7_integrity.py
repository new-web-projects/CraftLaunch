# File Path: backend/apps/payments/tests/test_part7_integrity.py
"""
Part 7 — what the backend refuses to believe or to do twice: duplicate
orders, duplicate payments, a payment of the wrong amount or currency, a bad
signature, and a payment attempted by the wrong customer, for the wrong
project or in the wrong phase.

Every refusal is also a *record*: it lands in the payment ledger, and where
money may have moved the payment is flagged for a person to look at —
nothing is silently corrected and nothing is counted as paid.
"""

import hashlib
import hmac
from decimal import Decimal
from unittest.mock import patch

import razorpay
from django.contrib import admin as django_admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import RequestFactory, TestCase
from django.utils import timezone

from apps.bookings.models import Booking
from apps.payments import lifecycle
from apps.payments.models import (
    Payment,
    PaymentEvent,
    PaymentOrder,
    PaymentTransaction,
    ProjectPriceSnapshot,
    Refund,
    WebhookEvent,
)
from apps.payments.services import (
    CUSTOMER_VERIFICATION_FAILURE,
    PaymentCalculationService,
    PaymentVerificationService,
    ReconciliationService,
)

from .part7_support import ADVANCE, FINAL, GET_CLIENT, KEY_SECRET, Part7Mixin

EV = PaymentEvent.EventType
D = Decimal


def finding_codes(payment):
    return [
        event.metadata.get("finding")
        for event in payment.events.filter(event_type=EV.RECONCILIATION_MISMATCH).order_by("id")
    ]


# ---------------------------------------------------------------------------
# Duplicate order
# ---------------------------------------------------------------------------


class DuplicateOrderTests(Part7Mixin, TestCase):
    def test_a_double_click_hands_back_the_same_order(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        second = self.create_order(booking, ADVANCE)

        self.assertEqual(first.id, second.id)
        self.assertEqual(PaymentOrder.objects.filter(payment__booking=booking).count(), 1)
        self.assertEqual(len(self.gateway.orders), 1, "Razorpay was asked for one order only")

    def test_there_is_one_payment_per_phase_whatever_happens(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.create(
                booking=booking, customer=self.customer, phase=ADVANCE, amount=D("500.00"), currency="INR"
            )

    def test_the_database_allows_only_one_live_order_per_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentOrder.objects.create(
                payment=order.payment, razorpay_order_id="order_a_second_live_one", amount=D("500.00"),
                amount_paise=50000, currency="INR", receipt="rcpt-second-live-order",
            )

    def test_a_paid_phase_cannot_be_ordered_again(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("already been completed", str(ctx.exception))
        self.assertEqual(len(self.gateway.orders), 1)

    def test_a_refunded_phase_cannot_be_ordered_again(self):
        booking = self._accepted_booking()
        payment = self.pay_advance(booking)
        Payment.objects.filter(pk=payment.pk).update(status=Payment.Status.REFUNDED)
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("was refunded", str(ctx.exception))

    def test_an_order_is_already_being_created_by_another_request(self):
        booking = self._accepted_booking()
        Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=D("500.00"), currency="INR",
            status=Payment.Status.ORDER_CREATED,
        )
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("already being created", str(ctx.exception))
        self.assertEqual(self.gateway.orders, {}, "a second order was not opened beside the one being made")

    def test_an_abandoned_claim_is_taken_over_after_it_goes_stale(self):
        booking = self._accepted_booking()
        stale = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=D("500.00"), currency="INR",
            status=Payment.Status.ORDER_CREATED,
        )
        Payment.objects.filter(pk=stale.pk).update(updated_at=timezone.now() - timezone.timedelta(minutes=30))

        order = self.create_order(booking, ADVANCE)

        self.assertEqual(order.payment_id, stale.pk)
        self.assertEqual(len(self.gateway.orders), 1)

    def test_a_payment_awaiting_review_cannot_be_ordered_again(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        with self.assertRaises(ValidationError):
            self.verify(order, self.checkout(order, amount=25000))  # underpaid: flagged
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("being reviewed", str(ctx.exception))


# ---------------------------------------------------------------------------
# Duplicate payment
# ---------------------------------------------------------------------------


class DuplicatePaymentTests(Part7Mixin, TestCase):
    def test_a_second_capture_for_a_paid_phase_is_recorded_and_flagged_not_absorbed(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.verify(order, self.checkout(order))

        self.webhook("payment.captured", order, self.checkout(order))  # a second, different Razorpay payment

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED, "still paid; nothing is un-paid")
        self.assertTrue(payment.needs_review)
        self.assertIn("duplicate_transaction", finding_codes(payment))
        self.assertEqual(
            PaymentTransaction.objects.filter(payment_order__payment=payment, status="CAPTURED").count(), 2,
            "both charges are on record",
        )
        self.assertEqual(Payment.objects.filter(booking=booking, phase=ADVANCE).count(), 1)
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), D("500.00"), "counted once")
        self.assertEqual(PaymentCalculationService.overpaid_amount(booking), D("500.00"))

    def test_the_customer_who_pays_an_old_checkout_window_after_a_retry_is_flagged_for_a_refund_review(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        self.webhook(
            "payment.failed", first, self.checkout(first, status="failed"),
            error_code="BAD_REQUEST_ERROR", error_description="declined",
        )
        second = self.create_order(booking, ADVANCE)  # the retry: the first order is retired
        first.refresh_from_db()
        self.assertEqual(first.status, PaymentOrder.Status.CANCELLED)

        # The old checkout window is still open and gets paid...
        self.webhook("payment.captured", first, self.checkout(first))
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED, "a late success on a retired order still settles it")
        self.assertFalse(payment.needs_review)
        # ...and then the retry gets paid as well.
        self.verify(second, self.checkout(second))

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertTrue(payment.needs_review)
        self.assertIn("duplicate_transaction", finding_codes(payment))

    def test_the_same_razorpay_payment_reported_twice_is_one_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        self.verify(order, payment_id)
        self.verify(order, payment_id)  # the browser reports success again
        self.webhook("payment.captured", order, payment_id)  # and so does Razorpay

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(PaymentTransaction.objects.filter(razorpay_payment_id=payment_id).count(), 1)
        self.assertFalse(payment.needs_review, "a repeat of the same payment is not a second charge")
        self.assertEqual(self.count_events(payment, EV.CAPTURED), 1)
        self.assertEqual(PaymentCalculationService.overpaid_amount(booking), D("0.00"))

    def test_a_razorpay_payment_already_recorded_against_another_order_is_not_re_pointed(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(first)
        self.verify(first, payment_id)
        other_booking = self._accepted_booking(customer=self.other_customer)
        other_order = self.create_order(other_booking, ADVANCE)

        # A webhook claims the same Razorpay payment id belongs to another customer's order.
        self.webhook("payment.captured", other_order, payment_id)

        transaction_row = PaymentTransaction.objects.get(razorpay_payment_id=payment_id)
        self.assertEqual(transaction_row.payment_order_id, first.id)
        other_payment = self.payment_of(other_booking, ADVANCE)
        self.assertFalse(other_payment.is_settled, "someone else's payment must not settle this order")
        self.assertTrue(other_payment.needs_review)


# ---------------------------------------------------------------------------
# Amount mismatch, overpayment, underpayment, currency mismatch
# ---------------------------------------------------------------------------


class MismatchedPaymentTests(Part7Mixin, TestCase):
    """Money of a different amount or currency than the order was created for
    is never counted as paid, by any channel; it is recorded and put in front of
    an administrator."""

    CHANNELS = ("verify", "webhook", "refresh")

    def _report(self, booking, order, payment_id, via):
        if via == "verify":
            with self.assertRaises(ValidationError):
                self.verify(order, payment_id)
        elif via == "webhook":
            self.webhook("payment.captured", order, payment_id, amount=self.gateway.payments[payment_id]["amount"],
                         currency=self.gateway.payments[payment_id]["currency"])
        else:
            self.refresh(booking)

    def _assert_flagged_not_paid(self, booking, *, ledger_event):
        payment = self.payment_of(booking, ADVANCE)
        self.assertFalse(payment.is_settled)
        self.assertTrue(payment.needs_review)
        self.assertIn(ledger_event, self.event_types(payment))
        self.assertIn(EV.RECONCILIATION_MISMATCH, self.event_types(payment))
        self.assertFalse(PaymentTransaction.objects.filter(payment_order__payment=payment).exists())
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), D("0.00"))
        self.assertFalse(PaymentCalculationService.is_work_eligible(booking))
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.RECONCILIATION_REQUIRED)
        self.assertFalse(summary["advance_can_pay"])
        self.assertTrue(summary["needs_review"])

    def test_an_underpayment_is_never_counted_as_paid(self):
        for via in self.CHANNELS:
            with self.subTest(via=via):
                booking = self._accepted_booking()
                order = self.create_order(booking, ADVANCE)
                payment_id = self.checkout(order, amount=25000)  # ₹250 against an order for ₹500
                self._report(booking, order, payment_id, via)
                self._assert_flagged_not_paid(booking, ledger_event=EV.AMOUNT_MISMATCH)

    def test_an_overpayment_is_never_counted_as_paid(self):
        for via in self.CHANNELS:
            with self.subTest(via=via):
                booking = self._accepted_booking()
                order = self.create_order(booking, ADVANCE)
                payment_id = self.checkout(order, amount=60000)  # ₹600 against an order for ₹500
                self._report(booking, order, payment_id, via)
                self._assert_flagged_not_paid(booking, ledger_event=EV.AMOUNT_MISMATCH)

    def test_a_currency_mismatch_is_never_counted_as_paid(self):
        for via in self.CHANNELS:
            with self.subTest(via=via):
                booking = self._accepted_booking()
                order = self.create_order(booking, ADVANCE)
                payment_id = self.checkout(order, currency="USD")  # 500 USD against an order for 500 INR
                self._report(booking, order, payment_id, via)
                self._assert_flagged_not_paid(booking, ledger_event=EV.CURRENCY_MISMATCH)

    def test_the_amount_mismatch_is_in_the_ledger_with_its_finding_code(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        with self.assertRaises(ValidationError) as ctx:
            self.verify(order, self.checkout(order, amount=25000))
        self.assertIn("does not match", str(ctx.exception))
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(finding_codes(payment), ["amount_mismatch"])
        self.assertEqual(payment.status, Payment.Status.VERIFICATION_FAILED)
        mismatch = payment.events.get(event_type=EV.AMOUNT_MISMATCH)
        self.assertIn("25000", mismatch.description)

    def test_a_mismatch_on_the_final_payment_does_not_complete_the_project(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        with self.assertRaises(ValidationError):
            self.verify(order, self.checkout(order, amount=10000))
        self.assertEqual(self.fresh(booking).status.code, "delivered")
        self.assertTrue(self.payment_of(booking, FINAL).needs_review)

    def test_once_an_administrator_signs_it_off_the_customer_can_pay_properly(self):
        for via in self.CHANNELS:
            with self.subTest(via=via):
                booking = self._accepted_booking()
                order = self.create_order(booking, ADVANCE)
                self._report(booking, order, self.checkout(order, amount=25000), via)
                payment = self.payment_of(booking, ADVANCE)
                with self.assertRaises(ValidationError):
                    self.create_order(booking, ADVANCE)

                ReconciliationService.resolve_review(payment, admin=self.admin, note="Checked: nothing was taken.")

                order_to_pay = self.create_order(booking, ADVANCE)
                self.verify(order_to_pay, self.checkout(order_to_pay))
                self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


class InvalidSignatureTests(Part7Mixin, TestCase):
    def test_a_signature_that_does_not_verify_is_refused_before_razorpay_is_asked_anything_else(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.gateway.signature_valid = False

        with self.assertRaises(ValidationError) as ctx:
            self.verify(order, payment_id)

        self.assertIn("verification failed", str(ctx.exception))
        self.gateway.client.payment.fetch.assert_not_called()
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertEqual(payment.failure_reason, CUSTOMER_VERIFICATION_FAILURE)
        self.assertFalse(payment.needs_review, "a bad signature alone moves no money")

    def test_a_non_ascii_signature_is_a_failed_verification_not_a_server_error(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        with self.assertRaises(ValidationError):
            self.verify(order, payment_id, signature="sïgnature-ünïcode")

        self.gateway.client.utility.verify_payment_signature.assert_not_called()
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.VERIFICATION_FAILED)
        self.assertIn(EV.SIGNATURE_FAILED, self.event_types(self.payment_of(booking, ADVANCE)))

    def test_a_missing_signature_is_a_failed_verification(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        with self.assertRaises(ValidationError):
            PaymentVerificationService.verify_payment(
                order.id, razorpay_order_id=order.razorpay_order_id, razorpay_payment_id=payment_id,
                razorpay_signature=None, customer=self.customer,
            )
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.VERIFICATION_FAILED)

    def test_the_real_signature_check_accepts_a_genuine_signature_and_rejects_a_tampered_one(self):
        """The one place in this file the SDK's own HMAC check runs unmocked,
        through the whole verification path."""
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        real_client = razorpay.Client(auth=("rzp_test_dummy_key_id", KEY_SECRET))
        real_client.order = self.gateway.client.order
        real_client.payment = self.gateway.client.payment

        genuine = hmac.new(
            KEY_SECRET.encode(), f"{order.razorpay_order_id}|{payment_id}".encode(), hashlib.sha256
        ).hexdigest()
        tampered = genuine[:-1] + ("0" if genuine[-1] != "0" else "1")

        with patch(GET_CLIENT, return_value=real_client):
            with self.assertRaises(ValidationError):
                self.verify(order, payment_id, signature=tampered)
            self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.VERIFICATION_FAILED)

            payment = self.verify(order, payment_id, signature=genuine)

        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(PaymentTransaction.objects.get(razorpay_payment_id=payment_id).razorpay_signature, genuine)

    def test_a_signature_for_a_different_payment_is_rejected_by_the_real_check(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        real_client = razorpay.Client(auth=("rzp_test_dummy_key_id", KEY_SECRET))
        real_client.order = self.gateway.client.order
        real_client.payment = self.gateway.client.payment
        signature_for_another_payment = hmac.new(
            KEY_SECRET.encode(), f"{order.razorpay_order_id}|pay_somebody_elses".encode(), hashlib.sha256
        ).hexdigest()

        with patch(GET_CLIENT, return_value=real_client), self.assertRaises(ValidationError):
            self.verify(order, payment_id, signature=signature_for_another_payment)

        self.assertFalse(self.payment_of(booking, ADVANCE).is_settled)


# ---------------------------------------------------------------------------
# Wrong customer, wrong project, wrong phase, wrong order
# ---------------------------------------------------------------------------


class WrongCustomerTests(Part7Mixin, TestCase):
    def test_another_customer_cannot_create_an_order_for_the_project(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE, customer=self.other_customer)
        self.assertIn("do not have access", str(ctx.exception))
        self.assertFalse(Payment.objects.filter(booking=booking).exists())
        self.assertEqual(self.gateway.orders, {})

    def test_another_customer_cannot_verify_a_payment_that_is_not_theirs(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        events_before = self.event_types(self.payment_of(booking, ADVANCE))

        with self.assertRaises(ValidationError) as ctx:
            self.verify(order, payment_id, customer=self.other_customer)

        self.assertIn("do not have access", str(ctx.exception))
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)
        self.assertEqual(self.event_types(payment), events_before, "a stranger leaves nothing in the ledger")
        self.gateway.client.payment.fetch.assert_not_called()

    def test_a_developer_cannot_create_an_order_or_pay_for_the_customer(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError):
            self.create_order(booking, ADVANCE, customer=self.developer)

    def test_another_customers_refresh_does_not_touch_the_payment(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)

        result = self.refresh(booking, customer=self.other_customer)

        self.assertEqual(result["status"], "nothing_to_check")
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)


class WrongProjectPhaseAndOrderTests(Part7Mixin, TestCase):
    def test_the_final_payment_cannot_be_started_before_the_advance_is_paid(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError):
            self.create_order(booking, FINAL)
        self.assertFalse(Payment.objects.filter(booking=booking, phase=FINAL).exists())

    def test_an_unknown_phase_is_refused(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, "TIP_PAYMENT")
        self.assertIn("Unknown payment phase", str(ctx.exception))

    def test_a_verification_that_names_a_different_order_is_refused_and_recorded(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)

        with self.assertRaises(ValidationError) as ctx:
            PaymentVerificationService.verify_payment(
                order.id, razorpay_order_id="order_for_some_other_project", razorpay_payment_id=payment_id,
                razorpay_signature="whatever", customer=self.customer,
            )

        self.assertIn("does not match the expected order", str(ctx.exception))
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertIn(EV.VERIFICATION_FAILED, self.event_types(payment))
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_a_payment_that_razorpay_says_belongs_to_another_order_is_refused(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.gateway.payments[payment_id]["order_id"] = "order_belonging_to_another_project"

        with self.assertRaises(ValidationError):
            self.verify(order, payment_id)

        self.assertFalse(self.payment_of(booking, ADVANCE).is_settled)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.VERIFICATION_FAILED)

    def test_a_webhook_for_an_order_this_app_never_created_changes_nothing(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)
        other = type("O", (), {"razorpay_order_id": "order_not_ours", "amount": D("500.00"), "currency": "INR"})()

        self.webhook("payment.captured", other, "pay_not_ours")

        self.assertFalse(self.payment_of(booking, ADVANCE).is_settled)
        self.assertTrue(
            PaymentEvent.objects.filter(payment__isnull=True, event_type=EV.WEBHOOK_RECEIVED).exists(),
            "the delivery is noted in the ledger without belonging to any payment",
        )


# ---------------------------------------------------------------------------
# History is kept
# ---------------------------------------------------------------------------


class PaymentHistoryIsKeptTests(Part7Mixin, TestCase):
    """What happened to the money is written once and never rewritten or
    removed — not by the app, not through the admin site, not by a cascade
    from deleting something it hangs off."""

    def _paid_advance(self):
        booking = self._accepted_booking()
        return booking, self.pay_advance(booking)

    def test_a_ledger_entry_cannot_be_rewritten_or_removed(self):
        _booking, payment = self._paid_advance()
        event = payment.events.order_by("id").first()
        original = (event.event_type, event.description, event.metadata)

        event.description = "Rewritten after the fact."
        with self.assertRaises(RuntimeError):
            event.save()
        with self.assertRaises(RuntimeError):
            event.save(update_fields=["description"])
        with self.assertRaises(RuntimeError):
            event.delete()

        stored = PaymentEvent.objects.get(pk=event.pk)
        self.assertEqual((stored.event_type, stored.description, stored.metadata), original)

    def test_the_money_records_cannot_be_deleted_out_from_under_what_depends_on_them(self):
        booking, payment = self._paid_advance()
        order = payment.orders.get()

        for record in (payment, order):
            with self.subTest(record=type(record).__name__):
                with self.assertRaises(ProtectedError), transaction.atomic():
                    type(record).objects.filter(pk=record.pk).delete()
        with self.assertRaises(ProtectedError), transaction.atomic():
            Booking.all_objects.filter(pk=booking.pk).delete()

        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())
        self.assertTrue(PaymentOrder.objects.filter(pk=order.pk).exists())
        self.assertTrue(PaymentTransaction.objects.filter(payment_order=order).exists())
        self.assertTrue(payment.events.exists())

    def test_the_admin_site_offers_no_way_to_add_edit_or_delete_any_of_it(self):
        self._paid_advance()
        request = RequestFactory().get("/")
        request.user = self.admin
        models = (Payment, PaymentOrder, PaymentTransaction, PaymentEvent, Refund, WebhookEvent, ProjectPriceSnapshot)
        for model in models:
            with self.subTest(model=model.__name__):
                model_admin = django_admin.site._registry[model]
                self.assertFalse(model_admin.has_add_permission(request))
                self.assertFalse(model_admin.has_change_permission(request))
                self.assertFalse(model_admin.has_delete_permission(request))
