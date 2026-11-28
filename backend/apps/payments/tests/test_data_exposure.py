# File Path: backend/apps/payments/tests/test_data_exposure.py
"""
Regression tests for who can read what about a payment.

Two rules from the spec and the re-audit, both easy to break quietly:

  * "Developers may only see the payment status information necessary
    for project operations." An assigned developer needs to know whether
    a phase is paid — not the amount, the Razorpay ids, or what a bank
    told the customer.
  * What a customer can read about a failure is written for customers.
    An exception message can name hosts, SQL constraints or amounts the
    gateway reported; those belong in the admin-only audit trail.
"""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import razorpay.errors
import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.payments.models import Payment, PaymentEvent, PaymentOrder
from apps.payments.services import (
    CUSTOMER_ORDER_FAILURE,
    CUSTOMER_VERIFICATION_FAILURE,
    PaymentOrderService,
    PaymentVerificationService,
    WebhookService,
)

from .test_order_creation import VALID_PASSWORD, PaymentFixtureMixin
from .test_verification import _razorpay_payment_entity
from .test_webhooks import _signed_body

User = get_user_model()
ADVANCE = Payment.Phase.ADVANCE_PAYMENT
FINAL = Payment.Phase.FINAL_PAYMENT
GET_CLIENT = "apps.payments.services.RazorpayClientFactory.get_client"

DEVELOPER_STATUS_KEYS = {"phase", "phase_display", "status", "status_display", "is_paid", "captured_at"}
DEVELOPER_SUMMARY_KEYS = {
    "booking_id", "advance_payment_status", "final_payment_status", "is_advance_captured", "is_final_captured",
    # Part 7: where the project's money stands, and whether work may begin.
    # Still nothing about amounts, payment ids, failures or a review.
    "project_payment_status", "project_payment_status_display", "work_eligible",
}
# Part 7 added the state a payment is shown in (the backend's decision).
CUSTOMER_STATUS_KEYS = DEVELOPER_STATUS_KEYS | {
    "id", "amount", "currency", "created_at", "updated_at", "failure_reason", "display_state", "display_state_display",
}
CUSTOMER_SUMMARY_KEYS = DEVELOPER_SUMMARY_KEYS | {
    "has_snapshot", "total_amount", "currency", "advance_amount", "final_amount", "advance_percent", "final_percent",
    "amount_paid", "amount_due",
    "percent_paid", "current_phase", "current_phase_display", "advance_payment_id", "final_payment_id",
    "gateway_enabled", "advance_can_pay", "advance_blocked_reason", "final_can_pay", "final_blocked_reason",
    # Part 7: overpayment / refund figures, per-phase display states, the
    # fully-paid flag, whether a review is open, and the completion hint.
    "overpaid_amount", "amount_refunded", "is_fully_paid", "advance_state", "advance_state_display",
    "final_state", "final_state_display", "needs_review", "completes_on_delivery",
}


