# File Path: backend/apps/payments/tests/test_part7_security.py
"""
Part 7 — the nine security statements, each as an executable claim:

  1. No Razorpay secret ever reaches the frontend.
  2. No secret appears in any API response.
  3. No secret appears in the logs.
  4. No customer can see another customer's payment.
  5. No developer can modify a payment's status.
  6. No amount sent by the frontend overrides the backend's amount.
  7. No status sent by the client overrides the backend's status.
  8. No duplicate webhook creates a duplicate transaction.
  9. No duplicate payment completes a project twice.

Every test drives the real endpoints (or the real webhook) rather than a
service, because the claim is about what a caller can make the system do —
and, where it says "never appears", it scans everything that came back, not
the fields the serializer was expected to carry.
"""

import base64
import json
from decimal import Decimal
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.bookings.models import BookingTimeline, NotificationEvent, ProjectDelivery
from apps.configuration.models import PaymentConfiguration
from apps.configuration.services import invalidate
from apps.payments.models import (
    Payment,
    PaymentEvent,
    PaymentOrder,
    PaymentTransaction,
    ProjectPriceSnapshot,
    Refund,
    WebhookEvent,
)
from apps.payments.services import ProjectCompletionService
from apps.payments.urls import urlpatterns as payment_urlpatterns

from .part7_support import (
    ADVANCE, BAD_REQUEST, FINAL, FORBIDDEN, KEY_SECRET, NOT_ALLOWED, NOT_LOGGED_IN, NOT_FOUND, OK, WEBHOOK_SECRET,
    ApiMixin, LogCapture, signed_webhook, verify_body,
)
from .test_order_creation import VALID_PASSWORD

User = get_user_model()
EV = PaymentEvent.EventType

# The names a secret travels under, and what a payer entered at Razorpay's
# checkout (kept on the transaction, never part of any response).
SECRET_NAMES = ("razorpay_key_secret", "razorpay_webhook_secret", "key_secret", "webhook_secret")
PAYER_DETAILS = ("customer@example.com", "+919999999999", "customer@upi")


def credentials(config):
    """Every spelling of the gateway's secrets that could leak: the two
    values, and the Basic-auth header Razorpay's API takes (base64 of
    `key_id:key_secret`)."""
    basic = base64.b64encode(f"{config.razorpay_key_id}:{KEY_SECRET}".encode()).decode()
    return (KEY_SECRET, WEBHOOK_SECRET, basic)


# ---------------------------------------------------------------------------
# Traffic: every kind of caller against every endpoint, successes and refusals
# ---------------------------------------------------------------------------


