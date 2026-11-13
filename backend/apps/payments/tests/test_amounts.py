# File Path: backend/apps/payments/tests/test_amounts.py
"""
Regression tests for what may be charged and what the summary says
about it: Razorpay's minimum order amount, an unpayable price never
being frozen into an (immutable) snapshot, the payment-state rules that
decide whether Pay is offered, and the "where is the customer in the
two-stage flow" progress fields.
"""

from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from apps.bookings.models import Booking
from apps.payments.models import Payment, ProjectPriceSnapshot
from apps.payments.money import MIN_ORDER_PAISE, split_advance_and_final
from apps.payments.services import PaymentCalculationService, PaymentOrderService

from .test_order_creation import PaymentFixtureMixin

ADVANCE = Payment.Phase.ADVANCE_PAYMENT
FINAL = Payment.Phase.FINAL_PAYMENT
GET_CLIENT = "apps.payments.services.RazorpayClientFactory.get_client"


class ValidatePayableAmountTests(SimpleTestCase):
    def _message(self, amount):
        with self.assertRaises(ValidationError) as caught:
            PaymentCalculationService.validate_payable_amount(Decimal(amount))
        return caught.exception.messages[0]

    def test_the_minimum_is_one_unit_of_the_currency(self):
        self.assertEqual(MIN_ORDER_PAISE, 100)

    def test_zero_is_not_payable(self):
        self.assertEqual(self._message("0"), "This project has no payable amount.")

    def test_a_negative_amount_is_not_payable(self):
        self.assertEqual(self._message("-5.00"), "This project has no payable amount.")

    def test_an_amount_below_the_minimum_is_refused_with_a_clear_message(self):
        self.assertIn("below the minimum", self._message("0.99"))
        self.assertIn("contact support", self._message("0.50"))

    def test_the_minimum_itself_is_payable(self):
        PaymentCalculationService.validate_payable_amount(Decimal("1.00"))

    def test_an_amount_that_rounds_up_to_the_minimum_is_payable(self):
        """Razorpay is sent the rounded paise (money.to_paise), so the
        check is on what would actually be sent: 0.995 rounds half-up to
        1.00 = 100 paise."""
        PaymentCalculationService.validate_payable_amount(Decimal("0.995"))

    def test_an_amount_that_rounds_down_below_the_minimum_is_refused(self):
        self.assertIn("below the minimum", self._message("0.994"))

    def test_an_ordinary_amount_is_payable(self):
        PaymentCalculationService.validate_payable_amount(Decimal("500.00"))


class UnpayablePriceTests(PaymentFixtureMixin, TestCase):
    def _booking_at_price(self, price):
        self.package.starting_price = Decimal(price)
        self.package.save()
        booking = self._accepted_booking()
        return Booking.objects.select_related("package", "status").get(pk=booking.pk)

    def _create(self, booking, phase=ADVANCE):
        return PaymentOrderService.create_order(booking, phase=phase, customer=self.customer)

    def test_a_price_whose_halves_are_below_the_minimum_never_reaches_razorpay(self):
        booking = self._booking_at_price("1.00")  # 0.50 + 0.50
        client = self._mock_razorpay_client()

        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError) as caught:
                self._create(booking)

        self.assertIn("below the minimum", caught.exception.messages[0])
        client.order.create.assert_not_called()

    def test_a_refused_price_leaves_no_snapshot_and_no_payment_behind(self):
        booking = self._booking_at_price("1.00")
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            with self.assertRaises(ValidationError):
                self._create(booking)

        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())
        self.assertFalse(Payment.objects.filter(booking=booking).exists())

    def test_the_summary_says_the_same_thing_before_anyone_clicks(self):
        booking = self._booking_at_price("1.00")
        summary = PaymentCalculationService.get_project_summary(booking, viewer=self.customer)
        self.assertFalse(summary["advance_can_pay"])
        self.assertIn("below the minimum", summary["advance_blocked_reason"])

    def test_both_halves_of_the_split_have_to_clear_the_minimum(self):
        """1.01 splits into 0.51 and 0.50 (half-up): the advance alone
        is fine but the final is not, and the snapshot freezes both."""
        advance, final = split_advance_and_final(Decimal("1.01"))
        self.assertEqual((advance, final), (Decimal("0.51"), Decimal("0.50")))

        booking = self._booking_at_price("1.01")
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            with self.assertRaises(ValidationError):
                self._create(booking)
        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())

    def test_the_smallest_payable_price_works_end_to_end(self):
        booking = self._booking_at_price("2.00")  # 1.00 + 1.00
        client = self._mock_razorpay_client()
        with patch(GET_CLIENT, return_value=client):
            order = self._create(booking)

        self.assertEqual(order.amount_paise, 100)
        self.assertEqual(client.order.create.call_args.kwargs["data"]["amount"], 100)
        self.assertTrue(ProjectPriceSnapshot.objects.filter(booking=booking).exists())

    def test_a_zero_price_is_not_payable(self):
        booking = self._booking_at_price("0.00")
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            with self.assertRaises(ValidationError) as caught:
                self._create(booking)
        self.assertEqual(caught.exception.messages[0], "This project has no payable amount.")
        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())

    def test_correcting_the_price_makes_the_booking_payable_because_nothing_was_frozen(self):
        """The snapshot is immutable, so freezing an unpayable price
        would have made the booking unpayable even after the fix."""
        booking = self._booking_at_price("1.00")
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            with self.assertRaises(ValidationError):
                self._create(booking)

        self.package.starting_price = Decimal("1000.00")
        self.package.save()
        booking = Booking.objects.select_related("package", "status").get(pk=booking.pk)
        with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
            order = self._create(booking)

        self.assertEqual(order.amount, Decimal("500.00"))


