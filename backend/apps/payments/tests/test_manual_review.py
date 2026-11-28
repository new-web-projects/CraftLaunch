# File Path: backend/apps/payments/tests/test_manual_review.py
"""
Regression tests for the manual-review foundation: how a payment ends up
flagged for an admin, how it is cleared, how it is checked against
Razorpay (by an admin, and on a schedule), and the guarantees about the
ledger itself — audit events cannot be rewritten, and the Django admin
is a viewer.

The rule behind all of it, from the spec: the books and Razorpay may
disagree in ways code must not resolve on its own, so the code records
what it found and a person decides. Nothing here ever changes a
payment's status or amount.
"""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.payments.models import (
    Payment,
    PaymentEvent,
    PaymentOrder,
    PaymentTransaction,
    Refund,
    WebhookEvent,
)
from apps.payments.services import (
    PaymentEventService,
    PaymentVerificationService,
    ReconciliationService,
    WebhookService,
)

from .test_order_creation import VALID_PASSWORD, PaymentFixtureMixin
from .test_verification import _razorpay_payment_entity
from .test_webhooks import _payment_captured_payload, _signed_body

User = get_user_model()
ADVANCE = Payment.Phase.ADVANCE_PAYMENT
GET_CLIENT = "apps.payments.services.RazorpayClientFactory.get_client"


class ReviewFixtureMixin(PaymentFixtureMixin):
    """Helpers for building a payment in a given state with a chain of
    Razorpay orders behind it."""

    def make_payment(self, status=Payment.Status.ORDER_CREATED, *, customer=None, amount="500.00"):
        customer = customer or self.customer
        booking = self._accepted_booking(customer=customer)
        return Payment.objects.create(
            booking=booking, customer=customer, phase=ADVANCE, amount=Decimal(amount), currency="INR", status=status,
        )

    def make_order(self, payment, razorpay_id, status=PaymentOrder.Status.CREATED, *, paise=50000):
        return PaymentOrder.objects.create(
            payment=payment, razorpay_order_id=razorpay_id, amount=Decimal(paise) / 100, amount_paise=paise,
            currency="INR", receipt=f"receipt-{razorpay_id}", status=status,
        )

    def make_transaction(self, order, razorpay_payment_id, status=PaymentTransaction.Status.CAPTURED):
        return PaymentTransaction.objects.create(
            payment_order=order, razorpay_payment_id=razorpay_payment_id, status=status,
        )

    @staticmethod
    def razorpay_says(**order_statuses):
        """A mock client whose order.fetch reports the given status for each order id."""
        client = MagicMock()
        client.order.fetch.side_effect = lambda order_id: {"id": order_id, "status": order_statuses[order_id]}
        return client

    def reload(self, payment):
        payment.refresh_from_db()
        return payment

    def mismatches(self, payment):
        return PaymentEvent.objects.filter(
            payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH
        )