class PaymentVisibilityByRoleTests(PaymentFixtureMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.payment = Payment.objects.create(
            booking=self.booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.FAILED,
            failure_code="BAD_REQUEST_ERROR", failure_reason="Your card was declined by the bank.",
        )

    def _status(self, user, phase="advance"):
        self.client.force_authenticate(user)
        return self.client.get(reverse(f"payments:{phase}-status", args=[self.booking.id]))

    def _summary(self, user):
        self.client.force_authenticate(user)
        return self.client.get(reverse("payments:summary", args=[self.booking.id]))

    # --- the assigned developer -------------------------------------

    def test_developer_status_carries_only_the_paid_state(self):
        response = self._status(self.developer)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(response.data), DEVELOPER_STATUS_KEYS)

    def test_developer_never_sees_a_failure_reason_amount_or_payment_id(self):
        response = self._status(self.developer)
        text = str(response.data)
        self.assertNotIn("declined by the bank", text)
        self.assertNotIn("BAD_REQUEST_ERROR", text)
        self.assertNotIn("500", text)
        self.assertNotIn(str(self.payment.id), text)

    def test_developer_status_still_says_whether_the_phase_is_paid(self):
        self.assertFalse(self._status(self.developer).data["is_paid"])
        Payment.objects.filter(pk=self.payment.pk).update(status=Payment.Status.CAPTURED)
        self.assertTrue(self._status(self.developer).data["is_paid"])
        Payment.objects.filter(pk=self.payment.pk).update(status=Payment.Status.PARTIALLY_REFUNDED)
        self.assertTrue(self._status(self.developer).data["is_paid"])

    def test_developer_status_for_a_phase_with_no_payment_is_empty_not_an_error(self):
        response = self._status(self.developer, phase="final")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data)

    def test_developer_summary_carries_only_what_the_lifecycle_gates_need(self):
        response = self._summary(self.developer)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(response.data), DEVELOPER_SUMMARY_KEYS)

    def test_developer_summary_has_no_amounts_or_gateway_state(self):
        data = self._summary(self.developer).data
        for hidden in ("total_amount", "advance_amount", "amount_paid", "amount_due", "currency",
                       "advance_payment_id", "gateway_enabled", "advance_can_pay", "advance_blocked_reason"):
            self.assertNotIn(hidden, data)

    def test_developer_summary_still_reports_which_phases_are_paid(self):
        Payment.objects.filter(pk=self.payment.pk).update(status=Payment.Status.CAPTURED)
        data = self._summary(self.developer).data
        self.assertTrue(data["is_advance_captured"])
        self.assertFalse(data["is_final_captured"])
        self.assertEqual(data["advance_payment_status"], "CAPTURED")

    def test_a_developer_who_is_not_assigned_cannot_see_the_payment_at_all(self):
        stranger = User.objects.create_user(
            username="pay_dev2", email="pay_dev2@example.com", password=VALID_PASSWORD,
            role="DEVELOPER", is_active=True, is_email_verified=True,
        )
        self.assertEqual(self._status(stranger).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self._summary(stranger).status_code, status.HTTP_404_NOT_FOUND)

    # --- the customer and the admin still get the whole picture -------

    def test_customer_status_is_unchanged(self):
        response = self._status(self.customer)
        self.assertEqual(set(response.data), CUSTOMER_STATUS_KEYS)
        self.assertEqual(response.data["failure_reason"], "Your card was declined by the bank.")
        self.assertEqual(Decimal(response.data["amount"]), Decimal("500.00"))

    def test_admin_status_is_the_full_shape_too(self):
        self.assertEqual(set(self._status(self.admin).data), CUSTOMER_STATUS_KEYS)

    def test_customer_summary_is_the_full_shape(self):
        self.assertEqual(set(self._summary(self.customer).data), CUSTOMER_SUMMARY_KEYS)

    def test_admin_summary_is_the_full_shape(self):
        self.assertEqual(set(self._summary(self.admin).data), CUSTOMER_SUMMARY_KEYS)

    def test_is_paid_on_the_customer_status_follows_the_settled_statuses(self):
        for payment_status, expected in (
            (Payment.Status.CAPTURED, True),
            (Payment.Status.PARTIALLY_REFUNDED, True),
            (Payment.Status.REFUNDED, False),
            (Payment.Status.AUTHORIZED, False),
            (Payment.Status.FAILED, False),
        ):
            Payment.objects.filter(pk=self.payment.pk).update(status=payment_status)
            self.assertEqual(self._status(self.customer).data["is_paid"], expected, payment_status)


class WhoCanBeOfferedPayTests(PaymentFixtureMixin, APITestCase):
    """The summary tells the page whether to show a Pay button. Only the
    booking's own customer can pay, so it must not say yes to anyone else
    — an admin viewing the project used to be offered a button the
    backend then refused."""

    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()

    def _summary(self, user):
        self.client.force_authenticate(user)
        return self.client.get(reverse("payments:summary", args=[self.booking.id])).data

    def test_the_customer_is_offered_the_advance_payment(self):
        data = self._summary(self.customer)
        self.assertTrue(data["advance_can_pay"])
        self.assertIsNone(data["advance_blocked_reason"])

    def test_an_admin_is_told_why_they_cannot_pay(self):
        data = self._summary(self.admin)
        self.assertFalse(data["advance_can_pay"])
        self.assertEqual(
            data["advance_blocked_reason"], "Only the customer who booked this project can make payments."
        )
        self.assertFalse(data["final_can_pay"])

    def test_the_service_default_without_a_viewer_is_unchanged(self):
        """Callers that don't pass a viewer (the existing tests, scripts)
        get the booking-state answer, as before."""
        from apps.payments.services import PaymentCalculationService

        self.assertTrue(PaymentCalculationService.get_project_summary(self.booking)["advance_can_pay"])