class PaymentStateBlockTests(SimpleTestCase):
    """payment_state_block is the one definition of "a new order can't be
    started given where this Payment already is" — used by create_order
    under its row lock and by the summary's can-pay answer."""

    def _block(self, status):
        return PaymentOrderService.payment_state_block(Payment(phase=ADVANCE, status=status))

    def test_no_payment_yet_is_not_blocked(self):
        self.assertIsNone(PaymentOrderService.payment_state_block(None))

    def test_a_captured_phase_is_blocked_as_already_completed(self):
        self.assertIn("already been completed", self._block(Payment.Status.CAPTURED))

    def test_a_partially_refunded_phase_is_still_a_completed_phase(self):
        self.assertIn("already been completed", self._block(Payment.Status.PARTIALLY_REFUNDED))

    def test_a_fully_refunded_phase_says_so_and_points_to_support(self):
        message = self._block(Payment.Status.REFUNDED)
        self.assertIn("was refunded", message)
        self.assertIn("contact support", message)

    def test_an_authorized_payment_is_blocked_while_it_is_being_confirmed(self):
        """The gateway holds an authorized payment for the order and is
        about to capture it; opening checkout again could take a second
        payment for the same phase."""
        self.assertIn("being confirmed", self._block(Payment.Status.AUTHORIZED))

    def test_the_message_names_the_phase(self):
        message = PaymentOrderService.payment_state_block(Payment(phase=FINAL, status=Payment.Status.CAPTURED))
        self.assertIn("Final Payment", message)

    def test_every_status_a_customer_can_retry_from_is_not_blocked(self):
        for status in (
            Payment.Status.CREATED, Payment.Status.FAILED, Payment.Status.VERIFICATION_FAILED,
            Payment.Status.CANCELLED, Payment.Status.EXPIRED,
        ):
            self.assertIsNone(self._block(status), status)

    def test_a_payment_with_an_order_in_flight_is_not_blocked_so_the_customer_can_reopen_it(self):
        for status in (Payment.Status.ORDER_CREATED, Payment.Status.PENDING):
            self.assertIsNone(self._block(status), status)


class PaymentStateGatesCreateOrderTests(PaymentFixtureMixin, TestCase):
    """The summary and create_order must agree for every payment state —
    the property that stops the page offering a Pay button the backend
    then refuses."""

    def test_summary_and_create_order_agree_for_every_payment_status(self):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.CREATED,
        )
        for status in Payment.Status.values:
            Payment.objects.filter(pk=payment.pk).update(status=status)
            summary = PaymentCalculationService.get_project_summary(booking, viewer=self.customer)
            state_block = PaymentOrderService.payment_state_block(Payment.objects.get(pk=payment.pk))
            if state_block:
                self.assertFalse(summary["advance_can_pay"], status)
                self.assertEqual(summary["advance_blocked_reason"], state_block, status)
                with patch(GET_CLIENT, return_value=self._mock_razorpay_client()):
                    with self.assertRaises(ValidationError) as caught:
                        PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)
                self.assertEqual(caught.exception.messages[0], state_block, status)
            else:
                self.assertTrue(summary["advance_can_pay"], status)