class FlaggingTests(ReviewFixtureMixin, TestCase):
    """Every situation the spec calls a mismatch ends up flagged, with an
    event that says what happened — and the history is left as it was."""

    def _double_paid(self):
        payment = self.make_payment(Payment.Status.CAPTURED)
        first = self.make_order(payment, "order_FIRST", PaymentOrder.Status.PAID)
        self.make_transaction(first, "pay_FIRST")
        self.make_order(payment, "order_SECOND", PaymentOrder.Status.CANCELLED)
        return payment

    def _deliver_capture(self, order_id, payment_id, *, event_id, **overrides):
        body, signature = _signed_body(_payment_captured_payload(order_id=order_id, payment_id=payment_id, **overrides))
        return WebhookService.process_webhook(raw_body=body, signature=signature, event_id=event_id)

    def test_a_second_capture_for_an_already_paid_phase_is_flagged_by_the_webhook(self):
        payment = self._double_paid()
        self._deliver_capture("order_SECOND", "pay_SECOND", event_id="evt_dup_1")

        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertIn("charged twice", payment.review_reason)
        self.assertEqual(self.mismatches(payment).count(), 1)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)  # nothing rewritten

    def test_a_second_capture_is_flagged_by_the_verify_endpoint_path_too(self):
        payment = self._double_paid()
        second = payment.orders.get(razorpay_order_id="order_SECOND")
        client = MagicMock()
        client.payment.fetch.return_value = _razorpay_payment_entity(id="pay_SECOND", order_id="order_SECOND")
        with patch(GET_CLIENT, return_value=client):
            PaymentVerificationService.verify_payment(
                second.id, razorpay_order_id="order_SECOND", razorpay_payment_id="pay_SECOND",
                razorpay_signature="sig", customer=self.customer,
            )
        self.assertTrue(self.reload(payment).needs_review)

    def test_the_same_capture_delivered_again_is_not_a_second_charge(self):
        payment = self._double_paid()
        self._deliver_capture("order_FIRST", "pay_FIRST", event_id="evt_same_1")
        self._deliver_capture("order_FIRST", "pay_FIRST", event_id="evt_same_2")  # same Razorpay payment
        self.assertFalse(self.reload(payment).needs_review)

    def test_a_webhook_amount_that_does_not_match_the_order_is_flagged_and_not_applied(self):
        payment = self.make_payment()
        self.make_order(payment, "order_MOCKED123")
        self._deliver_capture("order_MOCKED123", "pay_X", event_id="evt_amt", amount=99999)

        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)
        self.assertEqual(self.mismatches(payment).count(), 1)
        self.assertFalse(PaymentTransaction.objects.filter(razorpay_payment_id="pay_X").exists())

    def test_a_webhook_currency_that_does_not_match_the_order_is_flagged_and_not_applied(self):
        payment = self.make_payment()
        self.make_order(payment, "order_MOCKED123")
        self._deliver_capture("order_MOCKED123", "pay_X", event_id="evt_cur", currency="USD")

        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)
        self.assertIn("currency", payment.review_reason.lower())

    def test_a_webhook_that_asks_for_an_illegal_status_move_is_flagged_and_ignored(self):
        payment = self.make_payment(Payment.Status.CREATED)  # CREATED -> CAPTURED is not an edge
        self.make_order(payment, "order_MOCKED123")
        self._deliver_capture("order_MOCKED123", "pay_X", event_id="evt_edge")

        payment = self.reload(payment)
        self.assertEqual(payment.status, Payment.Status.CREATED)
        self.assertTrue(payment.needs_review)
        self.assertIn("invalid transition", payment.review_reason)

    def test_flagging_does_not_touch_updated_at_which_order_claims_depend_on(self):
        payment = self.make_payment()
        self.make_order(payment, "order_MOCKED123")
        before = self.reload(payment).updated_at

        self._deliver_capture("order_MOCKED123", "pay_X", event_id="evt_clock", amount=99999)

        self.assertEqual(self.reload(payment).updated_at, before)

    def test_a_clean_capture_is_never_flagged(self):
        payment = self.make_payment()
        self.make_order(payment, "order_MOCKED123")
        self._deliver_capture("order_MOCKED123", "pay_X", event_id="evt_ok")

        payment = self.reload(payment)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertFalse(payment.needs_review)
        self.assertEqual(payment.review_reason, "")

    def test_the_review_reason_and_audit_text_are_clipped_to_their_columns(self):
        """A webhook field is gateway-controlled text; on PostgreSQL an
        over-long value is a DataError, not a truncation."""
        payment = self.make_payment()
        self.make_order(payment, "order_MOCKED123")
        self._deliver_capture("order_MOCKED123", "pay_X", event_id="evt_long", amount="9" * 1000)

        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertLessEqual(len(payment.review_reason), Payment._meta.get_field("review_reason").max_length)
        description = self.mismatches(payment).get().description
        self.assertLessEqual(len(description), PaymentEvent._meta.get_field("description").max_length)