class OrderFailureReasonTests(PaymentFixtureMixin, TestCase):
    def _create(self, booking):
        return PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)

    def test_a_gateway_failure_shows_the_customer_a_fixed_sentence_only(self):
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        leaky = "HTTPSConnectionPool(host='api.razorpay.com', port=443): Max retries exceeded (10.0.0.5)"
        client.order.create.side_effect = requests.exceptions.ConnectionError(leaky)

        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                self._create(booking)

        payment = Payment.objects.get(booking=booking, phase=ADVANCE)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(payment.failure_reason, CUSTOMER_ORDER_FAILURE)
        self.assertNotIn("razorpay.com", payment.failure_reason)
        self.assertNotIn("10.0.0.5", payment.failure_reason)

    def test_the_technical_detail_is_kept_for_admins_in_the_audit_trail(self):
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        client.order.create.side_effect = requests.exceptions.ConnectionError("connection dropped (10.0.0.5)")

        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                self._create(booking)

        event = PaymentEvent.objects.get(
            payment__booking=booking, event_type=PaymentEvent.EventType.FAILED, description="Razorpay order creation failed."
        )
        self.assertIn("connection dropped (10.0.0.5)", event.metadata["error"])
        self.assertIn("ConnectionError", event.metadata["error"])

    def test_an_unexpected_exception_is_not_swallowed_and_not_shown(self):
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        client.order.create.side_effect = RuntimeError("relation \"payments_paymentorder\" does not exist")

        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(RuntimeError):
                self._create(booking)

        payment = Payment.objects.get(booking=booking, phase=ADVANCE)
        self.assertEqual(payment.failure_reason, CUSTOMER_ORDER_FAILURE)

    def test_a_very_long_exception_is_clipped_in_the_audit_trail(self):
        booking = self._accepted_booking()
        client = self._mock_razorpay_client()
        client.order.create.side_effect = requests.exceptions.ConnectionError("x" * 5000)

        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                self._create(booking)

        event = PaymentEvent.objects.get(payment__booking=booking, description="Razorpay order creation failed.")
        self.assertLessEqual(len(event.metadata["error"]), 500)