class SplitPercentTests(PaymentFixtureMixin, TestCase):
    """The summary labels the two phases from the split's own constant,
    so the page never carries a "50%" of its own that could drift."""

    def test_the_default_split_is_reported_as_fifty_fifty(self):
        summary = PaymentCalculationService.get_project_summary(self._accepted_booking())
        self.assertEqual((summary["advance_percent"], summary["final_percent"]), (50, 50))

    def test_the_percentages_follow_the_constant_that_produced_the_amounts(self):
        booking = self._accepted_booking()
        with patch.object(PaymentCalculationService, "ADVANCE_PERCENT", Decimal("30")):
            summary = PaymentCalculationService.get_project_summary(booking)
        self.assertEqual((summary["advance_percent"], summary["final_percent"]), (30, 70))
        self.assertEqual((summary["advance_amount"], summary["final_amount"]), (Decimal("300.00"), Decimal("700.00")))

    def test_the_two_percentages_always_add_up_to_a_hundred(self):
        booking = self._accepted_booking()
        for percent in ("10", "25", "50", "75", "90"):
            with patch.object(PaymentCalculationService, "ADVANCE_PERCENT", Decimal(percent)):
                summary = PaymentCalculationService.get_project_summary(booking)
            self.assertEqual(summary["advance_percent"] + summary["final_percent"], 100, percent)


class SummaryProgressTests(PaymentFixtureMixin, TestCase):
    """percent_paid / current_phase / current_phase_display — computed
    once, here, from the same settled flags the lifecycle gates use, so
    the page never works out "which step am I on" for itself."""

    def _pay(self, booking, phase, status=Payment.Status.CAPTURED, amount="500.00"):
        return Payment.objects.create(
            booking=booking, customer=self.customer, phase=phase, amount=Decimal(amount),
            currency="INR", status=status,
        )

    def _summary(self, booking):
        return PaymentCalculationService.get_project_summary(booking)

    def test_nothing_paid_yet_means_the_advance_is_next(self):
        summary = self._summary(self._accepted_booking())
        self.assertEqual(summary["percent_paid"], 0)
        self.assertEqual(summary["current_phase"], ADVANCE)
        self.assertEqual(summary["current_phase_display"], "Advance Payment")

    def test_after_the_advance_the_final_is_next(self):
        booking = self._accepted_booking()
        self._pay(booking, ADVANCE)
        summary = self._summary(booking)
        self.assertEqual(summary["percent_paid"], 50)
        self.assertEqual(summary["current_phase"], FINAL)
        self.assertEqual(summary["current_phase_display"], "Final Payment")

    def test_when_both_are_paid_nothing_is_left(self):
        booking = self._accepted_booking()
        self._pay(booking, ADVANCE)
        self._pay(booking, FINAL)
        summary = self._summary(booking)
        self.assertEqual(summary["percent_paid"], 100)
        self.assertIsNone(summary["current_phase"])
        self.assertEqual(summary["current_phase_display"], "Fully paid")
        self.assertEqual(summary["amount_due"], Decimal("0.00"))

    def test_a_partially_refunded_advance_still_counts_as_paid(self):
        booking = self._accepted_booking()
        self._pay(booking, ADVANCE, status=Payment.Status.PARTIALLY_REFUNDED)
        summary = self._summary(booking)
        self.assertEqual(summary["percent_paid"], 50)
        self.assertEqual(summary["current_phase"], FINAL)

    def test_a_fully_refunded_advance_is_unpaid_again(self):
        booking = self._accepted_booking()
        self._pay(booking, ADVANCE, status=Payment.Status.REFUNDED)
        summary = self._summary(booking)
        self.assertEqual(summary["percent_paid"], 0)
        self.assertEqual(summary["current_phase"], ADVANCE)
        self.assertEqual(summary["amount_paid"], Decimal("0.00"))

    def test_an_authorized_or_failed_advance_has_not_been_paid_yet(self):
        booking = self._accepted_booking()
        payment = self._pay(booking, ADVANCE, status=Payment.Status.AUTHORIZED)
        self.assertEqual(self._summary(booking)["current_phase"], ADVANCE)
        Payment.objects.filter(pk=payment.pk).update(status=Payment.Status.FAILED)
        summary = self._summary(booking)
        self.assertEqual(summary["current_phase"], ADVANCE)
        self.assertEqual(summary["percent_paid"], 0)

    def test_the_percentage_is_a_whole_number_even_when_the_split_is_uneven(self):
        """999.99 splits into 500.00 + 499.99 (half-up) — 50.0005 percent
        after the advance, which is shown as 50."""
        self.package.starting_price = Decimal("999.99")
        self.package.save()
        booking = self._accepted_booking()
        advance, final = split_advance_and_final(Decimal("999.99"))
        self.assertEqual((advance, final), (Decimal("500.00"), Decimal("499.99")))

        payment = self._pay(booking, ADVANCE, amount=str(advance))
        summary = self._summary(booking)
        self.assertEqual(summary["percent_paid"], 50)
        self.assertIsInstance(summary["percent_paid"], int)

        self._pay(booking, FINAL, amount=str(final))
        self.assertEqual(self._summary(booking)["percent_paid"], 100)
        self.assertEqual(payment.amount + final, Decimal("999.99"))  # the halves still add up exactly