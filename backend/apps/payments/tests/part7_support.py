# File Path: backend/apps/payments/tests/part7_support.py
"""
Shared test support for the Part 7 payment tests (snapshot, 50/50 terms,
the advance/final workflow, refresh, completion, reconciliation, the
security statements).

Not a test module — its name does not match Django's `test*.py` pattern, so
the runner never collects it; the `test_part7_*` modules import from it.

What lives here:

  FakeRazorpay      A small in-memory stand-in for Razorpay: it hands out
                    order ids, remembers the payments a "checkout" made
                    against them and answers the four calls this app makes
                    (order.create / order.fetch / order.payments /
                    payment.fetch) from that memory, so a test describes
                    what *happened at Razorpay* ("the customer paid order
                    X, 500.00 INR, captured") and then drives the app the
                    way the browser, Razorpay's webhook or the customer's
                    refresh would. Signature *cryptography* is not faked
                    here: it is tested unmocked in
                    test_signature_verification.py; the stand-in only
                    decides whether the signature check passes.
  signed_webhook    A webhook body and its real HMAC signature.
  Part7Mixin        The Part 6 fixture (users, package, configured
                    gateway) plus the fake gateway, the payments feature
                    flag, and one-line helpers for every step of the
                    workflow: create an order, pay it by any of the three
                    channels, start work, mark ready, deliver.
  LogCapture        Collects everything logged during a block, for the
                    "no secret appears in a log" statement.
  ApiMixin          Part7Mixin plus one-line wrappers over the DRF test
                    client (`api_get` / `api_post` / `order_via_api`) for
                    the tests that drive the real endpoints, and
                    `verify_body` (what Razorpay Checkout hands the
                    browser).
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import logging
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import razorpay.errors
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework import status

from apps.bookings.models import Booking
from apps.bookings.services import DeliveryService, ProjectLifecycleService
from apps.configuration.models import FeatureFlags
from apps.configuration.services import invalidate
from apps.payments.models import Payment, PaymentEvent, PaymentOrder
from apps.payments.money import to_paise
from apps.payments.services import (
    PaymentOrderService,
    PaymentRefreshService,
    PaymentVerificationService,
    WebhookService,
)

from .test_order_creation import PaymentFixtureMixin

WEBHOOK_SECRET = "dummy_webhook_secret"  # what PaymentFixtureMixin configures
KEY_SECRET = "dummy_key_secret"  # likewise
GET_CLIENT = "apps.payments.services.RazorpayClientFactory.get_client"

ADVANCE = Payment.Phase.ADVANCE_PAYMENT
FINAL = Payment.Phase.FINAL_PAYMENT

# The HTTP answers the endpoint tests look for.
OK = status.HTTP_200_OK
CREATED = status.HTTP_201_CREATED
BAD_REQUEST = status.HTTP_400_BAD_REQUEST
FORBIDDEN = status.HTTP_403_FORBIDDEN
NOT_FOUND = status.HTTP_404_NOT_FOUND
NOT_ALLOWED = status.HTTP_405_METHOD_NOT_ALLOWED
TOO_MANY = status.HTTP_429_TOO_MANY_REQUESTS
NOT_LOGGED_IN = (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

_EVENT_STATUS = {"payment.captured": "captured", "payment.authorized": "authorized", "payment.failed": "failed"}


class FakeRazorpay:
    """In-memory Razorpay. `client` is what RazorpayClientFactory.get_client
    returns while the mixin's patch is active."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        # True: every call that goes to Razorpay's servers raises the SDK's
        # own ServerError — a network interruption, from the app's side.
        self.outage = False
        # False: the checkout signature check fails, as a forged one would.
        self.signature_valid = True
        self._orders = itertools.count(1)
        self._payments = itertools.count(1)
        self._clock = itertools.count(1_700_000_000)
        self.client = MagicMock(name="razorpay.Client")
        self.client.order.create.side_effect = self._order_create
        self.client.order.fetch.side_effect = self._order_fetch
        self.client.order.payments.side_effect = self._order_payments
        self.client.payment.fetch.side_effect = self._payment_fetch
        self.client.utility.verify_payment_signature.side_effect = self._verify_signature

    # ---- what the app can ask Razorpay -------------------------------

    def _guard(self):
        if self.outage:
            raise razorpay.errors.ServerError("Razorpay could not be reached (simulated outage).")

    def _order_create(self, data=None, **_):
        self._guard()
        order_id = f"order_P7_{next(self._orders)}"
        self.orders[order_id] = {
            "id": order_id, "entity": "order", "amount": data["amount"], "currency": data["currency"],
            "receipt": data.get("receipt"), "notes": data.get("notes", {}), "status": "created",
        }
        return dict(self.orders[order_id])

    def _order_fetch(self, order_id):
        self._guard()
        if order_id not in self.orders:
            raise razorpay.errors.BadRequestError("The id provided does not exist")
        return dict(self.orders[order_id])

    def _order_payments(self, order_id):
        self._guard()
        items = [dict(p) for p in self.payments.values() if p["order_id"] == order_id]
        return {"entity": "collection", "count": len(items), "items": items}

    def _payment_fetch(self, payment_id):
        self._guard()
        if payment_id not in self.payments:
            raise razorpay.errors.BadRequestError("The id provided does not exist")
        return dict(self.payments[payment_id])

    def _verify_signature(self, _params):
        if not self.signature_valid:
            raise razorpay.errors.SignatureVerificationError("Signature verification failed.")

    # ---- what happens at Razorpay (the test describes these) ---------

    def pay(self, order_id, *, status="captured", amount=None, currency=None, payment_id=None, **extra) -> str:
        """A customer's checkout attempt against `order_id`; returns the
        Razorpay payment id. Amount and currency default to the order's —
        pass others to describe a payment that does not match."""
        order = self.orders[order_id]
        payment_id = payment_id or f"pay_P7_{next(self._payments)}"
        entity = {
            "id": payment_id, "entity": "payment", "order_id": order_id,
            "amount": order["amount"] if amount is None else amount,
            "currency": order["currency"] if currency is None else currency,
            "status": status, "method": "upi", "bank": None, "wallet": None, "vpa": "customer@upi",
            "card_id": None, "email": "customer@example.com", "contact": "+919999999999",
            "created_at": next(self._clock),
        }
        entity.update(extra)
        self.payments[payment_id] = entity
        self._sync_order(order_id)
        return payment_id

    def set_status(self, payment_id, status, **extra):
        """Razorpay moves a payment on (an authorization is captured, a
        pending attempt fails)."""
        self.payments[payment_id]["status"] = status
        self.payments[payment_id].update(extra)
        self._sync_order(self.payments[payment_id]["order_id"])

    def _sync_order(self, order_id):
        statuses = {p["status"] for p in self.payments.values() if p["order_id"] == order_id}
        self.orders[order_id]["status"] = (
            "paid" if "captured" in statuses else "attempted" if statuses else "created"
        )