class VerificationFailureReasonTests(PaymentFixtureMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.payment = Payment.objects.create(
            booking=self.booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        self.order = PaymentOrder.objects.create(
            payment=self.payment, razorpay_order_id="order_MOCKED123", amount=Decimal("500.00"),
            amount_paise=50000, currency="INR", receipt="expose-receipt-1", status=PaymentOrder.Status.CREATED,
        )

    def _verify(self, *, signature_raises=False, entity=None, signature="a-signature"):
        client = MagicMock()
        if signature_raises:
            client.utility.verify_payment_signature.side_effect = razorpay.errors.SignatureVerificationError("bad")
        client.payment.fetch.return_value = entity or _razorpay_payment_entity()
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                PaymentVerificationService.verify_payment(
                    self.order.id, razorpay_order_id="order_MOCKED123", razorpay_payment_id="pay_MOCKED456",
                    razorpay_signature=signature, customer=self.customer,
                )
        self.payment.refresh_from_db()

    def test_a_bad_signature_shows_the_fixed_verification_sentence(self):
        self._verify(signature_raises=True)
        self.assertEqual(self.payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertEqual(self.payment.failure_reason, CUSTOMER_VERIFICATION_FAILURE)

    def test_a_non_ascii_signature_is_a_recorded_failure_not_a_crash(self):
        """The SDK's constant-time compare raises TypeError on non-ASCII
        text — a forged signature must be a clean refusal."""
        client = MagicMock()
        client.utility.verify_payment_signature.side_effect = TypeError("comparing strings with non-ASCII characters")
        client.payment.fetch.return_value = _razorpay_payment_entity()
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError):
                PaymentVerificationService.verify_payment(
                    self.order.id, razorpay_order_id="order_MOCKED123", razorpay_payment_id="pay_MOCKED456",
                    razorpay_signature="é" * 64, customer=self.customer,
                )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.VERIFICATION_FAILED)
        client.utility.verify_payment_signature.assert_not_called()  # never reached the SDK

    def test_an_amount_mismatch_never_shows_the_customer_the_numbers(self):
        self._verify(entity=_razorpay_payment_entity(amount=99999))

        self.assertEqual(self.payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertEqual(self.payment.failure_reason, CUSTOMER_VERIFICATION_FAILURE)
        self.assertNotIn("99999", self.payment.failure_reason)
        self.assertNotIn("paise", self.payment.failure_reason)

    def test_an_amount_mismatch_is_put_in_front_of_an_admin(self):
        self._verify(entity=_razorpay_payment_entity(amount=99999))

        self.assertTrue(self.payment.needs_review)
        self.assertIn("Amount mismatch", self.payment.review_reason)
        failure = PaymentEvent.objects.get(payment=self.payment, event_type=PaymentEvent.EventType.VERIFICATION_FAILED)
        self.assertIn("99999", failure.description)  # the detail is in the audit trail
        self.assertTrue(
            PaymentEvent.objects.filter(
                payment=self.payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH
            ).exists()
        )

    def test_a_currency_mismatch_is_handled_the_same_way(self):
        self._verify(entity=_razorpay_payment_entity(currency="USD"))

        self.assertEqual(self.payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertEqual(self.payment.failure_reason, CUSTOMER_VERIFICATION_FAILURE)
        self.assertTrue(self.payment.needs_review)
        self.assertIn("Currency mismatch", self.payment.review_reason)

    def test_a_bad_signature_alone_does_not_flag_a_review(self):
        """A wrong signature is a rejected request, not a discrepancy
        between the books and Razorpay."""
        self._verify(signature_raises=True)
        self.assertFalse(self.payment.needs_review)

    def test_the_customer_api_shows_the_fixed_sentence_after_a_mismatch(self):
        self._verify(entity=_razorpay_payment_entity(amount=99999))

        self.client.force_authenticate(self.customer)
        response = self.client.get(reverse("payments:advance-status", args=[self.booking.id]))
        self.assertEqual(response.data["failure_reason"], CUSTOMER_VERIFICATION_FAILURE)
        self.assertNotIn("99999", str(response.data))
        self.assertNotIn("needs_review", response.data)  # the review marker is an admin concept

    def test_the_customer_api_never_exposes_the_review_marker(self):
        self._verify(entity=_razorpay_payment_entity(amount=99999))
        self.client.force_authenticate(self.customer)
        history = self.client.get(reverse("payments:history")).data["results"][0]
        self.assertNotIn("needs_review", history)
        self.assertNotIn("review_reason", history)

    def test_a_transient_lookup_failure_leaves_the_status_alone_and_hides_the_error(self):
        client = MagicMock()
        client.payment.fetch.side_effect = requests.exceptions.ConnectionError("dns failure for api.razorpay.com")
        with patch(GET_CLIENT, return_value=client):
            with self.assertRaises(ValidationError) as caught:
                PaymentVerificationService.verify_payment(
                    self.order.id, razorpay_order_id="order_MOCKED123", razorpay_payment_id="pay_MOCKED456",
                    razorpay_signature="a-signature", customer=self.customer,
                )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.ORDER_CREATED)
        self.assertEqual(self.payment.failure_reason, "")
        self.assertNotIn("razorpay.com", caught.exception.messages[0])
        event = PaymentEvent.objects.get(payment=self.payment, description__startswith="Could not fetch payment details")
        self.assertIn("dns failure for api.razorpay.com", event.metadata["error"])  # for admins, in metadata
        self.assertNotIn("dns failure", event.description)


class WebhookFailureReasonTests(PaymentFixtureMixin, TestCase):
    """Razorpay's own error_description is written for the customer
    ("Your payment was declined by the bank"), which is why — unlike an
    exception message — it may be stored where the customer can read it."""

    def _failed_payload(self, **entity_overrides):
        entity = {
            "id": "pay_FAILED1", "order_id": "order_FAILCASE",
            "error_code": "BAD_REQUEST_ERROR", "error_description": "Your payment was declined by the bank.",
        }
        entity.update(entity_overrides)
        return {"event": "payment.failed", "payload": {"payment": {"entity": entity}}}

    def _make_order(self):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        PaymentOrder.objects.create(
            payment=payment, razorpay_order_id="order_FAILCASE", amount=Decimal("500.00"),
            amount_paise=50000, currency="INR", receipt="wh-expose-fail", status=PaymentOrder.Status.CREATED,
        )
        return payment

    def _deliver(self, payload, event_id="evt_fail_expose"):
        body, signature = _signed_body(payload)
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id=event_id)

    def test_razorpays_customer_facing_reason_is_stored(self):
        payment = self._make_order()
        self._deliver(self._failed_payload())
        payment.refresh_from_db()
        self.assertEqual(payment.failure_reason, "Your payment was declined by the bank.")
        self.assertEqual(payment.failure_code, "BAD_REQUEST_ERROR")

    def test_an_overlong_reason_is_clipped_to_the_column(self):
        payment = self._make_order()
        self._deliver(self._failed_payload(error_description="x" * 1000, error_code="C" * 200))
        payment.refresh_from_db()
        self.assertLessEqual(len(payment.failure_reason), Payment._meta.get_field("failure_reason").max_length)
        self.assertLessEqual(len(payment.failure_code), Payment._meta.get_field("failure_code").max_length)
        self.assertEqual(payment.status, Payment.Status.FAILED)

    def test_a_missing_reason_is_stored_as_empty_not_none(self):
        payment = self._make_order()
        self._deliver(self._failed_payload(error_description=None, error_code=None))
        payment.refresh_from_db()
        self.assertEqual(payment.failure_reason, "")
        self.assertEqual(payment.failure_code, "")

    def test_a_late_failure_for_a_superseded_order_does_not_fail_the_retry(self):
        """The customer retried: a payment.failed for the *old* order says
        nothing about the new attempt."""
        payment = self._make_order()
        old_order = payment.orders.get()
        old_order.status = PaymentOrder.Status.CANCELLED
        old_order.save(update_fields=["status"])
        PaymentOrder.objects.create(
            payment=payment, razorpay_order_id="order_RETRY", amount=Decimal("500.00"),
            amount_paise=50000, currency="INR", receipt="wh-expose-retry", status=PaymentOrder.Status.CREATED,
        )

        self._deliver(self._failed_payload())  # for order_FAILCASE, the old one

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)
        self.assertEqual(payment.failure_reason, "")