class ResolveReviewTests(ReviewFixtureMixin, TestCase):
    def _flagged(self):
        payment = self.make_payment(Payment.Status.CAPTURED)
        Payment.objects.filter(pk=payment.pk).update(needs_review=True, review_reason="Something disagreed.")
        return self.reload(payment)

    def test_resolving_clears_the_flag_and_the_reason(self):
        payment = self._flagged()
        resolved = ReconciliationService.resolve_review(payment, admin=self.admin, note="Refunded the duplicate.")
        self.assertFalse(resolved.needs_review)
        self.assertEqual(resolved.review_reason, "")
        self.assertFalse(self.reload(payment).needs_review)

    def test_resolving_is_an_audited_event_with_who_and_why(self):
        payment = self._flagged()
        ReconciliationService.resolve_review(payment, admin=self.admin, note="  Refunded the duplicate.  ")

        event = PaymentEvent.objects.get(payment=payment, event_type=PaymentEvent.EventType.REVIEW_RESOLVED)
        self.assertEqual(event.actor, self.admin)
        self.assertEqual(event.metadata, {"note": "Refunded the duplicate."})
        self.assertIn("Refunded the duplicate.", event.description)

    def test_a_note_is_required(self):
        payment = self._flagged()
        for note in ("", "   ", None):
            with self.assertRaises(ValidationError):
                ReconciliationService.resolve_review(payment, admin=self.admin, note=note)
        self.assertTrue(self.reload(payment).needs_review)
        self.assertFalse(PaymentEvent.objects.filter(event_type=PaymentEvent.EventType.REVIEW_RESOLVED).exists())

    def test_a_payment_that_is_not_flagged_cannot_be_resolved(self):
        payment = self.make_payment(Payment.Status.CAPTURED)
        with self.assertRaises(ValidationError):
            ReconciliationService.resolve_review(payment, admin=self.admin, note="Nothing to resolve.")

    def test_resolving_twice_fails_the_second_time(self):
        payment = self._flagged()
        ReconciliationService.resolve_review(payment, admin=self.admin, note="Done.")
        with self.assertRaises(ValidationError):
            ReconciliationService.resolve_review(payment, admin=self.admin, note="Done again.")
        self.assertEqual(
            PaymentEvent.objects.filter(payment=payment, event_type=PaymentEvent.EventType.REVIEW_RESOLVED).count(), 1
        )

    def test_resolving_touches_nothing_financial(self):
        payment = self._flagged()
        ReconciliationService.resolve_review(payment, admin=self.admin, note="Checked.")
        payment = self.reload(payment)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.amount, Decimal("500.00"))

    def test_the_flag_can_be_raised_again_after_it_was_resolved(self):
        payment = self.make_payment()
        order = self.make_order(payment, "order_MOCKED123")
        Payment.objects.filter(pk=payment.pk).update(needs_review=True, review_reason="x")
        ReconciliationService.resolve_review(self.reload(payment), admin=self.admin, note="Fine.")

        body, signature = _signed_body(_payment_captured_payload(order_id=order.razorpay_order_id, amount=1))
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id="evt_again")
        self.assertTrue(self.reload(payment).needs_review)


