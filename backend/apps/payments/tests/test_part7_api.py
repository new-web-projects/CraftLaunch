# File Path: backend/apps/payments/tests/test_part7_api.py
"""
Part 7 — the payment endpoints, end to end over HTTP.

The service-level suites prove the rules; this one proves the doors: that
every endpoint the pages call exists, answers each role with the right
shape, refuses the wrong role, scopes to the caller's own records, and takes
nothing from the browser that the backend is meant to decide.
"""

import json
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.payments.models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction, Refund
from apps.payments.serializers import PaymentVerifySerializer
from apps.payments.urls import urlpatterns as payment_urlpatterns
from apps.payments.views import (
    AdminPaymentReconcileView,
    AdvancePaymentOrderCreateView,
    AdvancePaymentVerifyView,
    FinalPaymentOrderCreateView,
    FinalPaymentVerifyView,
    PaymentActionThrottle,
    PaymentRefreshThrottle,
    PaymentRefreshView,
    PaymentWebhookThrottle,
    RazorpayWebhookView,
)

from .part7_support import (
    ADVANCE, BAD_REQUEST, CREATED, FINAL, FORBIDDEN, KEY_SECRET, NOT_ALLOWED, NOT_FOUND, NOT_LOGGED_IN, OK, TOO_MANY,
    WEBHOOK_SECRET, ApiMixin, signed_webhook, verify_body,
)
from .test_data_exposure import CUSTOMER_SUMMARY_KEYS, DEVELOPER_SUMMARY_KEYS
from .test_order_creation import VALID_PASSWORD

User = get_user_model()
EV = PaymentEvent.EventType

ORDER_RESPONSE_KEYS = {
    "id", "payment_id", "phase", "razorpay_order_id", "amount", "amount_paise", "currency", "status",
    "razorpay_key_id", "created_at",
}
CUSTOMER_DETAIL_KEYS = {
    "id", "phase", "phase_display", "amount", "currency", "status", "status_display", "is_paid", "display_state",
    "display_state_display", "created_at", "updated_at", "captured_at", "failure_reason", "booking_id",
    "website_name", "project_status", "attempts", "refunds",
}
HISTORY_ROW_KEYS = {
    "id", "booking_id", "website_name", "phase", "phase_display", "amount", "currency", "status", "status_display",
    "is_paid", "display_state", "display_state_display", "transaction_reference", "created_at", "captured_at",
}
ATTEMPT_KEYS = {
    "id", "razorpay_order_id", "amount", "currency", "status", "status_display", "payment_reference", "created_at",
}
REFUND_KEYS = {"id", "amount", "status", "status_display", "created_at", "processed_at"}
ADMIN_ROW_KEYS = {
    "id", "booking_id", "website_name", "customer", "phase", "phase_display", "amount", "currency", "status",
    "status_display", "is_paid", "display_state", "display_state_display", "failure_code", "failure_reason",
    "needs_review", "review_reason", "internal_transaction_id", "razorpay_order_id", "razorpay_payment_id",
    "created_at", "updated_at", "captured_at", "orders",
}
EVENT_KEYS = {"id", "payment_id", "event_type", "event_type_display", "actor", "description", "metadata", "created_at"}
OVERVIEW_KEYS = {
    "needs_review", "needs_review_settled", "needs_review_unsettled", "needs_review_advance", "needs_review_final",
    "verification_failed", "last_checked_at", "recent_findings",
}


# ---------------------------------------------------------------------------
# The whole workflow, through the endpoints alone
# ---------------------------------------------------------------------------