class TrafficMixin(ApiMixin):
    """ApiMixin that remembers every response it sees — body and headers —
    and can drive two whole projects through the payments API, with every
    kind of caller asking along the way, so a test can scan all of it."""

    def setUp(self):
        super().setUp()
        self.seen = []

    def remember(self, response):
        body = json.dumps(getattr(response, "data", None), default=str)
        self.seen.append((response.status_code, body + "\n" + json.dumps(dict(response.headers))))
        return response

    def api_get(self, user, name, *args, **query):
        return self.remember(super().api_get(user, name, *args, **query))

    def api_post(self, user, name, *args, body=None):
        return self.remember(super().api_post(user, name, *args, body=body))

    def deliver_webhook(self, event, order, payment_id, event_id, *, amount=50000, signature=None, **headers):
        body, valid_signature = signed_webhook(
            event, order_id=order["razorpay_order_id"], payment_id=payment_id, amount=amount
        )
        self.client.force_authenticate(None)
        return self.remember(
            self.client.post(
                reverse("payments:webhook"), data=body, content_type="application/json",
                HTTP_X_RAZORPAY_SIGNATURE=signature or valid_signature, HTTP_X_RAZORPAY_EVENT_ID=event_id, **headers,
            )
        )

    def sweep(self, booking):
        """Every read, as every caller; and the writes that are refused (or
        harmless) for the callers who may not make them."""
        payment = Payment.objects.filter(booking=booking).first()
        for user in (self.customer, self.developer, self.admin, self.other_customer, None):
            for name in ("advance-status", "final-status", "summary"):
                self.api_get(user, name, booking.id)
            for name in ("history", "admin-reconciliation", "admin-payment-list"):
                self.api_get(user, name)
            if payment is not None:
                self.api_get(user, "history-detail", payment.id)
                self.api_get(user, "admin-payment-detail", payment.id)
        for user in (self.developer, self.other_customer, None):
            for name in ("refresh", "advance-order-create", "final-order-create"):
                self.api_post(user, name, booking.id)
        if payment is not None:
            for user in (self.customer, self.developer, None):
                self.api_post(user, "admin-payment-reconcile", payment.id)
                self.api_post(user, "admin-payment-resolve-review", payment.id, body={"note": "n"})
            self.api_post(self.admin, "admin-payment-reconcile", payment.id)
            self.api_post(self.admin, "admin-payment-resolve-review", payment.id, body={"note": "Checked."})

    def drive_everything(self):
        """Two projects through every endpoint: the happy path; a short
        payment, a forged signature, an outage, a switched-off gateway;
        a webhook delivered, replayed, forged and tampered with."""
        # Project A: both payments, the whole way.
        a = self._accepted_booking()
        self.sweep(a)
        order = self.order_via_api(a)
        self.sweep(a)
        payment_id = self.gateway.pay(order["razorpay_order_id"])
        self.api_post(self.customer, "advance-verify", a.id, body=verify_body(order, payment_id))
        self.sweep(a)
        a = self.deliver(self.make_ready(self.start_work(self.fresh(a))))
        final = self.order_via_api(a, FINAL)
        final_payment_id = self.gateway.pay(final["razorpay_order_id"])
        self.deliver_webhook("payment.captured", final, final_payment_id, "evt_traffic_1")
        self.deliver_webhook("payment.captured", final, final_payment_id, "evt_traffic_1")  # a replay
        self.api_post(self.customer, "final-verify", a.id, body=verify_body(final, final_payment_id))
        self.api_post(self.customer, "refresh", a.id)
        self.sweep(a)

        # Project B: a short payment, a forged signature, an outage.
        b = self._accepted_booking()
        order = self.order_via_api(b)
        short = self.gateway.pay(order["razorpay_order_id"], amount=100)
        self.api_post(self.customer, "advance-verify", b.id, body=verify_body(order, short))  # amount mismatch
        self.gateway.signature_valid = False
        self.api_post(self.customer, "advance-verify", b.id, body=verify_body(order, short))  # bad signature
        self.gateway.signature_valid = True
        self.deliver_webhook("payment.captured", order, short, "evt_traffic_2", signature="0" * 64)  # forged
        self.deliver_webhook("payment.captured", order, short, "evt_traffic_3", amount=100)  # short, signed
        self.gateway.outage = True
        self.api_post(self.customer, "refresh", b.id)
        self.api_post(self.admin, "admin-payment-reconcile", self.payment_of(b, ADVANCE).id)
        self.gateway.outage = False
        self.api_post(self.admin, "admin-payment-reconcile", self.payment_of(b, ADVANCE).id)
        self.sweep(b)

        # Project C: no order at all — an outage, and a switched-off gateway.
        c = self._accepted_booking()
        self.gateway.outage = True
        self.api_post(self.customer, "advance-order-create", c.id)
        self.gateway.outage = False
        with self.gateway_switched_off():
            self.api_post(self.customer, "advance-order-create", c.id)
            self.api_post(self.customer, "refresh", c.id)
        self.sweep(c)


# ---------------------------------------------------------------------------
# 1 and 2 — no secret to the frontend, none in any response
# ---------------------------------------------------------------------------