class ReconcileTests(ReviewFixtureMixin, TestCase):
    def test_a_paid_retired_order_behind_a_newer_live_one_is_a_match(self):
        """The customer paid the first order from a window they left open
        after retrying. Razorpay says one order is paid; internally the
        payment is paid. Comparing only the newest order would call this
        a mismatch."""
        payment = self.make_payment(Payment.Status.CAPTURED)
        self.make_order(payment, "order_OLD", PaymentOrder.Status.PAID)
        self.make_order(payment, "order_NEW", PaymentOrder.Status.CREATED)
        client = self.razorpay_says(order_OLD="paid", order_NEW="created")

        with patch(GET_CLIENT, return_value=client):
            result = ReconciliationService.reconcile(payment)

        self.assertEqual(result["status"], "match")
        self.assertTrue(result["match"])
        self.assertFalse(self.reload(payment).needs_review)
        self.assertEqual(client.order.fetch.call_count, 2)  # every order was checked

    def test_razorpay_paid_but_internally_unpaid_is_flagged(self):
        """The case a missed webhook leaves behind: money received, our
        books say failed."""
        payment = self.make_payment(Payment.Status.FAILED)
        self.make_order(payment, "order_ONE", PaymentOrder.Status.CANCELLED)
        client = self.razorpay_says(order_ONE="paid")

        with patch(GET_CLIENT, return_value=client):
            result = ReconciliationService.reconcile(payment, actor=self.admin)

        self.assertEqual(result["status"], "mismatch")
        self.assertFalse(result["match"])
        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.status, Payment.Status.FAILED)  # never auto-corrected
        self.assertEqual(self.mismatches(payment).get().actor, self.admin)

    def test_internally_paid_but_razorpay_unpaid_is_flagged(self):
        payment = self.make_payment(Payment.Status.CAPTURED)
        self.make_order(payment, "order_ONE", PaymentOrder.Status.PAID)
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_ONE="created")):
            result = ReconciliationService.reconcile(payment)
        self.assertFalse(result["match"])
        self.assertTrue(self.reload(payment).needs_review)

    def test_two_paid_orders_for_one_payment_is_a_double_charge_and_is_flagged(self):
        payment = self.make_payment(Payment.Status.CAPTURED)
        self.make_order(payment, "order_A", PaymentOrder.Status.PAID)
        self.make_order(payment, "order_B", PaymentOrder.Status.CANCELLED)
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_A="paid", order_B="paid")):
            result = ReconciliationService.reconcile(payment)

        self.assertEqual(result["status"], "mismatch")
        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertIn("more than once", payment.review_reason)

    def test_a_refunded_payment_is_still_a_match_because_the_order_stays_paid_on_razorpay(self):
        for internal in (Payment.Status.REFUNDED, Payment.Status.PARTIALLY_REFUNDED):
            payment = self.make_payment(internal, customer=self.customer if internal == Payment.Status.REFUNDED else self.other_customer)
            self.make_order(payment, f"order_{internal}", PaymentOrder.Status.PAID)
            with patch(GET_CLIENT, return_value=self.razorpay_says(**{f"order_{internal}": "paid"})):
                result = ReconciliationService.reconcile(payment)
            self.assertTrue(result["match"], internal)
            self.assertFalse(self.reload(payment).needs_review, internal)

    def test_an_unpaid_payment_with_an_unpaid_order_is_a_match(self):
        payment = self.make_payment(Payment.Status.ORDER_CREATED)
        self.make_order(payment, "order_ONE")
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_ONE="attempted")):
            self.assertTrue(ReconciliationService.reconcile(payment)["match"])

    def test_a_failed_lookup_is_neither_a_match_nor_a_mismatch_and_flags_nothing(self):
        payment = self.make_payment(Payment.Status.CAPTURED)
        self.make_order(payment, "order_ONE", PaymentOrder.Status.PAID)
        client = MagicMock()
        client.order.fetch.side_effect = requests.exceptions.ConnectionError("dns failure for api.razorpay.com")

        with patch(GET_CLIENT, return_value=client):
            result = ReconciliationService.reconcile(payment, actor=self.admin)

        self.assertEqual(result["status"], "fetch_failed")
        self.assertIsNone(result["match"])
        self.assertFalse(self.reload(payment).needs_review)
        event = self.mismatches(payment).get()
        self.assertNotIn("dns failure", event.description)  # raw error text only in the admin-only metadata
        self.assertIn("dns failure", event.metadata["error"])

    def test_a_payment_with_no_order_has_nothing_to_compare(self):
        payment = self.make_payment(Payment.Status.CREATED)
        result = ReconciliationService.reconcile(payment)
        self.assertEqual(result, {"status": "no_order", "match": None, "findings": []})

    def test_a_match_is_logged_by_default_and_silent_when_asked(self):
        payment = self.make_payment(Payment.Status.ORDER_CREATED)
        self.make_order(payment, "order_ONE")
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_ONE="created")):
            ReconciliationService.reconcile(payment, log_match=False)
            self.assertFalse(
                PaymentEvent.objects.filter(event_type=PaymentEvent.EventType.RECONCILIATION_OK).exists()
            )
            ReconciliationService.reconcile(payment)
        self.assertEqual(
            PaymentEvent.objects.filter(payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_OK).count(), 1
        )

    def test_only_a_bounded_number_of_orders_is_checked_per_call(self):
        payment = self.make_payment(Payment.Status.ORDER_CREATED)
        statuses = {}
        for n in range(ReconciliationService.MAX_ORDERS_CHECKED + 5):
            live = n == ReconciliationService.MAX_ORDERS_CHECKED + 4  # one live order: the newest
            self.make_order(
                payment, f"order_{n}", PaymentOrder.Status.CREATED if live else PaymentOrder.Status.CANCELLED
            )
            statuses[f"order_{n}"] = "created"
        client = self.razorpay_says(**statuses)

        with patch(GET_CLIENT, return_value=client):
            ReconciliationService.reconcile(payment)

        self.assertEqual(client.order.fetch.call_count, ReconciliationService.MAX_ORDERS_CHECKED)

    def test_the_newest_orders_are_the_ones_checked(self):
        payment = self.make_payment(Payment.Status.ORDER_CREATED)
        self.make_order(payment, "order_ancient", PaymentOrder.Status.CANCELLED)
        for n in range(ReconciliationService.MAX_ORDERS_CHECKED - 1):
            self.make_order(payment, f"order_cancelled_{n}", PaymentOrder.Status.CANCELLED)
        self.make_order(payment, "order_live")
        PaymentOrder.objects.filter(razorpay_order_id="order_ancient").update(created_at=timezone.now() - timedelta(days=30))
        client = MagicMock()
        client.order.fetch.side_effect = lambda order_id: {"id": order_id, "status": "created"}

        with patch(GET_CLIENT, return_value=client):
            ReconciliationService.reconcile(payment)

        asked = {call.args[0] for call in client.order.fetch.call_args_list}
        self.assertIn("order_live", asked)
        self.assertNotIn("order_ancient", asked)