class WorkflowOverHttpTests(ApiMixin, APITestCase):
    def test_a_whole_project_can_be_paid_through_the_endpoints_alone(self):
        booking = self._accepted_booking()

        # Advance: order, checkout at Razorpay, verification.
        advance = self.api_post(self.customer, "advance-order-create", booking.id)
        self.assertEqual(advance.status_code, CREATED)
        self.assertEqual((advance.data["phase"], advance.data["amount"], advance.data["currency"]), (ADVANCE, "500.00", "INR"))
        payment_id = self.gateway.pay(advance.data["razorpay_order_id"])
        verified = self.api_post(self.customer, "advance-verify", booking.id, body=verify_body(advance.data, payment_id))
        self.assertEqual(verified.status_code, OK)
        self.assertEqual(
            (verified.data["status"], verified.data["is_paid"], verified.data["display_state"]), ("CAPTURED", True, "PAID")
        )

        # The developer does the work and hands it over.
        booking = self.deliver(self.make_ready(self.start_work(self.fresh(booking))))
        self.assertEqual(booking.status.code, "delivered")

        # Final: an order and a checkout complete nothing on their own...
        final = self.api_post(self.customer, "final-order-create", booking.id)
        self.assertEqual(final.status_code, CREATED)
        self.assertEqual((final.data["phase"], final.data["amount"]), (FINAL, "500.00"))
        payment_id = self.gateway.pay(final.data["razorpay_order_id"])
        self.assertEqual(self.fresh(booking).status.code, "delivered")

        # ...the backend's own verification does.
        verified = self.api_post(self.customer, "final-verify", booking.id, body=verify_body(final.data, payment_id))
        self.assertEqual(verified.status_code, OK)
        self.assertEqual(self.fresh(booking).status.code, "completed")

        summary = self.api_get(self.customer, "summary", booking.id).data
        self.assertEqual(
            (summary["project_payment_status"], summary["is_fully_paid"], summary["amount_paid"], summary["amount_due"]),
            ("FULLY_PAID", True, "1000.00", "0.00"),
        )
        self.assertFalse(summary["final_can_pay"], "a completed project has no pay button")
        history = self.api_get(self.customer, "history").data
        self.assertEqual(history["count"], 2)
        self.assertEqual({row["display_state"] for row in history["results"]}, {"PAID"})

    def test_the_order_response_is_the_narrow_checkout_shape(self):
        booking = self._accepted_booking()
        response = self.api_post(self.customer, "advance-order-create", booking.id)
        self.assertEqual(response.status_code, CREATED)
        self.assertEqual(set(response.data), ORDER_RESPONSE_KEYS)
        self.assertEqual(response.data["razorpay_key_id"], self.payment_config.razorpay_key_id)
        self.assertEqual(response.data["amount_paise"], 50000)
        self.assertEqual(response.data["status"], PaymentOrder.Status.CREATED)

    def test_the_order_request_has_no_say_in_the_amount_phase_or_status(self):
        booking = self._accepted_booking()
        response = self.api_post(
            self.customer, "advance-order-create", booking.id,
            body={"amount": "1.00", "amount_paise": 100, "currency": "USD", "phase": FINAL, "status": "CAPTURED"},
        )
        self.assertEqual(response.status_code, CREATED)
        self.assertEqual(
            (response.data["amount"], response.data["amount_paise"], response.data["currency"], response.data["phase"]),
            ("500.00", 50000, "INR", ADVANCE),
        )
        self.assertEqual(self.gateway.orders[response.data["razorpay_order_id"]]["amount"], 50000)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)

    def test_a_double_click_gets_the_same_order_not_a_second_one(self):
        booking = self._accepted_booking()
        first = self.api_post(self.customer, "advance-order-create", booking.id)
        second = self.api_post(self.customer, "advance-order-create", booking.id)
        self.assertEqual((first.status_code, second.status_code), (CREATED, CREATED))
        self.assertEqual(first.data["razorpay_order_id"], second.data["razorpay_order_id"])
        self.assertEqual(len(self.gateway.orders), 1)
        self.assertEqual(PaymentOrder.objects.filter(payment__booking=booking).count(), 1)

    def test_a_final_order_before_the_project_is_ready_is_refused_with_a_reason(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        booking = self.start_work(self.fresh(booking))  # in progress: not yet ready for delivery
        response = self.api_post(self.customer, "final-order-create", booking.id)
        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertTrue(response.data["detail"])
        self.assertFalse(Payment.objects.filter(booking=booking, phase=FINAL).exists())
        self.assertEqual(len(self.gateway.orders), 1, "Razorpay was asked for the advance order only")

    def test_verify_wants_exactly_the_three_checkout_fields(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        payment_id = self.gateway.pay(order["razorpay_order_id"])
        good = verify_body(order, payment_id)

        for field in good:
            with self.subTest(missing=field):
                body = {key: value for key, value in good.items() if key != field}
                response = self.api_post(self.customer, "advance-verify", booking.id, body=body)
                self.assertEqual(response.status_code, BAD_REQUEST)
                self.assertIn(field, response.data)
            with self.subTest(blank=field):
                response = self.api_post(self.customer, "advance-verify", booking.id, body={**good, field: ""})
                self.assertEqual(response.status_code, BAD_REQUEST)
        for field, too_long in (
            ("razorpay_order_id", "o" * 65), ("razorpay_payment_id", "p" * 65), ("razorpay_signature", "s" * 256),
        ):
            with self.subTest(too_long=field):
                response = self.api_post(self.customer, "advance-verify", booking.id, body={**good, field: too_long})
                self.assertEqual(response.status_code, BAD_REQUEST)

        self.assertEqual(
            self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED,
            "nothing the browser sent moved the payment",
        )
        self.assertEqual(set(PaymentVerifySerializer().fields), set(good), "there is no status or amount field to send")

    def test_a_checkout_cannot_be_verified_against_the_wrong_phase_or_project(self):
        booking = self.booking_ready_for_final()
        final = self.order_via_api(booking, FINAL)
        final_payment_id = self.gateway.pay(final["razorpay_order_id"])

        # The final payment's checkout, offered to the advance endpoint.
        response = self.api_post(self.customer, "advance-verify", booking.id, body=verify_body(final, final_payment_id))
        self.assertEqual(response.status_code, NOT_FOUND)
        self.assertEqual(self.payment_of(booking, FINAL).status, Payment.Status.ORDER_CREATED)

        # Another project's checkout, offered to this project's final endpoint.
        other = self._accepted_booking()
        other_order = self.order_via_api(other)
        other_payment_id = self.gateway.pay(other_order["razorpay_order_id"])
        response = self.api_post(self.customer, "final-verify", booking.id, body=verify_body(other_order, other_payment_id))
        self.assertEqual(response.status_code, NOT_FOUND)
        self.assertEqual(self.payment_of(other, ADVANCE).status, Payment.Status.ORDER_CREATED)
        self.assertEqual(self.payment_of(booking, FINAL).status, Payment.Status.ORDER_CREATED)

    def test_nothing_can_be_ordered_verified_or_refreshed_on_someone_elses_project(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        payment_id = self.gateway.pay(order["razorpay_order_id"])

        for name, body in (
            ("advance-order-create", {}), ("final-order-create", {}), ("advance-verify", verify_body(order, payment_id)),
            ("final-verify", verify_body(order, payment_id)), ("refresh", {}),
        ):
            with self.subTest(endpoint=name):
                self.assertEqual(self.api_post(self.other_customer, name, booking.id, body=body).status_code, NOT_FOUND)

        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)
        self.assertFalse(Payment.objects.filter(booking=booking, phase=FINAL).exists())

    def test_a_verify_for_a_payment_that_does_not_exist_yet_is_a_404_not_a_crash(self):
        booking = self._accepted_booking()  # no order, so no Payment row at all
        body = {"razorpay_order_id": "order_none", "razorpay_payment_id": "pay_none", "razorpay_signature": "sig"}
        self.assertEqual(self.api_post(self.customer, "advance-verify", booking.id, body=body).status_code, NOT_FOUND)
        self.assertEqual(self.api_post(self.customer, "final-verify", booking.id, body=body).status_code, NOT_FOUND)


# ---------------------------------------------------------------------------
# Who may call what
# ---------------------------------------------------------------------------

CUSTOMER, DEVELOPER, ADMIN = "customer", "developer", "admin"
EVERYONE = {CUSTOMER, DEVELOPER, ADMIN}

# name -> (method, what the URL takes, who is allowed through)
ENDPOINT_ROLES = {
    "advance-order-create": ("post", "booking", {CUSTOMER}),
    "final-order-create": ("post", "booking", {CUSTOMER}),
    "advance-verify": ("post", "booking", {CUSTOMER}),
    "final-verify": ("post", "booking", {CUSTOMER}),
    "advance-status": ("get", "booking", EVERYONE),
    "final-status": ("get", "booking", EVERYONE),
    "summary": ("get", "booking", EVERYONE),
    "refresh": ("post", "booking", {CUSTOMER}),
    "history": ("get", None, {CUSTOMER}),
    "history-detail": ("get", "payment", {CUSTOMER}),
    "admin-reconciliation": ("get", None, {ADMIN}),
    "admin-payment-list": ("get", None, {ADMIN}),
    "admin-payment-detail": ("get", "payment", {ADMIN}),
    "admin-payment-reconcile": ("post", "payment", {ADMIN}),
    "admin-payment-resolve-review": ("post", "payment", {ADMIN}),
}


class RoleMatrixTests(ApiMixin, APITestCase):
    """Every payment endpoint against every role. "Allowed" means the
    request got past authentication and permissions (it may still be a 400
    for an empty body — what matters here is that it was not turned away);
    "forbidden" means a 403 and no effect."""

    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.order = self.order_via_api(self.booking)
        self.payment = self.payment_of(self.booking, ADVANCE)

    def _call(self, user, name):
        method, takes, _ = ENDPOINT_ROLES[name]
        args = {"booking": [self.booking.id], "payment": [self.payment.id], None: []}[takes]
        if method == "get":
            return self.api_get(user, name, *args)
        return self.api_post(user, name, *args)

    def test_every_route_in_the_app_is_in_the_matrix(self):
        """A route added later without a decision about who may call it
        fails here, not in production."""
        in_the_app = {pattern.name for pattern in payment_urlpatterns} - {"webhook"}
        self.assertEqual(in_the_app, set(ENDPOINT_ROLES))

    def test_each_role_gets_through_where_it_should_and_a_403_where_it_should_not(self):
        users = {CUSTOMER: self.customer, DEVELOPER: self.developer, ADMIN: self.admin}
        for name, (_method, _takes, allowed) in ENDPOINT_ROLES.items():
            for role, user in users.items():
                with self.subTest(endpoint=name, role=role):
                    response = self._call(user, name)
                    if role in allowed:
                        self.assertNotIn(
                            response.status_code, (*NOT_LOGGED_IN, NOT_FOUND, NOT_ALLOWED), (name, role, response.data)
                        )
                        self.assertLess(response.status_code, 500)
                    else:
                        self.assertEqual(response.status_code, FORBIDDEN, (name, role))

    def test_nothing_but_the_webhook_works_without_a_login(self):
        for name in ENDPOINT_ROLES:
            with self.subTest(endpoint=name):
                self.assertIn(self._call(None, name).status_code, NOT_LOGGED_IN)

    def _footprint(self):
        payment = self.payment_of(self.booking, ADVANCE)
        return (
            Payment.objects.count(), PaymentOrder.objects.count(), PaymentTransaction.objects.count(),
            PaymentEvent.objects.count(), payment.status, payment.amount, payment.needs_review,
        )

    def test_the_calls_a_role_may_not_make_leave_no_trace(self):
        before = self._footprint()
        refused = 0
        for name, (_method, _takes, allowed) in ENDPOINT_ROLES.items():
            for role, user in ((DEVELOPER, self.developer), (ADMIN, self.admin)):
                if role not in allowed:
                    self.assertEqual(self._call(user, name).status_code, FORBIDDEN)
                    refused += 1
            # A customer who is not the project's own: a 404 on its records, a 403 on the admin's.
            self.assertIn(self._call(self.other_customer, name).status_code, (OK, FORBIDDEN, NOT_FOUND))
        self.assertGreater(refused, 15)
        self.assertEqual(self._footprint(), before)

    def test_a_stranger_gets_a_404_not_a_403_on_someone_elses_project(self):
        for name in ("advance-status", "final-status", "summary"):
            with self.subTest(endpoint=name):
                self.assertEqual(self.api_get(self.other_customer, name, self.booking.id).status_code, NOT_FOUND)
        self.assertEqual(self.api_get(self.other_customer, "history-detail", self.payment.id).status_code, NOT_FOUND)
        history = self.api_get(self.other_customer, "history").data
        self.assertEqual(history["count"], 0)

    def test_a_developer_who_is_not_assigned_sees_nothing_of_the_project(self):
        stranger = User.objects.create_user(
            username="pay_dev_other", email="pay_dev_other@example.com", password=VALID_PASSWORD,
            role="DEVELOPER", is_active=True, is_email_verified=True,
        )
        for name in ("advance-status", "final-status", "summary"):
            with self.subTest(endpoint=name):
                self.assertEqual(self.api_get(stranger, name, self.booking.id).status_code, NOT_FOUND)


# ---------------------------------------------------------------------------
# The summary
# ---------------------------------------------------------------------------


class SummaryOverHttpTests(ApiMixin, APITestCase):
    def _summary(self, booking, user=None):
        response = self.api_get(user or self.customer, "summary", booking.id)
        self.assertEqual(response.status_code, OK)
        return response.data

    def test_the_figures_and_states_follow_the_project_from_booking_to_fully_paid(self):
        booking = self._accepted_booking()

        # Accepted, nothing paid.
        stage = self._summary(booking)
        self.assertEqual(set(stage), CUSTOMER_SUMMARY_KEYS)
        self.assertEqual(
            [stage[key] for key in ("total_amount", "advance_amount", "final_amount", "amount_paid", "amount_due", "percent_paid")],
            ["1000.00", "500.00", "500.00", "0.00", "1000.00", 0],
        )
        self.assertEqual(
            (stage["advance_state"], stage["final_state"], stage["project_payment_status"], stage["current_phase"]),
            ("DUE", "NOT_DUE", "ADVANCE_PENDING", ADVANCE),
        )
        self.assertEqual((stage["advance_can_pay"], stage["final_can_pay"], stage["work_eligible"]), (True, False, False))
        self.assertIsNone(stage["advance_blocked_reason"])
        self.assertTrue(stage["final_blocked_reason"])

        # The advance paid, work under way.
        self.pay_advance(booking)
        booking = self.start_work(self.fresh(booking))
        stage = self._summary(booking)
        self.assertEqual(
            [stage[key] for key in ("amount_paid", "amount_due", "percent_paid")], ["500.00", "500.00", 50]
        )
        self.assertEqual(
            (stage["advance_state"], stage["final_state"], stage["project_payment_status"], stage["current_phase"]),
            ("PAID", "NOT_DUE", "ADVANCE_PAID", FINAL),
        )
        self.assertEqual((stage["advance_can_pay"], stage["final_can_pay"], stage["work_eligible"]), (False, False, True))

        # Ready for delivery: the final payment falls due.
        booking = self.make_ready(booking)
        stage = self._summary(booking)
        self.assertEqual(
            (stage["final_state"], stage["project_payment_status"], stage["final_can_pay"], stage["final_blocked_reason"]),
            ("DUE", "FINAL_PENDING", True, None),
        )
        self.assertFalse(stage["completes_on_delivery"])

        # The final paid ahead of the delivery: the project completes by itself on delivery.
        self.pay_final(booking)
        stage = self._summary(booking)
        self.assertEqual(
            (stage["final_state"], stage["project_payment_status"], stage["current_phase"], stage["is_fully_paid"]),
            ("PAID", "FULLY_PAID", None, True),
        )
        self.assertEqual((stage["amount_paid"], stage["amount_due"], stage["percent_paid"]), ("1000.00", "0.00", 100))
        self.assertTrue(stage["completes_on_delivery"])
        self.assertEqual(self.fresh(booking).status.code, "ready_for_delivery", "paying does not deliver or complete")

        # Delivered: complete, nothing left to pay or promise.
        self.deliver(booking)
        stage = self._summary(booking)
        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertFalse(stage["completes_on_delivery"])
        self.assertFalse(stage["advance_can_pay"] or stage["final_can_pay"])

    def test_the_developer_sees_where_the_money_stands_and_never_an_amount(self):
        booking = self._accepted_booking()

        def developer_view(expected_status, work_eligible):
            data = self._summary(booking, self.developer)
            self.assertEqual(set(data), DEVELOPER_SUMMARY_KEYS)
            self.assertEqual((data["project_payment_status"], data["work_eligible"]), (expected_status, work_eligible))
            readable = json.dumps({key: value for key, value in data.items() if key != "booking_id"})
            for amount in ("500", "1000", "INR"):
                self.assertNotIn(amount, readable)

        developer_view("ADVANCE_PENDING", False)
        self.pay_advance(booking)
        developer_view("ADVANCE_PAID", True)
        booking = self.make_ready(self.start_work(self.fresh(booking)))
        developer_view("FINAL_PENDING", True)
        self.pay_final(booking)
        developer_view("FULLY_PAID", True)

    def test_money_is_sent_as_exact_decimal_strings(self):
        stage = self._summary(self._accepted_booking())
        for key in ("total_amount", "advance_amount", "final_amount", "amount_paid", "amount_due", "overpaid_amount", "amount_refunded"):
            with self.subTest(key=key):
                self.assertIsInstance(stage[key], str)
                self.assertRegex(stage[key], r"^\d+\.\d{2}$")

    def test_an_admin_is_told_why_there_is_no_pay_button(self):
        booking = self._accepted_booking()
        stage = self._summary(booking, self.admin)
        self.assertFalse(stage["advance_can_pay"])
        self.assertTrue(stage["advance_blocked_reason"])

    def test_the_status_endpoints_say_nothing_until_there_is_something_to_say(self):
        booking = self._accepted_booking()
        for name in ("advance-status", "final-status"):
            response = self.api_get(self.customer, name, booking.id)
            self.assertEqual(response.status_code, OK)
            self.assertIsNone(response.data)

    def test_the_customer_status_carries_the_backends_display_state(self):
        booking = self._accepted_booking()
        self.order_via_api(booking)
        data = self.api_get(self.customer, "advance-status", booking.id).data
        self.assertEqual((data["status"], data["is_paid"], data["display_state"]), ("ORDER_CREATED", False, "DUE"))
        self.pay_advance(booking)
        data = self.api_get(self.customer, "advance-status", booking.id).data
        self.assertEqual((data["status"], data["is_paid"], data["display_state"]), ("CAPTURED", True, "PAID"))


# ---------------------------------------------------------------------------
# "Check my payment again"
# ---------------------------------------------------------------------------


class RefreshOverHttpTests(ApiMixin, APITestCase):
    def _paid_at_razorpay_but_unreported(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        self.gateway.pay(order["razorpay_order_id"])  # the customer paid; no verify, no webhook reached us
        return booking

    def test_a_refresh_settles_a_payment_the_browser_never_reported(self):
        booking = self._paid_at_razorpay_but_unreported()
        self.assertEqual(self.api_get(self.customer, "advance-status", booking.id).data["display_state"], "DUE")

        response = self.api_post(self.customer, "refresh", booking.id)

        self.assertEqual(response.status_code, OK)
        self.assertEqual(response.data["result"], {"status": "updated", "refreshed": True})
        self.assertEqual(response.data["summary"]["advance_state"], "PAID")
        self.assertTrue(response.data["summary"]["work_eligible"])
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_the_response_is_the_outcome_and_the_fresh_summary_and_nothing_else(self):
        booking = self._paid_at_razorpay_but_unreported()
        response = self.api_post(self.customer, "refresh", booking.id)
        self.assertEqual(set(response.data), {"result", "summary"})
        self.assertEqual(set(response.data["result"]), {"status", "refreshed"})
        self.assertEqual(set(response.data["summary"]), CUSTOMER_SUMMARY_KEYS)

    def test_a_refresh_with_nothing_unfinished_asks_razorpay_nothing(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        self.gateway.client.order.payments.reset_mock()

        response = self.api_post(self.customer, "refresh", booking.id)

        self.assertEqual(response.data["result"], {"status": "nothing_to_check", "refreshed": False})
        self.gateway.client.order.payments.assert_not_called()

    def test_a_refresh_while_razorpay_is_down_says_so_and_then_recovers(self):
        booking = self._paid_at_razorpay_but_unreported()
        self.gateway.outage = True

        down = self.api_post(self.customer, "refresh", booking.id)
        self.assertEqual(down.status_code, OK)
        self.assertEqual(down.data["result"], {"status": "unavailable", "refreshed": False})
        self.assertEqual(down.data["summary"]["advance_state"], "DUE", "an outage is not a verdict on the payment")
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)

        self.gateway.outage = False
        back = self.api_post(self.customer, "refresh", booking.id)
        self.assertEqual(back.data["result"], {"status": "updated", "refreshed": True})
        self.assertEqual(back.data["summary"]["advance_state"], "PAID")

    def test_a_refresh_takes_nothing_from_the_browser(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)  # unpaid at Razorpay

        response = self.api_post(
            self.customer, "refresh", booking.id,
            body={
                "status": "CAPTURED", "amount": "500.00", "razorpay_payment_id": "pay_forged",
                "razorpay_order_id": order["razorpay_order_id"], "razorpay_signature": "forged",
            },
        )

        self.assertEqual(response.status_code, OK)
        self.assertEqual(response.data["result"], {"status": "unchanged", "refreshed": True})
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_a_refresh_finishes_a_project_whose_final_payment_was_already_settled(self):
        booking = self.booking_delivered_final_due()
        order = self.order_via_api(booking, FINAL)
        payment_id = self.gateway.pay(order["razorpay_order_id"])
        with mock.patch("apps.payments.services.PaymentFinalizationService.after_payment_change"):
            self.api_post(self.customer, "final-verify", booking.id, body=verify_body(order, payment_id))
        self.assertEqual(self.fresh(booking).status.code, "delivered", "the process died before completing the project")

        response = self.api_post(self.customer, "refresh", booking.id)

        self.assertEqual(response.status_code, OK)
        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertEqual(response.data["summary"]["project_payment_status"], "FULLY_PAID")


# ---------------------------------------------------------------------------
# The customer's history
# ---------------------------------------------------------------------------


class HistoryOverHttpTests(ApiMixin, APITestCase):
    def test_history_is_the_customers_own_payments_newest_first(self):
        mine = self._accepted_booking()
        self.pay_advance(mine)
        mine = self.make_ready(self.start_work(self.fresh(mine)))
        self.pay_final(mine)
        theirs = self._accepted_booking(customer=self.other_customer)
        self.pay_advance(theirs)

        response = self.api_get(self.customer, "history")

        self.assertEqual(response.status_code, OK)
        self.assertEqual(response.data["count"], 2)
        rows = response.data["results"]
        self.assertEqual([row["phase"] for row in rows], [FINAL, ADVANCE], "newest first")
        self.assertEqual({row["booking_id"] for row in rows}, {str(mine.id)})
        for row in rows:
            self.assertEqual(set(row), HISTORY_ROW_KEYS)
            self.assertEqual((row["amount"], row["display_state"], row["is_paid"]), ("500.00", "PAID", True))
            self.assertTrue(row["transaction_reference"].startswith("pay_P7_"))

    def test_history_is_paginated(self):
        for _ in range(21):
            booking = self._accepted_booking()
            Payment.objects.create(
                booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"), currency="INR",
                status=Payment.Status.FAILED,
            )
        first = self.api_get(self.customer, "history").data
        self.assertEqual((first["count"], len(first["results"])), (21, 20))
        self.assertIsNotNone(first["next"])
        second = self.api_get(self.customer, "history", page=2).data
        self.assertEqual(len(second["results"]), 1)
        self.assertEqual(
            {row["id"] for row in first["results"]} & {row["id"] for row in second["results"]}, set(),
            "no payment appears on two pages",
        )

    def test_a_payment_in_full_shows_its_attempts_and_refunds(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        self.webhook(
            "payment.failed", first, self.checkout(first, status="failed"),
            error_code="BAD_REQUEST_ERROR", error_description="Your payment was declined by the bank.",
        )
        second = self.create_order(booking, ADVANCE)
        paid_id = self.checkout(second)
        self.verify(second, paid_id)
        payment = self.payment_of(booking, ADVANCE)
        transaction = PaymentTransaction.objects.get(razorpay_payment_id=paid_id)
        Refund.objects.create(
            payment_transaction=transaction, razorpay_refund_id="rfnd_P7_1", amount=Decimal("100.00"),
            status=Refund.Status.PROCESSED, reason="Goodwill, approved by ops", processed_at=timezone.now(),
        )

        response = self.api_get(self.customer, "history-detail", payment.id)

        self.assertEqual(response.status_code, OK)
        data = response.data
        self.assertEqual(set(data), CUSTOMER_DETAIL_KEYS)
        self.assertEqual((data["display_state"], data["is_paid"], data["amount"]), ("PAID", True, "500.00"))
        self.assertEqual(data["booking_id"], str(booking.id))
        self.assertEqual(data["project_status"], self.fresh(booking).status.label)
        self.assertEqual(data["project_status"], "Accepted")

        self.assertEqual(len(data["attempts"]), 2)
        newest, oldest = data["attempts"]
        self.assertEqual(set(newest), ATTEMPT_KEYS)
        self.assertEqual(newest["razorpay_order_id"], second.razorpay_order_id, "newest first")
        self.assertEqual(newest["payment_reference"], paid_id)
        self.assertEqual(oldest["razorpay_order_id"], first.razorpay_order_id)
        self.assertIsNone(oldest["payment_reference"], "the failed attempt has no payment to quote")

        self.assertEqual(len(data["refunds"]), 1)
        self.assertEqual(set(data["refunds"][0]), REFUND_KEYS)
        self.assertEqual((data["refunds"][0]["amount"], data["refunds"][0]["status"]), ("100.00", "PROCESSED"))
        readable = json.dumps(data)
        self.assertNotIn("rfnd_P7_1", readable, "Razorpay's refund id is not the customer's")
        self.assertNotIn("Goodwill", readable, "an admin's refund note is not the customer's")

    def test_another_customers_payment_is_a_404_indistinguishable_from_one_that_does_not_exist(self):
        booking = self._accepted_booking(customer=self.other_customer)
        self.pay_advance(booking)
        theirs = self.payment_of(booking, ADVANCE)

        stranger = self.api_get(self.customer, "history-detail", theirs.id)
        missing = self.api_get(self.customer, "history-detail", uuid4())

        self.assertEqual((stranger.status_code, missing.status_code), (NOT_FOUND, NOT_FOUND))
        self.assertEqual(stranger.data, missing.data)

    def test_history_never_carries_a_signature_a_raw_gateway_body_or_a_secret(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        payment = self.payment_of(booking, ADVANCE)
        # The payment records themselves: no review marker (an admin concept)
        # either. The summary is the one customer response that says whether
        # a review is open, as a flag the page needs to show "Reconciliation
        # required".
        records = [
            self.api_get(self.customer, "history"),
            self.api_get(self.customer, "history-detail", payment.id),
            self.api_get(self.customer, "advance-status", booking.id),
        ]
        for response in (*records, self.api_get(self.customer, "summary", booking.id)):
            readable = json.dumps(response.data)
            for forbidden in ("a-valid-looking-signature", "razorpay_signature", "raw_response", KEY_SECRET, WEBHOOK_SECRET):
                self.assertNotIn(forbidden, readable)
        for response in records:
            readable = json.dumps(response.data)
            self.assertNotIn("needs_review", readable)
            self.assertNotIn("review_reason", readable)


# ---------------------------------------------------------------------------
# The admin's financial view
# ---------------------------------------------------------------------------


class AdminListOverHttpTests(ApiMixin, APITestCase):
    SPECS = (
        # label, phase, status, flagged for review
        ("captured", ADVANCE, Payment.Status.CAPTURED, False),
        ("partially_refunded", ADVANCE, Payment.Status.PARTIALLY_REFUNDED, False),
        ("failed", ADVANCE, Payment.Status.FAILED, False),
        ("pending", ADVANCE, Payment.Status.PENDING, False),
        ("authorized", ADVANCE, Payment.Status.AUTHORIZED, False),
        ("verification_failed", ADVANCE, Payment.Status.VERIFICATION_FAILED, False),
        ("flagged_open", ADVANCE, Payment.Status.ORDER_CREATED, True),
        ("flagged_paid", ADVANCE, Payment.Status.CAPTURED, True),
        ("refunded", ADVANCE, Payment.Status.REFUNDED, False),
        ("cancelled", ADVANCE, Payment.Status.CANCELLED, False),
        ("final_captured", FINAL, Payment.Status.CAPTURED, False),
        ("final_failed", FINAL, Payment.Status.FAILED, False),
    )

    def setUp(self):
        super().setUp()
        self.rows = {}
        for index, (label, phase, payment_status, flagged) in enumerate(self.SPECS, start=1):
            self.rows[label] = Payment.objects.create(
                booking=self._accepted_booking(), customer=self.customer, phase=phase, amount=Decimal(100 * index),
                currency="INR", status=payment_status, needs_review=flagged,
                review_reason="Amount mismatch (test)" if flagged else "",
            )

    def _ids(self, **query):
        response = self.api_get(self.admin, "admin-payment-list", **query)
        self.assertEqual(response.status_code, OK, response.data)
        return {row["id"] for row in response.data["results"]}

    def _expect(self, *labels):
        return {str(self.rows[label].id) for label in labels}

    def test_unfiltered_it_lists_every_payment_newest_first(self):
        response = self.api_get(self.admin, "admin-payment-list")
        self.assertEqual(response.data["count"], len(self.SPECS))
        self.assertEqual(response.data["results"][0]["id"], str(self.rows["final_failed"].id))
        self.assertEqual(response.data["results"][-1]["id"], str(self.rows["captured"].id))

    def test_each_outcome_chip_selects_what_it_says(self):
        expectations = {
            "successful": ("captured", "partially_refunded", "flagged_paid", "final_captured"),
            "failed": ("failed", "final_failed"),
            "pending": ("pending", "authorized"),
            "verification_failed": ("verification_failed",),
            "reconciliation_required": ("flagged_open", "flagged_paid"),
        }
        for outcome, labels in expectations.items():
            with self.subTest(outcome=outcome):
                self.assertEqual(self._ids(outcome=outcome), self._expect(*labels))

    def test_the_phase_filter_combines_with_every_outcome(self):
        self.assertEqual(self._ids(phase=FINAL), self._expect("final_captured", "final_failed"))
        self.assertEqual(self._ids(phase=FINAL, outcome="successful"), self._expect("final_captured"))
        self.assertEqual(self._ids(phase=FINAL, outcome="failed"), self._expect("final_failed"))
        self.assertEqual(self._ids(phase=ADVANCE, outcome="failed"), self._expect("failed"))
        self.assertEqual(self._ids(phase=ADVANCE, outcome="reconciliation_required"), self._expect("flagged_open", "flagged_paid"))
        self.assertEqual(self._ids(phase=FINAL, outcome="pending"), set())

    def test_the_older_filters_still_work(self):
        self.assertEqual(self._ids(needs_review="true"), self._expect("flagged_open", "flagged_paid"))
        self.assertEqual(self._ids(status="FAILED,PENDING"), self._expect("failed", "pending", "final_failed"))
        self.assertEqual(self._ids(status="REFUNDED"), self._expect("refunded"))

    def test_an_unknown_outcome_is_refused_not_silently_ignored(self):
        response = self.api_get(self.admin, "admin-payment-list", outcome="everything")
        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertIn("outcome", response.data)
        self.assertIn("reconciliation_required", str(response.data["outcome"]))

    def test_the_list_can_be_ordered_by_amount(self):
        ascending = self.api_get(self.admin, "admin-payment-list", ordering="amount").data["results"]
        self.assertEqual(ascending[0]["id"], str(self.rows["captured"].id))
        descending = self.api_get(self.admin, "admin-payment-list", ordering="-amount").data["results"]
        self.assertEqual(descending[0]["id"], str(self.rows["final_failed"].id))

    def test_a_row_has_the_whole_admin_shape(self):
        row = self.api_get(self.admin, "admin-payment-list", outcome="reconciliation_required").data["results"][0]
        self.assertEqual(set(row), ADMIN_ROW_KEYS)
        self.assertEqual(set(row["customer"]), {"id", "username", "full_name", "role"})
        self.assertTrue(row["needs_review"])
        self.assertEqual(row["review_reason"], "Amount mismatch (test)")

    def test_a_flagged_row_that_took_money_still_shows_paid_and_one_that_did_not_shows_the_flag(self):
        by_id = {
            row["id"]: row for row in self.api_get(self.admin, "admin-payment-list").data["results"]
        }
        self.assertEqual(by_id[str(self.rows["flagged_paid"].id)]["display_state"], "PAID")
        self.assertEqual(by_id[str(self.rows["flagged_open"].id)]["display_state"], "RECONCILIATION_REQUIRED")
        self.assertEqual(by_id[str(self.rows["authorized"].id)]["display_state"], "VERIFICATION_PENDING")
        self.assertEqual(by_id[str(self.rows["pending"].id)]["display_state"], "PROCESSING")
        self.assertEqual(by_id[str(self.rows["verification_failed"].id)]["display_state"], "FAILED")
        self.assertEqual(by_id[str(self.rows["cancelled"].id)]["display_state"], "CANCELLED")
        self.assertEqual(by_id[str(self.rows["refunded"].id)]["display_state"], "REFUNDED")


class AdminReadOnlyOverHttpTests(ApiMixin, APITestCase):
    """History is not editable: there is no route that writes a payment."""

    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.pay_advance(self.booking)
        self.payment = self.payment_of(self.booking, ADVANCE)

    def test_no_method_but_get_works_on_the_list_or_the_detail(self):
        self.client.force_authenticate(self.admin)
        list_url = reverse("payments:admin-payment-list")
        detail_url = reverse("payments:admin-payment-detail", args=[self.payment.id])
        before = (self.payment.status, self.payment.amount, Payment.objects.count())
        for method in ("post", "put", "patch", "delete"):
            for url in (list_url, detail_url):
                with self.subTest(method=method, url=url):
                    response = getattr(self.client, method)(url, {"status": "FAILED", "amount": "1.00"}, format="json")
                    self.assertEqual(response.status_code, NOT_ALLOWED)
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, self.payment.amount, Payment.objects.count()), before)

    def test_the_customer_routes_are_read_only_too(self):
        self.client.force_authenticate(self.customer)
        for method in ("post", "put", "patch", "delete"):
            for name, args in (("history", []), ("history-detail", [self.payment.id])):
                with self.subTest(method=method, route=name):
                    response = getattr(self.client, method)(reverse(f"payments:{name}", args=args), {}, format="json")
                    self.assertEqual(response.status_code, NOT_ALLOWED)

    def test_the_detail_is_the_payment_its_orders_and_its_whole_audit_trail(self):
        response = self.api_get(self.admin, "admin-payment-detail", self.payment.id)
        self.assertEqual(response.status_code, OK)
        data = response.data
        self.assertEqual(set(data), ADMIN_ROW_KEYS | {"events"})
        self.assertEqual(len(data["orders"]), 1)
        self.assertEqual(len(data["orders"][0]["transactions"]), 1)
        self.assertEqual(data["razorpay_payment_id"], data["orders"][0]["transactions"][0]["razorpay_payment_id"])
        for event in data["events"]:
            self.assertEqual(set(event), EVENT_KEYS)
        kinds = {event["event_type"] for event in data["events"]}
        self.assertTrue({"ORDER_CREATED", "CAPTURED"} <= kinds, kinds)
        self.assertEqual(
            len(data["events"]), PaymentEvent.objects.filter(payment=self.payment).count(), "the trail is complete"
        )

    def test_no_secret_signature_or_raw_gateway_body_reaches_the_admin_api(self):
        for response in (
            self.api_get(self.admin, "admin-payment-list"),
            self.api_get(self.admin, "admin-payment-detail", self.payment.id),
            self.api_get(self.admin, "admin-reconciliation"),
        ):
            readable = json.dumps(response.data)
            for forbidden in ("a-valid-looking-signature", "razorpay_signature", "raw_response", KEY_SECRET, WEBHOOK_SECRET):
                self.assertNotIn(forbidden, readable)

    def test_an_unknown_payment_is_a_404(self):
        for name, method in (("admin-payment-detail", "get"), ("admin-payment-reconcile", "post")):
            with self.subTest(route=name):
                response = (
                    self.api_get(self.admin, name, uuid4()) if method == "get" else self.api_post(self.admin, name, uuid4())
                )
                self.assertEqual(response.status_code, NOT_FOUND)
        self.assertEqual(
            self.api_post(self.admin, "admin-payment-resolve-review", uuid4(), body={"note": "x"}).status_code, NOT_FOUND
        )


class AdminActionsOverHttpTests(ApiMixin, APITestCase):
    def _paid(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        return booking, self.payment_of(booking, ADVANCE)

    def _paid_at_razorpay_but_unknown_to_us(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        self.gateway.pay(order["razorpay_order_id"])
        return booking, self.payment_of(booking, ADVANCE)

    # ---- reconcile ----------------------------------------------------

    def test_reconcile_reports_a_match_and_records_that_the_admin_checked(self):
        _booking, payment = self._paid()

        response = self.api_post(self.admin, "admin-payment-reconcile", payment.id)

        self.assertEqual(response.status_code, OK)
        self.assertEqual(set(response.data), {"result", "payment"})
        result = response.data["result"]
        self.assertEqual((result["status"], result["match"], result["findings"]), ("match", True, []))
        self.assertEqual(response.data["payment"]["id"], str(payment.id))
        checked = [event for event in response.data["payment"]["events"] if event["event_type"] == "RECONCILIATION_OK"]
        self.assertEqual(len(checked), 1)
        self.assertEqual(checked[0]["actor"]["username"], self.admin.username)

    def test_reconcile_flags_a_disagreement_and_changes_nothing_else(self):
        _booking, payment = self._paid_at_razorpay_but_unknown_to_us()

        response = self.api_post(self.admin, "admin-payment-reconcile", payment.id)

        self.assertEqual(response.status_code, OK)
        result = response.data["result"]
        self.assertEqual((result["status"], result["match"]), ("mismatch", False))
        self.assertIn("razorpay_captured_internal_pending", [finding["code"] for finding in result["findings"]])
        for finding in result["findings"]:
            self.assertEqual(set(finding), {"code", "detail"})
        flagged = response.data["payment"]
        self.assertTrue(flagged["needs_review"])
        self.assertEqual(
            (flagged["status"], flagged["amount"], flagged["display_state"]),
            ("ORDER_CREATED", "500.00", "RECONCILIATION_REQUIRED"),
            "recorded, never corrected",
        )

    def test_reconcile_while_razorpay_is_down_flags_nothing(self):
        _booking, payment = self._paid()
        self.gateway.outage = True
        response = self.api_post(self.admin, "admin-payment-reconcile", payment.id)
        self.assertEqual(response.status_code, OK)
        self.assertEqual(response.data["result"], {"status": "fetch_failed", "match": None, "findings": []})
        self.assertFalse(response.data["payment"]["needs_review"])

    # ---- resolve-review -----------------------------------------------

    def _flagged(self):
        _booking, payment = self._paid_at_razorpay_but_unknown_to_us()
        self.api_post(self.admin, "admin-payment-reconcile", payment.id)
        payment.refresh_from_db()
        self.assertTrue(payment.needs_review)
        return payment

    def test_a_review_is_closed_with_a_note_and_the_note_is_audited(self):
        payment = self._flagged()

        response = self.api_post(
            self.admin, "admin-payment-resolve-review", payment.id,
            body={"note": "  Confirmed in the Razorpay dashboard; customer refreshed.  "},
        )

        self.assertEqual(response.status_code, OK)
        self.assertEqual(set(response.data), ADMIN_ROW_KEYS | {"events"})
        self.assertFalse(response.data["needs_review"])
        self.assertEqual(response.data["status"], "ORDER_CREATED", "a sign-off changes nothing financial")
        signed_off = [e for e in response.data["events"] if e["event_type"] == "REVIEW_RESOLVED"]
        self.assertEqual(len(signed_off), 1)
        self.assertEqual(signed_off[0]["actor"]["username"], self.admin.username)
        self.assertEqual(signed_off[0]["metadata"], {"note": "Confirmed in the Razorpay dashboard; customer refreshed."})

    def test_a_review_cannot_be_closed_without_a_real_note(self):
        payment = self._flagged()
        for body in ({}, {"note": ""}, {"note": "   "}, {"note": "x" * 501}):
            with self.subTest(body=body):
                response = self.api_post(self.admin, "admin-payment-resolve-review", payment.id, body=body)
                self.assertEqual(response.status_code, BAD_REQUEST)
                self.assertIn("note", response.data)
        payment.refresh_from_db()
        self.assertTrue(payment.needs_review)
        self.assertFalse(PaymentEvent.objects.filter(payment=payment, event_type=EV.REVIEW_RESOLVED).exists())

    def test_a_payment_that_is_not_flagged_cannot_be_signed_off(self):
        _booking, payment = self._paid()
        response = self.api_post(self.admin, "admin-payment-resolve-review", payment.id, body={"note": "Looks fine."})
        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertIn("not marked for review", str(response.data["detail"]))

    def test_a_review_cannot_be_closed_twice(self):
        payment = self._flagged()
        self.assertEqual(
            self.api_post(self.admin, "admin-payment-resolve-review", payment.id, body={"note": "Done."}).status_code, OK
        )
        again = self.api_post(self.admin, "admin-payment-resolve-review", payment.id, body={"note": "Done again."})
        self.assertEqual(again.status_code, BAD_REQUEST)
        self.assertEqual(PaymentEvent.objects.filter(payment=payment, event_type=EV.REVIEW_RESOLVED).count(), 1)

    # ---- the overview -------------------------------------------------

    def test_the_overview_counts_what_is_waiting_on_a_person(self):
        empty = self.api_get(self.admin, "admin-reconciliation")
        self.assertEqual(empty.status_code, OK)
        self.assertEqual(set(empty.data), OVERVIEW_KEYS)
        self.assertEqual(empty.data["needs_review"], 0)
        self.assertIsNone(empty.data["last_checked_at"])
        self.assertEqual(empty.data["recent_findings"], [])

        payment = self._flagged()
        data = self.api_get(self.admin, "admin-reconciliation").data

        self.assertEqual(
            (data["needs_review"], data["needs_review_unsettled"], data["needs_review_settled"], data["needs_review_advance"], data["needs_review_final"]),
            (1, 1, 0, 1, 0),
        )
        self.assertIsNotNone(data["last_checked_at"])
        self.assertTrue(data["recent_findings"])
        for finding in data["recent_findings"]:
            self.assertEqual(set(finding), EVENT_KEYS)
            self.assertEqual(finding["event_type"], "RECONCILIATION_MISMATCH")
        self.assertEqual(data["recent_findings"][0]["payment_id"], str(payment.id))


# ---------------------------------------------------------------------------
# Razorpay's webhook, as an HTTP request
# ---------------------------------------------------------------------------


class WebhookOverHttpTests(ApiMixin, APITestCase):
    def _deliver(self, event, order, payment_id, *, event_id="evt_api_1", amount=50000, tamper=False, **headers):
        body, signature = signed_webhook(event, order_id=order["razorpay_order_id"], payment_id=payment_id, amount=amount)
        if tamper:
            body = body.replace(str(amount), "10", 1)
        self.client.force_authenticate(None)
        return self.client.post(
            reverse("payments:webhook"), data=body, content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature, HTTP_X_RAZORPAY_EVENT_ID=event_id, **headers,
        )

    def _order(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        return booking, order, self.gateway.pay(order["razorpay_order_id"])

    def test_a_signed_capture_settles_the_payment_and_the_customer_sees_it(self):
        booking, order, payment_id = self._order()

        response = self._deliver("payment.captured", order, payment_id)

        self.assertEqual(response.status_code, OK)
        self.assertEqual(response.data, {"status": "ok"}, "the acknowledgement carries nothing about the payment")
        summary = self.api_get(self.customer, "summary", booking.id).data
        self.assertEqual((summary["advance_state"], summary["work_eligible"]), ("PAID", True))

    def test_the_same_delivery_again_is_acknowledged_and_changes_nothing(self):
        booking, order, payment_id = self._order()
        self.assertEqual(self._deliver("payment.captured", order, payment_id).status_code, OK)
        snapshot = (PaymentTransaction.objects.count(), PaymentEvent.objects.filter(event_type=EV.CAPTURED).count())

        for _ in range(3):
            self.assertEqual(self._deliver("payment.captured", order, payment_id).status_code, OK)

        self.assertEqual((PaymentTransaction.objects.count(), PaymentEvent.objects.filter(event_type=EV.CAPTURED).count()), snapshot)
        self.assertEqual(snapshot, (1, 1))

    def test_a_webhook_then_the_browsers_verify_end_in_the_same_state_with_one_transaction(self):
        booking, order, payment_id = self._order()
        self._deliver("payment.captured", order, payment_id)

        verified = self.api_post(self.customer, "advance-verify", booking.id, body=verify_body(order, payment_id))

        self.assertEqual(verified.status_code, OK)
        self.assertEqual((verified.data["status"], verified.data["display_state"]), ("CAPTURED", "PAID"))
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(Payment.objects.filter(booking=booking).count(), 1)

    def test_a_forged_signature_is_refused_and_settles_nothing(self):
        booking, order, payment_id = self._order()
        body, _ = signed_webhook(
            "payment.captured", order_id=order["razorpay_order_id"], payment_id=payment_id, amount=50000
        )
        self.client.force_authenticate(None)
        response = self.client.post(
            reverse("payments:webhook"), data=body, content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="0" * 64, HTTP_X_RAZORPAY_EVENT_ID="evt_forged",
        )
        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_a_body_changed_after_signing_is_refused(self):
        booking, order, payment_id = self._order()
        response = self._deliver("payment.captured", order, payment_id, tamper=True)
        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.ORDER_CREATED)

    def test_a_stale_or_bogus_login_header_does_not_get_in_the_webhooks_way(self):
        booking, order, payment_id = self._order()
        response = self._deliver(
            "payment.captured", order, payment_id, HTTP_AUTHORIZATION="Bearer an.expired.token"
        )
        self.assertEqual(response.status_code, OK)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)

    def test_a_logged_in_user_is_no_more_trusted_than_a_stranger_on_the_webhook(self):
        _booking, order, payment_id = self._order()
        body, _ = signed_webhook(
            "payment.captured", order_id=order["razorpay_order_id"], payment_id=payment_id, amount=50000
        )
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            reverse("payments:webhook"), data=body, content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="not-the-signature", HTTP_X_RAZORPAY_EVENT_ID="evt_admin",
        )
        self.assertEqual(response.status_code, BAD_REQUEST)


# ---------------------------------------------------------------------------
# Rate limits
# ---------------------------------------------------------------------------


class RateLimitTests(ApiMixin, APITestCase):
    """The rest of the suite switches throttling off (settings/test.py), so
    these are the tests that turn the payment scopes back on."""

    def setUp(self):
        super().setUp()
        cache.clear()
        patcher = mock.patch.dict(
            PaymentRefreshThrottle.THROTTLE_RATES, {"payment_refresh": "3/min", "payment_action": "3/min"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)
        self.booking = self._accepted_booking()

    def _refresh(self, user=None, booking=None):
        return self.api_post(user or self.customer, "refresh", (booking or self.booking).id)

    def test_a_burst_of_refreshes_is_throttled_for_that_customer_only(self):
        for _ in range(3):
            self.assertEqual(self._refresh().status_code, OK)
        self.assertEqual(self._refresh().status_code, TOO_MANY)

        theirs = self._accepted_booking(customer=self.other_customer)
        self.assertEqual(self._refresh(self.other_customer, theirs).status_code, OK, "another account is unaffected")

    def test_refresh_and_order_creation_have_separate_budgets(self):
        for _ in range(4):
            self._refresh()
        self.assertEqual(self.api_post(self.customer, "advance-order-create", self.booking.id).status_code, CREATED)

    def test_order_creation_and_verification_share_the_payment_action_budget(self):
        order = None
        for _ in range(3):
            response = self.api_post(self.customer, "advance-order-create", self.booking.id)
            self.assertEqual(response.status_code, CREATED)
            order = response.data
        self.assertEqual(self.api_post(self.customer, "advance-order-create", self.booking.id).status_code, TOO_MANY)
        verify = self.api_post(self.customer, "advance-verify", self.booking.id, body=verify_body(order, "pay_x"))
        self.assertEqual(verify.status_code, TOO_MANY)

    def test_the_admin_reconcile_action_is_limited_too(self):
        self.order_via_api(self.booking)  # spends the customer's budget, not the admin's
        payment = self.payment_of(self.booking, ADVANCE)
        for _ in range(3):
            self.assertEqual(self.api_post(self.admin, "admin-payment-reconcile", payment.id).status_code, OK)
        self.assertEqual(self.api_post(self.admin, "admin-payment-reconcile", payment.id).status_code, TOO_MANY)

    def test_reading_is_never_limited_by_the_payment_scopes(self):
        for _ in range(5):
            self._refresh()
        for name in ("summary", "advance-status", "final-status"):
            self.assertEqual(self.api_get(self.customer, name, self.booking.id).status_code, OK)
        self.assertEqual(self.api_get(self.customer, "history").status_code, OK)


class RateLimitConfigurationTests(SimpleTestCase):
    def test_each_money_moving_view_uses_its_own_scope(self):
        self.assertEqual(PaymentRefreshView.throttle_classes, [PaymentRefreshThrottle])
        self.assertEqual(RazorpayWebhookView.throttle_classes, [PaymentWebhookThrottle])
        for view in (
            AdvancePaymentOrderCreateView, FinalPaymentOrderCreateView, AdvancePaymentVerifyView, FinalPaymentVerifyView,
            AdminPaymentReconcileView,
        ):
            with self.subTest(view=view.__name__):
                self.assertEqual(view.throttle_classes, [PaymentActionThrottle])

    def test_production_defines_both_rates(self):
        """Missing, DRF raises at request time in production — and the test
        settings blank every rate, so nothing else would notice."""
        from config.settings import base

        rates = base.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        for scope in ("payment_action", "payment_refresh", "payment_webhook"):
            with self.subTest(scope=scope):
                self.assertIn(scope, rates)
                requests, seconds = PaymentRefreshThrottle().parse_rate(rates[scope])
                self.assertGreater(requests, 0)
                self.assertGreater(seconds, 0)

    def test_the_refresh_rate_leaves_room_for_the_pages_bounded_poll(self):
        """The page polls every 6 s for at most 10 tries (one minute); the
        limit must not refuse a customer who simply waits."""
        from config.settings import base

        requests, seconds = PaymentRefreshThrottle().parse_rate(base.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["payment_refresh"])
        self.assertGreaterEqual(requests / seconds * 60, 10 + 3, "a full poll plus a few manual taps per minute")


# ---------------------------------------------------------------------------
# Query counts
# ---------------------------------------------------------------------------


class QueryCountTests(ApiMixin, APITestCase):
    """The lists load orders, transactions, refunds and actors in a fixed
    number of queries: ten payments must not cost ten times one."""

    def _queries(self, user, name, *args, **query):
        with CaptureQueriesContext(connection) as captured:
            response = self.api_get(user, name, *args, **query)
        self.assertEqual(response.status_code, OK)
        return len(captured), response

    def test_the_payment_lists_do_not_query_per_row(self):
        self.pay_advance(self._accepted_booking())
        self._queries(self.customer, "history")  # warm anything cached
        self._queries(self.admin, "admin-payment-list")
        one_history, _ = self._queries(self.customer, "history")
        one_admin, _ = self._queries(self.admin, "admin-payment-list")

        for _ in range(4):
            self.pay_advance(self._accepted_booking())

        many_history, history = self._queries(self.customer, "history")
        many_admin, admin = self._queries(self.admin, "admin-payment-list")
        self.assertEqual((history.data["count"], admin.data["count"]), (5, 5))
        self.assertEqual(many_history, one_history)
        self.assertEqual(many_admin, one_admin)

    def test_the_overviews_findings_do_not_query_per_actor(self):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"), currency="INR"
        )

        def finding(actor):
            PaymentEvent.objects.create(
                payment=payment, event_type=EV.RECONCILIATION_MISMATCH, actor=actor, description="finding"
            )

        finding(self.admin)
        self._queries(self.admin, "admin-reconciliation")
        one, _ = self._queries(self.admin, "admin-reconciliation")
        for number in range(6):
            finding(
                User.objects.create_user(
                    username=f"pay_actor_{number}", email=f"pay_actor_{number}@example.com", password=VALID_PASSWORD,
                    role="ADMIN", is_active=True, is_email_verified=True,
                )
            )
        many, response = self._queries(self.admin, "admin-reconciliation")
        self.assertEqual(len(response.data["recent_findings"]), 7)
        self.assertEqual(many, one)