def signed_webhook(event: str, *, order_id: str, payment_id: str, amount: int, currency: str = "INR", **entity):
    """(raw_body, signature) for a payment.* webhook, signed with the
    webhook secret the fixture configures."""
    body_entity = {
        "id": payment_id, "order_id": order_id, "amount": amount, "currency": currency,
        "status": _EVENT_STATUS[event], "method": "upi",
    }
    body_entity.update(entity)
    payload = {
        "entity": "event", "event": event, "payload": {"payment": {"entity": body_entity}}, "created_at": 1700000000,
    }
    body = json.dumps(payload)
    return body, hmac.new(WEBHOOK_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()


def sign(body: str) -> str:
    return hmac.new(WEBHOOK_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()


class LogCapture:
    """Everything logged (at any level, by any logger) inside the block —
    formatted messages plus rendered tracebacks."""

    class _Handler(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.lines: list[str] = []
            self._formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")

        def emit(self, record):
            self.lines.append(self._formatter.format(record))

    def __enter__(self):
        self._handler = self._Handler()
        self._root = logging.getLogger()
        self._old_level = self._root.level
        self._root.setLevel(logging.DEBUG)
        self._root.addHandler(self._handler)
        return self

    def __exit__(self, *exc):
        self._root.removeHandler(self._handler)
        self._root.setLevel(self._old_level)
        return False

    @property
    def text(self) -> str:
        return "\n".join(self._handler.lines)


class Part7Mixin(PaymentFixtureMixin):
    """Part 6's fixture + the fake gateway + the payments feature flag +
    helpers for each step of the workflow."""

    def setUp(self):
        super().setUp()
        self.gateway = FakeRazorpay()
        patcher = patch(GET_CLIENT, return_value=self.gateway.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_payments_enabled(True)
        self.addCleanup(self.set_payments_enabled, False)
        self._event_ids = itertools.count(1)

    # ---- switches ----------------------------------------------------

    @staticmethod
    def set_payments_enabled(value: bool) -> None:
        flags = FeatureFlags.load()
        flags.payments_enabled = value
        flags.save()
        invalidate(FeatureFlags)

    @contextmanager
    def gateway_switched_off(self):
        """RazorpayClientFactory refuses, as it does when an admin has
        switched payments off."""
        with patch(GET_CLIENT, side_effect=ValidationError("Payments are not currently enabled on this platform.")):
            yield

    # ---- booking and payment lookups ---------------------------------

    @staticmethod
    def fresh(booking) -> Booking:
        return Booking.objects.select_related("status").get(pk=booking.pk)

    @staticmethod
    def payment_of(booking, phase) -> Payment:
        return Payment.objects.get(booking=booking, phase=phase)

    @staticmethod
    def event_types(payment) -> list[str]:
        return list(payment.events.order_by("id").values_list("event_type", flat=True))

    @staticmethod
    def count_events(payment, event_type) -> int:
        return PaymentEvent.objects.filter(payment=payment, event_type=event_type).count()

    # ---- the three ways a payment reaches the backend ----------------

    def create_order(self, booking, phase, *, customer=None) -> PaymentOrder:
        # A fresh read: eligibility depends on the project's *current*
        # status, and a booking object held since an earlier step in the
        # test would still carry the old one.
        booking = self.fresh(booking)
        return PaymentOrderService.create_order(booking, phase=phase, customer=customer or booking.customer)

    def checkout(self, order, *, status="captured", **kwargs) -> str:
        """The customer does their part at Razorpay; returns the payment id
        Razorpay Checkout would hand the browser."""
        return self.gateway.pay(order.razorpay_order_id, status=status, **kwargs)

    def verify(self, order, payment_id, *, signature="a-valid-looking-signature", customer=None) -> Payment:
        """The browser reports success: what POST …/verify/ ends up calling."""
        return PaymentVerificationService.verify_payment(
            order.id,
            razorpay_order_id=order.razorpay_order_id,
            razorpay_payment_id=payment_id,
            razorpay_signature=signature,
            customer=customer or order.payment.customer,
        )

    def webhook(self, event, order, payment_id, *, amount=None, currency=None, event_id=None, **entity):
        """Razorpay's webhook for `payment_id` on `order` (signed for real)."""
        body, signature = signed_webhook(
            event,
            order_id=order.razorpay_order_id,
            payment_id=payment_id,
            amount=to_paise(order.amount) if amount is None else amount,
            currency=order.currency if currency is None else currency,
            **entity,
        )
        return WebhookService.process_webhook(
            raw_body=body, signature=signature, event_id=event_id or f"evt_p7_{next(self._event_ids)}"
        )

    def refresh(self, booking, *, customer=None) -> dict:
        return PaymentRefreshService.refresh(booking, customer=customer or booking.customer)

    # ---- whole-step helpers ------------------------------------------

    def pay(self, booking, phase, *, via="verify", **checkout) -> Payment:
        """Create the phase's order, have the customer pay it, and let the
        backend learn of it through `via` (verify / webhook / refresh)."""
        order = self.create_order(booking, phase)
        payment_id = self.checkout(order, **checkout)
        if via == "verify":
            self.verify(order, payment_id)
        elif via == "webhook":
            self.webhook("payment.captured", order, payment_id)
        elif via == "refresh":
            self.refresh(booking)
        else:  # pragma: no cover — a typo in a test
            raise ValueError(via)
        return self.payment_of(booking, phase)

    def pay_advance(self, booking, **kwargs) -> Payment:
        return self.pay(booking, ADVANCE, **kwargs)

    def pay_final(self, booking, **kwargs) -> Payment:
        return self.pay(booking, FINAL, **kwargs)

    # ---- the project's own lifecycle ---------------------------------

    def start_work(self, booking) -> Booking:
        return ProjectLifecycleService.start_project(booking, developer=self.developer)

    def make_ready(self, booking) -> Booking:
        """in_progress → waiting_for_customer → ready_for_delivery."""
        booking = ProjectLifecycleService.mark_waiting_for_customer(booking, developer=self.developer)
        return ProjectLifecycleService.mark_ready_for_delivery(booking, developer=self.developer)

    def deliver(self, booking) -> Booking:
        """Submit the delivery (from waiting_for_customer or ready_for_delivery)."""
        DeliveryService.submit_delivery(
            self.fresh(booking), developer=self.developer, notes="All done.", final_url="https://example.com"
        )
        return self.fresh(booking)

    def booking_ready_for_final(self, *, customer=None) -> Booking:
        """Advance paid, work started, marked ready for delivery — the
        final payment is due, nothing is delivered yet."""
        booking = self._accepted_booking(customer=customer)
        self.pay_advance(booking)
        booking = self.start_work(self.fresh(booking))
        return self.make_ready(booking)

    def booking_delivered_final_due(self) -> Booking:
        """Advance paid and the project delivered; the final payment is the
        only thing between the customer and a completed project."""
        booking = self.booking_ready_for_final()
        return self.deliver(booking)


def verify_body(order, payment_id, signature="a-valid-looking-signature") -> dict:
    """What Razorpay Checkout hands the browser — and all the verify
    endpoints accept. `order` is the order-creation response."""
    return {
        "razorpay_order_id": order["razorpay_order_id"],
        "razorpay_payment_id": payment_id,
        "razorpay_signature": signature,
    }


class ApiMixin(Part7Mixin):
    """Part7Mixin (fixture, fake Razorpay, payments switched on) plus thin
    wrappers over the test client that name the endpoint and the caller.
    Mix in ahead of APITestCase."""

    def as_user(self, user):
        self.client.force_authenticate(user)  # None: not logged in
        return self.client

    def api_get(self, user, name, *args, **query):
        return self.as_user(user).get(reverse(f"payments:{name}", args=args), query)

    def api_post(self, user, name, *args, body=None):
        return self.as_user(user).post(reverse(f"payments:{name}", args=args), body or {}, format="json")

    def order_via_api(self, booking, phase=ADVANCE, user=None) -> dict:
        """Creates the phase's order through the endpoint and returns its
        response data."""
        name = "advance-order-create" if phase == ADVANCE else "final-order-create"
        response = self.api_post(user or booking.customer, name, booking.id)
        self.assertEqual(response.status_code, CREATED, getattr(response, "data", None))
        return response.data