class AdminPaymentsAPITests(ReviewFixtureMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.payment = self.make_payment(Payment.Status.CAPTURED)
        self.order = self.make_order(self.payment, "order_API", PaymentOrder.Status.PAID)
        self.txn = self.make_transaction(self.order, "pay_API")
        Refund.objects.create(
            payment_transaction=self.txn, razorpay_refund_id="rfnd_API", amount=Decimal("100.00"),
            status=Refund.Status.PROCESSED,
        )
        PaymentEventService.log(payment=self.payment, event_type=PaymentEvent.EventType.CAPTURED, description="Captured.")
        self.detail_url = reverse("payments:admin-payment-detail", args=[self.payment.id])
        self.reconcile_url = reverse("payments:admin-payment-reconcile", args=[self.payment.id])
        self.resolve_url = reverse("payments:admin-payment-resolve-review", args=[self.payment.id])

    # --- who may use them ---------------------------------------------

    def test_customers_and_developers_get_403_on_every_admin_payment_endpoint(self):
        for user in (self.customer, self.developer):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(self.detail_url).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.post(self.reconcile_url).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                self.client.post(self.resolve_url, {"note": "x"}, format="json").status_code, status.HTTP_403_FORBIDDEN
            )

    def test_anonymous_callers_are_refused(self):
        for response in (
            self.client.get(self.detail_url),
            self.client.post(self.reconcile_url),
            self.client.post(self.resolve_url, {"note": "x"}, format="json"),
        ):
            self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_an_unknown_payment_is_a_404(self):
        self.client.force_authenticate(self.admin)
        ghost = "00000000-0000-0000-0000-000000000000"
        self.assertEqual(
            self.client.get(reverse("payments:admin-payment-detail", args=[ghost])).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.post(reverse("payments:admin-payment-reconcile", args=[ghost])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_the_detail_endpoint_is_read_only(self):
        self.client.force_authenticate(self.admin)
        for method in (self.client.put, self.client.patch, self.client.delete):
            self.assertEqual(method(self.detail_url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    # --- detail -----------------------------------------------------------

    def test_detail_has_the_orders_transactions_refunds_and_audit_trail(self):
        self.client.force_authenticate(self.admin)
        data = self.client.get(self.detail_url).data

        self.assertEqual(data["id"], str(self.payment.id))
        self.assertEqual([o["razorpay_order_id"] for o in data["orders"]], ["order_API"])
        transaction_row = data["orders"][0]["transactions"][0]
        self.assertEqual(transaction_row["razorpay_payment_id"], "pay_API")
        self.assertEqual(transaction_row["refunds"][0]["razorpay_refund_id"], "rfnd_API")
        self.assertEqual(data["events"][0]["event_type"], "CAPTURED")
        self.assertIn("needs_review", data)
        self.assertIn("review_reason", data)

    def test_detail_never_exposes_signatures_or_raw_gateway_payloads(self):
        PaymentTransaction.objects.filter(pk=self.txn.pk).update(
            razorpay_signature="SECRET-SIGNATURE-VALUE", raw_response={"card_last4": "4242"}
        )
        self.client.force_authenticate(self.admin)
        text = str(self.client.get(self.detail_url).data)
        self.assertNotIn("SECRET-SIGNATURE-VALUE", text)
        self.assertNotIn("4242", text)

    # --- list ---------------------------------------------------------

    def test_the_list_can_be_filtered_to_payments_waiting_for_review(self):
        flagged = self.make_payment(Payment.Status.CAPTURED, customer=self.other_customer)
        Payment.objects.filter(pk=flagged.pk).update(needs_review=True, review_reason="Disagreement.")
        self.client.force_authenticate(self.admin)

        everything = self.client.get(reverse("payments:admin-payment-list")).data["results"]
        only_flagged = self.client.get(reverse("payments:admin-payment-list") + "?needs_review=true").data["results"]

        self.assertEqual(len(everything), 2)
        self.assertEqual([row["id"] for row in only_flagged], [str(flagged.id)])
        self.assertTrue(only_flagged[0]["needs_review"])
        self.assertEqual(only_flagged[0]["review_reason"], "Disagreement.")

    def test_the_review_filter_composes_with_the_status_filter(self):
        flagged = self.make_payment(Payment.Status.FAILED, customer=self.other_customer)
        Payment.objects.filter(pk=flagged.pk).update(needs_review=True)
        self.client.force_authenticate(self.admin)
        url = reverse("payments:admin-payment-list")
        self.assertEqual(len(self.client.get(url + "?needs_review=1&status=CAPTURED").data["results"]), 0)
        self.assertEqual(len(self.client.get(url + "?needs_review=1&status=FAILED").data["results"]), 1)

    # --- reconcile ----------------------------------------------------

    def test_reconcile_returns_the_result_and_the_refreshed_payment(self):
        self.client.force_authenticate(self.admin)
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_API="paid")):
            response = self.client.post(self.reconcile_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["result"]["status"], "match")
        self.assertEqual(response.data["payment"]["id"], str(self.payment.id))
        self.assertTrue(
            any(e["event_type"] == "RECONCILIATION_OK" for e in response.data["payment"]["events"])
        )

    def test_a_mismatch_found_by_reconcile_is_flagged_and_reported(self):
        self.client.force_authenticate(self.admin)
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_API="created")):
            response = self.client.post(self.reconcile_url)

        self.assertEqual(response.data["result"]["status"], "mismatch")
        self.assertTrue(response.data["payment"]["needs_review"])
        self.assertTrue(self.reload(self.payment).needs_review)
        self.assertEqual(self.reload(self.payment).status, Payment.Status.CAPTURED)  # never rewritten

    def test_the_admin_is_recorded_as_the_actor_of_a_reconcile(self):
        self.client.force_authenticate(self.admin)
        with patch(GET_CLIENT, return_value=self.razorpay_says(order_API="paid")):
            self.client.post(self.reconcile_url)
        event = PaymentEvent.objects.get(payment=self.payment, event_type=PaymentEvent.EventType.RECONCILIATION_OK)
        self.assertEqual(event.actor, self.admin)

    def test_reconcile_with_the_gateway_switched_off_is_a_clear_400(self):
        self.payment_config.is_enabled = False
        self.payment_config.save()
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.reconcile_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not currently enabled", str(response.data))

    def test_reconcile_is_post_only(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(self.reconcile_url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    # --- resolve review ---------------------------------------------------

    def _flag(self):
        Payment.objects.filter(pk=self.payment.pk).update(needs_review=True, review_reason="Disagreement.")

    def test_resolving_with_a_note_clears_the_flag_and_returns_the_payment(self):
        self._flag()
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.resolve_url, {"note": "Confirmed with Razorpay."}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["needs_review"])
        resolved = [e for e in response.data["events"] if e["event_type"] == "REVIEW_RESOLVED"]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["metadata"], {"note": "Confirmed with Razorpay."})
        self.assertEqual(resolved[0]["actor"]["id"], self.admin.id)

    def test_resolving_without_a_note_is_a_400_and_changes_nothing(self):
        self._flag()
        self.client.force_authenticate(self.admin)
        for body in ({}, {"note": ""}, {"note": "   "}):
            self.assertEqual(
                self.client.post(self.resolve_url, body, format="json").status_code, status.HTTP_400_BAD_REQUEST
            )
        self.assertTrue(self.reload(self.payment).needs_review)

    def test_an_overlong_note_is_a_400_not_a_database_error(self):
        self._flag()
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.resolve_url, {"note": "x" * 501}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_resolving_a_payment_that_is_not_flagged_is_a_400(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.resolve_url, {"note": "Nothing to do."}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not marked for review", str(response.data))


class ReconcilePaymentsCommandTests(ReviewFixtureMixin, TestCase):
    """The scheduled sweep. It checks payments that have been waiting a
    while, records disagreements, and never writes a status."""

    def _stale(self, payment, minutes=120):
        Payment.objects.filter(pk=payment.pk).update(updated_at=timezone.now() - timedelta(minutes=minutes))

    def _in_flight(self, order_id, *, status=Payment.Status.ORDER_CREATED, customer=None, minutes=120):
        payment = self.make_payment(status, customer=customer)
        self.make_order(payment, order_id)
        self._stale(payment, minutes)
        return payment

    def _run(self, client, *args):
        out = StringIO()
        with patch(GET_CLIENT, return_value=client):
            call_command("reconcile_payments", *args, stdout=out)
        return out.getvalue()

    def test_a_stale_payment_razorpay_says_was_paid_is_marked_for_review(self):
        payment = self._in_flight("order_LOST_WEBHOOK")
        output = self._run(self.razorpay_says(order_LOST_WEBHOOK="paid"))

        payment = self.reload(payment)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)  # recorded, never corrected
        self.assertIn("marked for manual review", output)
        self.assertIn("1 marked for review", output)

    def test_a_stale_payment_that_agrees_with_razorpay_is_left_alone_and_logs_nothing(self):
        payment = self._in_flight("order_QUIET")
        self._run(self.razorpay_says(order_QUIET="created"))

        self.assertFalse(self.reload(payment).needs_review)
        self.assertFalse(PaymentEvent.objects.filter(payment=payment, event_type__startswith="RECONCILIATION").exists())

    def test_a_customer_who_is_mid_checkout_is_not_checked(self):
        payment = self._in_flight("order_FRESH", minutes=2)
        client = self.razorpay_says(order_FRESH="paid")
        output = self._run(client)

        client.order.fetch.assert_not_called()
        self.assertFalse(self.reload(payment).needs_review)
        self.assertIn("Checked 0 payment(s)", output)

    def test_the_age_threshold_can_be_changed(self):
        payment = self._in_flight("order_FRESH", minutes=2)
        self._run(self.razorpay_says(order_FRESH="paid"), "--older-than-minutes", "1")
        self.assertTrue(self.reload(payment).needs_review)

    def test_a_payment_older_than_the_window_is_ignored(self):
        payment = self._in_flight("order_ANCIENT", minutes=60 * 24 * 10)
        client = self.razorpay_says(order_ANCIENT="paid")
        self._run(client)
        client.order.fetch.assert_not_called()
        self.assertFalse(self.reload(payment).needs_review)

    def test_a_payment_already_waiting_for_review_is_skipped(self):
        payment = self._in_flight("order_FLAGGED")
        Payment.objects.filter(pk=payment.pk).update(needs_review=True, review_reason="Already known.")
        client = self.razorpay_says(order_FLAGGED="paid")
        self._run(client)
        client.order.fetch.assert_not_called()

    def test_settled_and_refunded_payments_are_not_swept(self):
        client = self.razorpay_says(order_CAPTURED="paid", order_REFUNDED="paid")
        self._in_flight("order_CAPTURED", status=Payment.Status.CAPTURED)
        self._in_flight("order_REFUNDED", status=Payment.Status.REFUNDED, customer=self.other_customer)
        self._run(client)
        client.order.fetch.assert_not_called()

    def test_failed_payments_are_swept_because_razorpay_may_have_completed_them_since(self):
        payment = self._in_flight("order_FAILED_BUT_PAID", status=Payment.Status.FAILED)
        self._run(self.razorpay_says(order_FAILED_BUT_PAID="paid"))
        self.assertTrue(self.reload(payment).needs_review)

    def test_the_limit_caps_how_many_are_checked_oldest_first(self):
        oldest = self._in_flight("order_OLDEST", minutes=600)
        newer = self._in_flight("order_NEWER", minutes=300, customer=self.other_customer)
        client = self.razorpay_says(order_OLDEST="paid", order_NEWER="paid")
        self._run(client, "--limit", "1")

        self.assertTrue(self.reload(oldest).needs_review)
        self.assertFalse(self.reload(newer).needs_review)

    def test_a_lookup_that_fails_is_counted_and_flags_nothing(self):
        payment = self._in_flight("order_UNREACHABLE")
        client = MagicMock()
        client.order.fetch.side_effect = requests.exceptions.ConnectionError("down")
        output = self._run(client)

        self.assertFalse(self.reload(payment).needs_review)
        self.assertIn("1 could not be checked", output)

    def test_an_unusable_gateway_is_a_command_error_so_the_scheduler_notices(self):
        self._in_flight("order_NO_GATEWAY")
        self.payment_config.is_enabled = False
        self.payment_config.save()
        with self.assertRaises(CommandError) as caught:
            call_command("reconcile_payments", stdout=StringIO())
        self.assertIn("Cannot reconcile", str(caught.exception))

    def test_with_nothing_to_check_an_unconfigured_gateway_is_not_an_error(self):
        self.payment_config.is_enabled = False
        self.payment_config.save()
        out = StringIO()
        call_command("reconcile_payments", stdout=out)
        self.assertIn("Checked 0 payment(s)", out.getvalue())