class SecretsNeverReachTheFrontendTests(TrafficMixin, APITestCase):
    def test_the_public_configuration_carries_no_payment_secret(self):
        self.client.force_authenticate(None)
        response = self.client.get(reverse("configuration:public"))
        self.assertEqual(response.status_code, OK)
        text = json.dumps(response.data)
        for needle in (*credentials(self.payment_config), *SECRET_NAMES):
            self.assertNotIn(needle, text)

    def test_the_payment_settings_api_never_returns_a_secret_to_anyone(self):
        url = reverse("configuration:payment")
        self.addCleanup(invalidate, PaymentConfiguration)
        self.client.force_authenticate(self.admin)

        # Even the admin who saved them reads only whether they are set.
        got = self.client.get(url)
        self.assertEqual(got.status_code, OK)
        for field in ("razorpay_key_secret", "razorpay_webhook_secret"):
            self.assertNotIn(field, got.data, "write-only: accepted on save, never returned")
        self.assertTrue(got.data["razorpay_key_secret_is_set"])
        self.assertTrue(got.data["razorpay_webhook_secret_is_set"])
        for needle in credentials(self.payment_config):
            self.assertNotIn(needle, json.dumps(got.data))

        # A save does not echo what was saved.
        saved = self.client.patch(
            url,
            {"razorpay_key_secret": "rotated_key_value_1", "razorpay_webhook_secret": "rotated_hook_value_1"},
            format="json",
        )
        self.assertEqual(saved.status_code, OK, saved.data)
        for needle in ("rotated_key_value_1", "rotated_hook_value_1", KEY_SECRET, WEBHOOK_SECRET):
            self.assertNotIn(needle, json.dumps(saved.data))

        # And nobody else can read or write the settings at all.
        for user in (self.customer, self.developer, None):
            with self.subTest(caller=getattr(user, "role", "anonymous")):
                self.assertIn(self.as_user(user).get(url).status_code, NOT_LOGGED_IN)
                self.assertIn(
                    self.as_user(user).patch(url, {"razorpay_key_secret": "stolen"}, format="json").status_code,
                    NOT_LOGGED_IN,
                )

    def test_the_secrets_are_encrypted_in_the_database(self):
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT razorpay_key_secret, razorpay_webhook_secret FROM {PaymentConfiguration._meta.db_table}")
            raw_key_secret, raw_webhook_secret = cursor.fetchone()
        self.assertTrue(raw_key_secret and raw_webhook_secret)
        self.assertNotIn(KEY_SECRET, raw_key_secret)
        self.assertNotIn(WEBHOOK_SECRET, raw_webhook_secret)
        stored = PaymentConfiguration.objects.get()
        self.assertEqual((stored.razorpay_key_secret, stored.razorpay_webhook_secret), (KEY_SECRET, WEBHOOK_SECRET))

    def test_no_payments_response_carries_a_secret_or_a_payers_details_for_any_caller_at_any_stage(self):
        self.drive_everything()

        needles = (*credentials(self.payment_config), *SECRET_NAMES, *PAYER_DETAILS)
        for code, text in self.seen:
            for needle in needles:
                self.assertNotIn(needle, text, f"HTTP {code} response carried {needle!r}")

        # The scan is only worth something if it saw the whole range of
        # answers — and it can see the one public value that is allowed.
        self.assertGreater(len(self.seen), 150)
        self.assertTrue({200, 201, 400, 401, 403, 404} <= {code for code, _ in self.seen})
        self.assertTrue(
            any(self.payment_config.razorpay_key_id in text for _, text in self.seen),
            "the order response carries the public key id, which Checkout needs",
        )

    def test_the_order_response_carries_the_public_key_id_and_no_other_credential(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        self.assertEqual(order["razorpay_key_id"], self.payment_config.razorpay_key_id)
        self.assertTrue(order["razorpay_key_id"].startswith("rzp_test_"), "a key id, not a secret")
        text = json.dumps(order)
        for needle in (*credentials(self.payment_config), *SECRET_NAMES):
            self.assertNotIn(needle, text)


# ---------------------------------------------------------------------------
# 3 — no secret in the logs
# ---------------------------------------------------------------------------


class NoSecretInLogsTests(TrafficMixin, APITestCase):
    def _forbidden(self):
        return (*credentials(self.payment_config), "a-valid-looking-signature", *PAYER_DETAILS)

    def test_nothing_secret_is_logged_across_the_workflow_and_its_failures(self):
        with LogCapture() as logs:
            self.drive_everything()
        for needle in self._forbidden():
            self.assertNotIn(needle, logs.text)

    def test_a_logged_failure_leaves_secrets_and_request_data_out_of_the_log(self):
        """The one place the payments code logs is a failure after the money
        is recorded. Force it with a webhook in flight and read the log:
        it names the payment and the error, and nothing the request held."""
        booking = self.booking_delivered_final_due()
        order = self.order_via_api(booking, FINAL)
        payment_id = self.gateway.pay(order["razorpay_order_id"])
        body, signature = signed_webhook(
            "payment.captured", order_id=order["razorpay_order_id"], payment_id=payment_id, amount=50000,
            email="customer@example.com", contact="+919999999999",
        )

        with LogCapture() as logs, mock.patch(
            "apps.payments.services.ProjectCompletionService.complete_if_ready",
            side_effect=RuntimeError("completion exploded"),
        ):
            self.client.force_authenticate(None)
            response = self.client.post(
                reverse("payments:webhook"), data=body, content_type="application/json",
                HTTP_X_RAZORPAY_SIGNATURE=signature, HTTP_X_RAZORPAY_EVENT_ID="evt_log_1",
            )

        self.assertEqual(response.status_code, OK, "the webhook is acknowledged: the money is recorded")
        self.assertEqual(logs.text.count("Could not finalize payment"), 1, "the failure was logged, once")
        self.assertIn("completion exploded", logs.text)
        self.assertEqual(self.fresh(booking).status.code, "delivered", "and left for the next trigger to finish")
        for needle in (*self._forbidden(), signature, body, "HTTP_X_RAZORPAY_SIGNATURE"):
            self.assertNotIn(needle, logs.text)


# ---------------------------------------------------------------------------
# 4 — no customer sees another customer's payment
# ---------------------------------------------------------------------------


class CustomerIsolationTests(ApiMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.mine = self._accepted_booking()
        self.pay_advance(self.mine)
        self.my_payment = self.payment_of(self.mine, ADVANCE)
        self.my_transaction = PaymentTransaction.objects.get()
        self.my_order = self.my_payment.orders.get()
        # The other customer has a project, and an unpaid order, of their own.
        self.theirs = self._accepted_booking(customer=self.other_customer)
        self.their_order = self.order_via_api(self.theirs)

    def _identifiers_of_mine(self):
        return (
            str(self.mine.id), str(self.my_payment.id), self.my_transaction.razorpay_payment_id,
            self.my_order.razorpay_order_id,
        )

    def test_another_customer_reads_none_of_it(self):
        texts = []
        for name, args in (
            ("advance-status", [self.mine.id]), ("final-status", [self.mine.id]), ("summary", [self.mine.id]),
            ("history-detail", [self.my_payment.id]),
        ):
            with self.subTest(route=name):
                response = self.api_get(self.other_customer, name, *args)
                self.assertEqual(response.status_code, NOT_FOUND)
                texts.append(json.dumps(response.data))
        for name, args in (
            ("admin-reconciliation", []), ("admin-payment-list", []), ("admin-payment-detail", [self.my_payment.id]),
        ):
            with self.subTest(route=name):
                response = self.api_get(self.other_customer, name, *args)
                self.assertEqual(response.status_code, FORBIDDEN)
                texts.append(json.dumps(response.data))

        history = self.api_get(self.other_customer, "history")
        self.assertEqual(history.status_code, OK)
        self.assertLessEqual(
            {row["booking_id"] for row in history.data["results"]}, {str(self.theirs.id)},
            "whatever their history holds, it is theirs alone",
        )
        texts.append(json.dumps(history.data))

        for text in texts:
            for identifier in self._identifiers_of_mine():
                self.assertNotIn(identifier, text)

    def test_the_history_of_each_customer_is_their_own(self):
        self.pay_advance(self.theirs)
        mine = self.api_get(self.customer, "history").data
        theirs = self.api_get(self.other_customer, "history").data
        self.assertEqual({row["booking_id"] for row in mine["results"]}, {str(self.mine.id)})
        self.assertEqual({row["booking_id"] for row in theirs["results"]}, {str(self.theirs.id)})
        self.assertEqual((mine["count"], theirs["count"]), (1, 1))

    def test_a_customer_cannot_act_on_someone_elses_project(self):
        before = (Payment.objects.count(), PaymentOrder.objects.count(), PaymentEvent.objects.count())
        for name, body in (
            ("advance-order-create", {}), ("final-order-create", {}), ("refresh", {}),
            ("advance-verify", verify_body({"razorpay_order_id": self.my_order.razorpay_order_id}, "pay_x")),
            ("final-verify", verify_body({"razorpay_order_id": self.my_order.razorpay_order_id}, "pay_x")),
        ):
            with self.subTest(route=name):
                self.assertEqual(self.api_post(self.other_customer, name, self.mine.id, body=body).status_code, NOT_FOUND)
        self.assertEqual((Payment.objects.count(), PaymentOrder.objects.count(), PaymentEvent.objects.count()), before)

    def test_a_customer_cannot_lay_claim_to_someone_elses_payment_through_their_own_project(self):
        """The realistic attack: take another customer's Razorpay payment id
        and offer it against your own order, with a signature that checks
        out. Razorpay says that payment belongs to a different order."""
        response = self.api_post(
            self.other_customer, "advance-verify", self.theirs.id,
            body=verify_body(self.their_order, self.my_transaction.razorpay_payment_id),
        )

        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertNotIn(self.payment_of(self.theirs, ADVANCE).status, Payment.SETTLED_STATUSES)
        self.assertFalse(self.api_get(self.other_customer, "summary", self.theirs.id).data["work_eligible"])
        self.assertEqual(self.payment_of(self.mine, ADVANCE).status, Payment.Status.CAPTURED, "mine is untouched")
        self.assertEqual(PaymentTransaction.objects.count(), 1, "and no transaction was borrowed")


# ---------------------------------------------------------------------------
# 5 — no developer can modify a payment's status
# ---------------------------------------------------------------------------


class DeveloperCannotChangePaymentsTests(ApiMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.order = self.order_via_api(self.booking)
        self.payment = self.payment_of(self.booking, ADVANCE)

    def _footprint(self):
        payment = Payment.objects.get(pk=self.payment.pk)
        return (
            Payment.objects.count(), PaymentOrder.objects.count(), PaymentTransaction.objects.count(),
            PaymentEvent.objects.count(), payment.status, payment.amount, payment.needs_review,
        )

    def test_no_payments_route_lets_the_assigned_developer_write_anything(self):
        before = self._footprint()
        self.client.force_authenticate(self.developer)
        attempted = 0
        for pattern in payment_urlpatterns:
            if pattern.name == "webhook":
                continue
            # Routes under bookings/ are addressed by the booking, the rest by the payment.
            pk = self.booking.id if str(pattern.pattern).startswith("bookings/") else self.payment.id
            kwargs = {"pk": pk} if pattern.pattern.converters else {}
            url = reverse(f"payments:{pattern.name}", kwargs=kwargs)
            for method in ("post", "put", "patch", "delete"):
                with self.subTest(route=pattern.name, method=method):
                    response = getattr(self.client, method)(
                        url, {"status": "CAPTURED", "amount": "1.00", "note": "approved"}, format="json"
                    )
                    # 403: not their route. 405: one they may read, but not write.
                    self.assertIn(response.status_code, (FORBIDDEN, NOT_ALLOWED))
                    attempted += 1
        self.assertGreaterEqual(attempted, 60, "every payments route, four write methods each")
        self.assertEqual(self._footprint(), before)

    def test_a_developer_cannot_start_work_on_a_project_whose_advance_is_unverified(self):
        self.client.force_authenticate(self.developer)
        refused = self.client.post(reverse("bookings:start", args=[self.booking.id]), {}, format="json")
        self.assertEqual(refused.status_code, BAD_REQUEST)
        self.assertEqual(self.fresh(self.booking).status.code, "accepted")

        # Once the backend itself has verified the advance, the same call works.
        self.pay_advance(self.booking)
        self.client.force_authenticate(self.developer)
        started = self.client.post(reverse("bookings:start", args=[self.booking.id]), {}, format="json")
        self.assertEqual(started.status_code, OK, started.data)
        self.assertEqual(self.fresh(self.booking).status.code, "in_progress")

    def test_nobody_can_complete_a_delivered_project_without_a_verified_final_payment(self):
        """The developer is turned away at the door (the customer's action);
        the customer — and an admin, who may accept on the customer's behalf
        — reach the rule itself, and it holds for both."""
        booking = self.booking_delivered_final_due()
        for user, expected in ((self.developer, FORBIDDEN), (self.admin, BAD_REQUEST), (self.customer, BAD_REQUEST)):
            with self.subTest(caller=user.role):
                self.client.force_authenticate(user)
                response = self.client.post(reverse("bookings:delivery-accept", args=[booking.id]), {}, format="json")
                self.assertEqual(response.status_code, expected)
        self.assertEqual(self.fresh(booking).status.code, "delivered")
        self.assertFalse(ProjectDelivery.objects.get(booking=booking).accepted_at)

    def test_the_booking_api_has_no_way_to_set_a_payment_or_a_status(self):
        draft = self._draft_booking()
        self.client.force_authenticate(self.customer)
        self.client.patch(
            reverse("bookings:detail", args=[draft.id]),
            {"status": "completed", "payment_status": "FULLY_PAID", "advance_paid": True, "amount_paid": "1000.00"},
            format="json",
        )
        self.assertEqual(self.fresh(draft).status.code, "draft")
        self.assertFalse(Payment.objects.filter(booking=draft).exists())

    def test_the_money_ledger_is_read_only_in_the_django_admin_for_everyone(self):
        superuser = User.objects.create_user(
            username="pay_root", email="pay_root@example.com", password=VALID_PASSWORD, role="ADMIN",
            is_staff=True, is_superuser=True, is_active=True, is_email_verified=True,
        )
        request = RequestFactory().get("/")
        for model in (Payment, PaymentOrder, PaymentTransaction, Refund, PaymentEvent, WebhookEvent, ProjectPriceSnapshot):
            model_admin = django_admin.site._registry[model]
            for user in (self.admin, superuser):
                request.user = user
                with self.subTest(model=model.__name__, user=user.username):
                    self.assertFalse(model_admin.has_add_permission(request))
                    self.assertFalse(model_admin.has_change_permission(request))
                    self.assertFalse(model_admin.has_delete_permission(request))


# ---------------------------------------------------------------------------
# 6 and 7 — nothing the browser sends overrides the backend
# ---------------------------------------------------------------------------


class BrowserCannotOverrideTheBackendTests(ApiMixin, APITestCase):
    def test_no_amount_the_browser_sends_reaches_the_order(self):
        sends = {
            "json body": lambda url: self.client.post(
                url, {"amount": "1.00", "amount_paise": 100, "currency": "USD"}, format="json"
            ),
            "form body": lambda url: self.client.post(url, {"amount": "1.00", "amount_paise": "100", "currency": "USD"}),
            "query string": lambda url: self.client.post(url + "?amount=1.00&amount_paise=100&currency=USD", {}, format="json"),
        }
        for how, send in sends.items():
            with self.subTest(how=how):
                booking = self._accepted_booking()
                self.client.force_authenticate(self.customer)
                response = send(reverse("payments:advance-order-create", args=[booking.id]))
                self.assertEqual(response.status_code, 201)
                self.assertEqual(
                    (response.data["amount"], response.data["amount_paise"], response.data["currency"]),
                    ("500.00", 50000, "INR"),
                )
                at_razorpay = self.gateway.orders[response.data["razorpay_order_id"]]
                self.assertEqual((at_razorpay["amount"], at_razorpay["currency"]), (50000, "INR"))

    def test_no_amount_the_browser_claims_is_believed_at_verification(self):
        # Razorpay captured 500.00; the browser says 999,999.
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        payment_id = self.gateway.pay(order["razorpay_order_id"])
        claims = {"amount": "999999.00", "amount_paise": 99999900, "currency": "USD", "amount_paid": "999999.00"}
        response = self.api_post(self.customer, "advance-verify", booking.id, body={**verify_body(order, payment_id), **claims})
        self.assertEqual(response.status_code, OK)
        self.assertEqual(response.data["amount"], "500.00")
        summary = self.api_get(self.customer, "summary", booking.id).data
        self.assertEqual((summary["amount_paid"], summary["amount_due"]), ("500.00", "500.00"))

        # Razorpay received 1.00; the browser says it paid 500.00.
        short = self._accepted_booking()
        order = self.order_via_api(short)
        payment_id = self.gateway.pay(order["razorpay_order_id"], amount=100)
        response = self.api_post(
            self.customer, "advance-verify", short.id,
            body={**verify_body(order, payment_id), "amount": "500.00", "amount_paise": 50000},
        )
        self.assertEqual(response.status_code, BAD_REQUEST)
        payment = self.payment_of(short, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.VERIFICATION_FAILED)
        self.assertTrue(payment.needs_review, "a short payment is a person's to look at")
        summary = self.api_get(self.customer, "summary", short.id).data
        self.assertEqual((summary["amount_paid"], summary["work_eligible"]), ("0.00", False))

    def test_no_status_the_client_sends_is_believed(self):
        claims = {
            "status": "CAPTURED", "is_paid": True, "display_state": "PAID", "razorpay_status": "captured",
            "payment_status": "CAPTURED",
        }
        for razorpay_says, expected_status, expected_http in (
            ("failed", Payment.Status.VERIFICATION_FAILED, BAD_REQUEST),
            ("created", Payment.Status.PENDING, BAD_REQUEST),
            ("authorized", Payment.Status.AUTHORIZED, OK),
        ):
            with self.subTest(razorpay_says=razorpay_says):
                booking = self._accepted_booking()
                order = self.order_via_api(booking)
                payment_id = self.gateway.pay(order["razorpay_order_id"], status=razorpay_says)

                response = self.api_post(
                    self.customer, "advance-verify", booking.id, body={**verify_body(order, payment_id), **claims}
                )

                self.assertEqual(response.status_code, expected_http)
                payment = self.payment_of(booking, ADVANCE)
                self.assertEqual(payment.status, expected_status)
                self.assertNotIn(payment.status, Payment.SETTLED_STATUSES)
                summary = self.api_get(self.customer, "summary", booking.id).data
                self.assertNotEqual(summary["advance_state"], "PAID")
                self.assertFalse(summary["work_eligible"])
                self.assertFalse(summary["is_advance_captured"])

    def test_a_checkout_callback_with_a_signature_that_does_not_verify_unlocks_nothing(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        payment_id = self.gateway.pay(order["razorpay_order_id"])  # captured at Razorpay...
        self.gateway.signature_valid = False  # ...but the callback was not signed by Razorpay

        response = self.api_post(self.customer, "advance-verify", booking.id, body=verify_body(order, payment_id))

        self.assertEqual(response.status_code, BAD_REQUEST)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.VERIFICATION_FAILED)
        self.assertFalse(self.api_get(self.customer, "summary", booking.id).data["work_eligible"])
        self.client.force_authenticate(self.developer)
        self.assertEqual(self.client.post(reverse("bookings:start", args=[booking.id]), {}, format="json").status_code, BAD_REQUEST)

    def test_a_refresh_says_nothing_the_backend_does_not_already_know(self):
        booking = self._accepted_booking()
        self.order_via_api(booking)  # unpaid at Razorpay
        response = self.api_post(
            self.customer, "refresh", booking.id,
            body={"status": "CAPTURED", "is_paid": True, "amount": "500.00", "razorpay_payment_id": "pay_forged"},
        )
        self.assertEqual(response.data["result"], {"status": "unchanged", "refreshed": True})
        self.assertEqual(response.data["summary"]["advance_state"], "DUE")
        self.assertFalse(PaymentTransaction.objects.exists())

    def test_the_price_of_the_package_today_does_not_change_what_is_owed(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        self.package.starting_price = Decimal("9000.00")
        self.package.save()
        booking = self.make_ready(self.start_work(self.fresh(booking)))

        final = self.order_via_api(booking, FINAL)

        self.assertEqual((final["amount"], final["amount_paise"]), ("500.00", 50000))
        self.assertEqual(self.api_get(self.customer, "summary", booking.id).data["total_amount"], "1000.00")


# ---------------------------------------------------------------------------
# 8 and 9 — duplicates change nothing
# ---------------------------------------------------------------------------


class DuplicateEventsTests(ApiMixin, APITestCase):
    def _deliver(self, event, order, payment_id, event_id, *, amount=50000):
        body, signature = signed_webhook(
            event, order_id=order["razorpay_order_id"], payment_id=payment_id, amount=amount
        )
        self.client.force_authenticate(None)
        return self.client.post(
            reverse("payments:webhook"), data=body, content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature, HTTP_X_RAZORPAY_EVENT_ID=event_id,
        )

    def test_no_duplicate_webhook_creates_a_second_transaction(self):
        booking = self._accepted_booking()
        order = self.order_via_api(booking)
        payment_id = self.gateway.pay(order["razorpay_order_id"])

        self.assertEqual(self._deliver("payment.authorized", order, payment_id, "evt_dup_a").status_code, OK)
        for _ in range(5):  # Razorpay retries the very same delivery
            self.assertEqual(self._deliver("payment.captured", order, payment_id, "evt_dup_c").status_code, OK)
        for event_id in ("evt_dup_c2", "evt_dup_c3"):  # and announces the same payment under new event ids
            self.assertEqual(self._deliver("payment.captured", order, payment_id, event_id).status_code, OK)
        self.api_post(self.customer, "advance-verify", booking.id, body=verify_body(order, payment_id))
        self.api_post(self.customer, "refresh", booking.id)

        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertEqual(PaymentTransaction.objects.get().razorpay_payment_id, payment_id)
        self.assertEqual(PaymentEvent.objects.filter(event_type=EV.CAPTURED).count(), 1)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.CAPTURED)
        self.assertEqual(
            sorted(WebhookEvent.objects.values_list("razorpay_event_id", flat=True)),
            ["evt_dup_a", "evt_dup_c", "evt_dup_c2", "evt_dup_c3"], "one row per distinct delivery, however many retries",
        )
        self.assertEqual(self.api_get(self.customer, "summary", booking.id).data["amount_paid"], "500.00")

    def _completion_footprint(self, booking):
        timeline = BookingTimeline.objects.filter(booking=booking)
        notices = NotificationEvent.objects.filter(
            booking=booking, event_type=NotificationEvent.EventType.PROJECT_COMPLETED
        )
        return {
            "moved_to_completed": timeline.filter(
                event_type=BookingTimeline.EventType.STATUS_CHANGED, to_status__code="completed"
            ).count(),
            "delivery_accepted": timeline.filter(event_type=BookingTimeline.EventType.DELIVERY_ACCEPTED).count(),
            "project_completed": timeline.filter(event_type=BookingTimeline.EventType.PROJECT_COMPLETED).count(),
            "fully_paid_recorded": PaymentEvent.objects.filter(
                payment__booking=booking, event_type=EV.PROJECT_PAYMENT_COMPLETED
            ).count(),
            "customer_notices": notices.filter(recipient=self.customer).count(),
            "developer_notices": notices.filter(recipient=self.developer).count(),
        }

    def test_no_duplicate_payment_completes_a_project_twice(self):
        booking = self.booking_delivered_final_due()
        order = self.order_via_api(booking, FINAL)
        payment_id = self.gateway.pay(order["razorpay_order_id"])
        verified = self.api_post(self.customer, "final-verify", booking.id, body=verify_body(order, payment_id))
        self.assertEqual(verified.status_code, OK)
        self.assertEqual(self.fresh(booking).status.code, "completed")
        footprint = self._completion_footprint(booking)
        self.assertEqual(set(footprint.values()), {1}, footprint)
        accepted_at = ProjectDelivery.objects.get(booking=booking).accepted_at

        # Everything that can announce the same payment again, in turn.
        self.assertEqual(
            self.api_post(self.customer, "final-verify", booking.id, body=verify_body(order, payment_id)).status_code, OK,
            "the browser retrying is acknowledged, not re-processed",
        )
        for _ in range(3):
            self._deliver("payment.captured", order, payment_id, "evt_done_1")
        self._deliver("payment.captured", order, payment_id, "evt_done_2")  # the same payment, a new event id
        for _ in range(2):
            self.api_post(self.customer, "refresh", booking.id)
        self.api_post(self.admin, "admin-payment-reconcile", self.payment_of(booking, FINAL).id)
        # A genuine second payment against the same order: Razorpay captured twice.
        second_payment_id = self.gateway.pay(order["razorpay_order_id"])
        self._deliver("payment.captured", order, second_payment_id, "evt_done_3")
        # The completion step itself, as a sweep or the delivery hook would call it.
        self.assertFalse(ProjectCompletionService.complete_if_ready(booking.id))
        # The customer accepting by hand, too late.
        self.client.force_authenticate(self.customer)
        late = self.client.post(reverse("bookings:delivery-accept", args=[booking.id]), {}, format="json")
        self.assertEqual(late.status_code, BAD_REQUEST)

        self.assertEqual(self._completion_footprint(booking), footprint)
        self.assertEqual(ProjectDelivery.objects.get(booking=booking).accepted_at, accepted_at)
        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertTrue(
            self.payment_of(booking, FINAL).needs_review,
            "the second charge is not hidden: it is flagged for a person to refund",
        )
        self.assertEqual(
            PaymentTransaction.objects.filter(
                payment_order__payment=self.payment_of(booking, FINAL), status=PaymentTransaction.Status.CAPTURED
            ).count(),
            2, "both captures of the final payment are on record, neither was dropped",
        )
