# File Path: backend/apps/payments/tests/test_part7_calculation.py
"""
Part 7 — the 50/50 calculation and the final-payment calculation.

The split is one function (money.split_advance_and_final, reached through
PaymentCalculationService.split_terms): these tests pin its arithmetic, and
then the figures built on it — the final amount is the agreed price minus the
verified paid amount, never a stored half, never negative, never a number a
browser supplied.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from apps.payments.models import Payment, PaymentTransaction
from apps.payments.money import from_paise, to_paise
from apps.payments.services import PaymentCalculationService

from .part7_support import ADVANCE, FINAL, Part7Mixin

D = Decimal


class SplitArithmeticTests(SimpleTestCase):
    def test_an_even_price_splits_in_half(self):
        self.assertEqual(PaymentCalculationService.split_terms(D("1000.00")), (D("500.00"), D("500.00"), 50))

    def test_the_default_is_fifty_fifty(self):
        self.assertEqual(PaymentCalculationService.ADVANCE_PERCENT, D("50"))

    def test_an_odd_price_rounds_the_advance_half_up_and_the_final_takes_the_rest(self):
        cases = {
            "999.99": ("500.00", "499.99"),  # 499.995 -> 500.00
            "1000.01": ("500.01", "500.00"),  # 500.005 -> 500.01
            "1000.03": ("500.02", "500.01"),  # 500.015 -> 500.02
            "2.00": ("1.00", "1.00"),
            "3.00": ("1.50", "1.50"),
            "3.01": ("1.51", "1.50"),  # 1.505 -> 1.51
        }
        for price, (advance, final) in cases.items():
            with self.subTest(price=price):
                self.assertEqual(
                    PaymentCalculationService.split_terms(D(price)), (D(advance), D(final), 50)
                )

    def test_the_two_parts_always_add_up_to_the_price(self):
        # A deterministic sweep of prices from 2.00 to 20,000.00 (a stride that is
        # coprime with 100 so every last-digit pattern is visited).
        checked = 0
        for cents in range(200, 2_000_000, 7919):
            price = D(cents) / 100
            advance, final, percent = PaymentCalculationService.split_terms(price)
            self.assertEqual(advance + final, price, price)
            self.assertGreater(advance, 0)
            self.assertGreater(final, 0)
            self.assertEqual(percent, 50)
            checked += 1
        self.assertGreater(checked, 200)

    def test_the_parts_are_exact_to_the_paisa(self):
        advance, final, _ = PaymentCalculationService.split_terms(D("1234.57"))
        for part in (advance, final):
            self.assertEqual(part, part.quantize(D("0.01")))
            self.assertEqual(from_paise(to_paise(part)), part)

    def test_another_split_is_honoured(self):
        self.assertEqual(
            PaymentCalculationService.split_terms(D("1000.00"), advance_percent=D("30")),
            (D("300.00"), D("700.00"), 30),
        )

    def test_everything_is_a_decimal_never_a_float(self):
        advance, final, percent = PaymentCalculationService.split_terms(D("1000.00"))
        self.assertIsInstance(advance, Decimal)
        self.assertIsInstance(final, Decimal)
        self.assertIsInstance(percent, int)

    def test_rupees_to_paise_uses_one_rounding_rule(self):
        self.assertEqual(to_paise(D("499.995")), 50000)
        self.assertEqual(to_paise(D("0.005")), 1)
        self.assertEqual(to_paise(D("500.00")), 50000)


class FinalAmountTests(Part7Mixin, TestCase):
    """The final amount is the agreed price minus what has been verified as paid."""

    def _ready_without_a_real_advance(self):
        """A project at delivery whose advance Payment row we set up directly,
        so the amount it was *paid* for can be anything the test wants."""
        self.set_payments_enabled(False)
        booking = self.make_ready(self.start_work(self._accepted_booking()))
        self.set_payments_enabled(True)
        return booking

    def _settled_advance(self, booking, amount, status=Payment.Status.CAPTURED):
        return Payment.objects.create(
            booking=booking, customer=booking.customer, phase=ADVANCE, amount=D(amount), currency="INR", status=status
        )

    def test_the_final_amount_is_the_agreed_price_minus_the_verified_paid_amount(self):
        booking = self._ready_without_a_real_advance()
        self._settled_advance(booking, "400.00")

        order = self.create_order(booking, FINAL)

        self.assertEqual(order.amount, D("600.00"), "1000.00 agreed, 400.00 verified paid")
        self.assertEqual(order.amount_paise, 60000)
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual((summary["amount_paid"], summary["amount_due"]), (D("400.00"), D("600.00")))

    def test_when_the_advance_was_paid_in_full_the_final_is_the_other_half(self):
        booking = self.booking_ready_for_final()
        self.assertEqual(self.create_order(booking, FINAL).amount, D("500.00"))

    def test_nothing_remains_to_pay_when_the_price_is_already_covered(self):
        booking = self._ready_without_a_real_advance()
        self._settled_advance(booking, "1000.00")

        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, FINAL)

        self.assertIn("no remaining balance", str(ctx.exception))
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertFalse(summary["final_can_pay"])
        self.assertIn("no payable amount", summary["final_blocked_reason"])
        self.assertEqual(self.gateway.orders, {}, "Razorpay is never asked for a zero order")

    def test_the_balance_is_never_negative(self):
        booking = self._ready_without_a_real_advance()
        self._settled_advance(booking, "600.00")
        Payment.objects.create(
            booking=booking, customer=booking.customer, phase=FINAL, amount=D("600.00"), currency="INR",
            status=Payment.Status.CAPTURED,
        )

        self.assertEqual(PaymentCalculationService.remaining_balance(booking), D("0.00"))
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual(summary["amount_due"], D("0.00"))
        self.assertGreaterEqual(summary["amount_due"], 0)

    def test_only_settled_payments_count_as_paid(self):
        for status in Payment.Status.values:
            with self.subTest(status=status):
                booking = self._accepted_booking()
                self._settled_advance(booking, "500.00", status=status)
                expected = D("500.00") if status in ("CAPTURED", "PARTIALLY_REFUNDED") else D("0.00")
                self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), expected)

    def test_a_partial_refund_does_not_unpay_the_advance_but_a_full_one_does(self):
        booking = self._ready_without_a_real_advance()
        advance = self._settled_advance(booking, "500.00", status=Payment.Status.PARTIALLY_REFUNDED)
        self.assertTrue(PaymentCalculationService.is_advance_captured(booking))
        self.assertEqual(self.create_order(booking, FINAL).amount, D("500.00"))

        Payment.objects.filter(pk=advance.pk).update(status=Payment.Status.REFUNDED)
        self.assertFalse(PaymentCalculationService.is_advance_captured(booking))
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), D("0.00"))

    def test_the_request_carries_no_amount(self):
        """create_order takes a booking, a phase and the customer — there is
        nowhere for a browser-supplied amount to go."""
        import inspect

        from apps.payments.services import PaymentOrderService

        parameters = set(inspect.signature(PaymentOrderService.create_order).parameters)
        self.assertEqual(parameters, {"booking", "phase", "customer"})

    def test_a_payment_whose_recorded_amount_has_been_tampered_with_is_refused_and_flagged(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)
        # Someone with database access changes the amount on the Payment row.
        Payment.objects.filter(booking=booking, phase=ADVANCE).update(
            amount=D("1.00"), status=Payment.Status.FAILED
        )

        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)

        self.assertIn("Our team has been notified", str(ctx.exception))
        payment = self.payment_of(booking, ADVANCE)
        self.assertTrue(payment.needs_review)
        self.assertEqual(len(self.gateway.orders), 1, "no second order was opened for the tampered payment")


class SummaryFiguresTests(Part7Mixin, TestCase):
    def test_the_figures_add_up_at_every_stage(self):
        booking = self._accepted_booking()
        stages = []

        stages.append(("accepted", PaymentCalculationService.get_project_summary(booking, viewer=self.customer)))
        self.pay_advance(booking)
        stages.append(
            ("advance paid", PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer))
        )
        booking = self.make_ready(self.start_work(self.fresh(booking)))
        self.pay_final(booking)
        stages.append(
            ("fully paid", PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer))
        )

        expectations = {"accepted": (0, D("0.00")), "advance paid": (50, D("500.00")), "fully paid": (100, D("1000.00"))}
        for name, summary in stages:
            with self.subTest(stage=name):
                percent, paid = expectations[name]
                self.assertEqual(summary["amount_paid"], paid)
                self.assertEqual(summary["amount_paid"] + summary["amount_due"], summary["total_amount"])
                self.assertEqual(summary["percent_paid"], percent)
                self.assertEqual(summary["advance_amount"] + summary["final_amount"], summary["total_amount"])
                self.assertEqual(summary["advance_percent"] + summary["final_percent"], 100)

    def test_money_in_the_summary_is_decimal(self):
        booking = self._accepted_booking()
        summary = PaymentCalculationService.get_project_summary(booking, viewer=self.customer)
        for key in (
            "total_amount", "advance_amount", "final_amount", "amount_paid", "amount_due", "overpaid_amount",
            "amount_refunded",
        ):
            with self.subTest(key=key):
                self.assertIsInstance(summary[key], Decimal)

    def test_fully_paid_needs_both_phases_settled_and_nothing_left_to_pay(self):
        booking = self.booking_ready_for_final()
        self.assertFalse(PaymentCalculationService.is_fully_paid(booking))
        self.pay_final(booking)
        self.assertTrue(PaymentCalculationService.is_fully_paid(booking))

    def test_a_single_payment_of_the_whole_price_is_not_fully_paid_without_both_phases(self):
        booking = self._accepted_booking()
        Payment.objects.create(
            booking=booking, customer=booking.customer, phase=ADVANCE, amount=D("1000.00"), currency="INR",
            status=Payment.Status.CAPTURED,
        )
        self.assertEqual(PaymentCalculationService.remaining_balance(booking), D("0.00"))
        self.assertFalse(PaymentCalculationService.is_fully_paid(booking), "the final phase was never settled")

    def test_the_overpaid_amount_is_the_money_beyond_what_the_payments_are_for(self):
        booking = self._accepted_booking()
        first_order = self.create_order(booking, ADVANCE)
        second_order = self.create_order(booking, ADVANCE)  # same active order: no second one
        self.assertEqual(first_order.id, second_order.id)
        self.verify(first_order, self.checkout(first_order))
        self.assertEqual(PaymentCalculationService.overpaid_amount(booking), D("0.00"))

        # Razorpay captures a second payment against the same order.
        self.webhook("payment.captured", first_order, self.checkout(first_order))

        self.assertEqual(PaymentCalculationService.overpaid_amount(booking), D("500.00"))
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual(summary["amount_paid"], D("500.00"), "the second capture is not counted as paid")
        self.assertEqual(summary["overpaid_amount"], D("500.00"))
        self.assertEqual(
            PaymentTransaction.objects.filter(
                payment_order__payment__booking=booking, status=PaymentTransaction.Status.CAPTURED
            ).count(),
            2,
            "both captures are on record",
        )