class AuditTrailTests(ReviewFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.payment = self.make_payment()
        self.event = PaymentEventService.log(
            payment=self.payment, event_type=PaymentEvent.EventType.ORDER_CREATED, description="Original."
        )

    def test_an_existing_event_cannot_be_rewritten(self):
        self.event.description = "Tampered."
        with self.assertRaises(RuntimeError):
            self.event.save()
        self.assertEqual(PaymentEvent.objects.get(pk=self.event.pk).description, "Original.")

    def test_an_existing_event_cannot_be_rewritten_through_a_fresh_instance_either(self):
        fresh = PaymentEvent.objects.get(pk=self.event.pk)
        fresh.description = "Tampered."
        with self.assertRaises(RuntimeError):
            fresh.save(update_fields=["description"])

    def test_an_event_cannot_be_deleted_one_at_a_time(self):
        with self.assertRaises(RuntimeError):
            self.event.delete()
        self.assertTrue(PaymentEvent.objects.filter(pk=self.event.pk).exists())

    def test_new_events_are_still_written_normally(self):
        second = PaymentEvent.objects.create(
            payment=self.payment, event_type=PaymentEvent.EventType.CAPTURED, description="Second."
        )
        self.assertEqual(PaymentEvent.objects.filter(payment=self.payment).count(), 2)
        self.assertIsNotNone(second.created_at)

    def test_an_overlong_description_is_clipped_not_a_database_error(self):
        event = PaymentEventService.log(
            payment=self.payment, event_type=PaymentEvent.EventType.FAILED, description="d" * 2000
        )
        max_length = PaymentEvent._meta.get_field("description").max_length
        self.assertEqual(len(event.description), max_length)
        self.assertTrue(event.description.endswith("…"))

    def test_a_description_that_fits_is_stored_exactly(self):
        event = PaymentEventService.log(
            payment=self.payment, event_type=PaymentEvent.EventType.FAILED, description="Exactly this."
        )
        self.assertEqual(event.description, "Exactly this.")


class DjangoAdminIsAViewerTests(ReviewFixtureMixin, TestCase):
    """The spec: admin must not be able to edit historical financial
    records directly. Enforced as permissions, so a hand-built request is
    refused as well as the buttons being absent."""

    def setUp(self):
        super().setUp()
        self.superuser = User.objects.create_user(
            username="pay_super", email="pay_super@example.com", password=VALID_PASSWORD, role="ADMIN",
            is_staff=True, is_superuser=True, is_active=True, is_email_verified=True,
        )
        self.client.force_login(self.superuser)
        self.payment = self.make_payment(Payment.Status.CAPTURED)
        self.order = self.make_order(self.payment, "order_ADMIN", PaymentOrder.Status.PAID)
        self.txn = self.make_transaction(self.order, "pay_ADMIN")
        self.refund = Refund.objects.create(
            payment_transaction=self.txn, razorpay_refund_id="rfnd_ADMIN", amount=Decimal("50.00"),
            status=Refund.Status.PROCESSED,
        )
        self.event = PaymentEventService.log(
            payment=self.payment, event_type=PaymentEvent.EventType.CAPTURED, description="Captured."
        )
        self.webhook = WebhookEvent.objects.create(
            razorpay_event_id="evt_admin", event_type="payment.captured", payload={}, signature_verified=True
        )
        from apps.payments.models import ProjectPriceSnapshot

        self.snapshot = ProjectPriceSnapshot.objects.create(
            booking=self.payment.booking, agreed_price=Decimal("1000.00"), currency="INR"
        )

    def _rows(self):
        return {
            "payment": self.payment, "paymentorder": self.order, "paymenttransaction": self.txn,
            "paymentevent": self.event, "refund": self.refund, "webhookevent": self.webhook,
            "projectpricesnapshot": self.snapshot,
        }

    def test_every_ledger_page_can_be_viewed(self):
        for model_name, row in self._rows().items():
            changelist = self.client.get(reverse(f"admin:payments_{model_name}_changelist"))
            self.assertEqual(changelist.status_code, 200, model_name)
            change = self.client.get(reverse(f"admin:payments_{model_name}_change", args=[row.pk]))
            self.assertEqual(change.status_code, 200, model_name)

    def test_the_view_page_has_no_save_buttons(self):
        page = self.client.get(reverse("admin:payments_payment_change", args=[self.payment.pk]))
        self.assertNotContains(page, 'name="_save"')
        self.assertNotContains(page, 'name="_continue"')

    def test_nothing_can_be_added(self):
        for model_name in self._rows():
            response = self.client.get(reverse(f"admin:payments_{model_name}_add"))
            self.assertEqual(response.status_code, 403, model_name)

    def test_nothing_can_be_deleted(self):
        for model_name, row in self._rows().items():
            url = reverse(f"admin:payments_{model_name}_delete", args=[row.pk])
            self.assertEqual(self.client.get(url).status_code, 403, model_name)
            self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403, model_name)
        self.assertTrue(Payment.objects.filter(pk=self.payment.pk).exists())

    def test_a_hand_built_change_request_is_refused_and_writes_nothing(self):
        url = reverse("admin:payments_payment_change", args=[self.payment.pk])
        response = self.client.post(url, {"status": Payment.Status.REFUNDED, "amount": "1.00", "_save": "Save"})
        self.assertEqual(response.status_code, 403)
        payment = self.reload(self.payment)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(payment.amount, Decimal("500.00"))

    def test_a_bulk_delete_action_is_not_offered_or_honoured(self):
        url = reverse("admin:payments_payment_changelist")
        response = self.client.post(
            url, {"action": "delete_selected", "_selected_action": [str(self.payment.pk)], "post": "yes"}
        )
        self.assertIn(response.status_code, (200, 302, 403))
        self.assertTrue(Payment.objects.filter(pk=self.payment.pk).exists())
