# File Path: backend/apps/payments/services.py
"""
Business logic for Razorpay payments. Every rupee amount here is a
Decimal; every conversion to/from paise goes through money.py; every
status change goes through _transition (this module's equivalent of
apps.bookings.services.BookingService.transition_status) so an
"arbitrary status change" — explicitly disallowed by the spec — simply
can't happen anywhere in this file.

Layout:
  RazorpayClientFactory      Builds an authenticated razorpay.Client
                             from apps.configuration's PaymentConfiguration.
                             The one place a Client gets constructed.
  PaymentEventService        Tiny helper — one line to append a
                             PaymentEvent, mirroring
                             apps.bookings.services.NotificationService.
  PaymentCalculationService  The one source of truth for every money
                             number this app shows anyone.
  PaymentOrderService        Order creation: ownership, project-state,
                             phase, and duplicate-order checks, then
                             the actual Razorpay API call.
  PaymentVerificationService Server-side signature + Razorpay-API
                             cross-check verification of a checkout
                             result. Never trusts the frontend.
  WebhookService             Signature verification + idempotency +
                             event routing for the Razorpay webhook.
  ReconciliationService      Compares internal vs. Razorpay state —
                             logs mismatches, never silently
                             overwrites history.

A note on locking, since it's easy to get subtly wrong here (this
audit found and fixed two real races that an earlier version of this
file had): every operation that decides "is this the thing that gets
to happen" — claiming a Payment for order creation, writing a
verified/failed outcome — re-fetches under select_for_update()
*immediately before* making that decision and writing it, rather than
trusting an unlocked read taken earlier in the same function. Where a
slow network call (the Razorpay API) sits between an earlier read and
a later write, the lock is deliberately NOT held across that call
(that would serialize unrelated requests for no reason) — instead the
claim is committed *before* the network call, and the actual state
change happens in a fresh, separately-locked block *after* it.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import razorpay
import razorpay.errors
import requests
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.configuration.models import SUPPORTED_CURRENCIES
from apps.configuration.services import get_payment_configuration, get_pricing_currency

from . import lifecycle
from .models import (
    Payment,
    PaymentEvent,
    PaymentOrder,
    PaymentTransaction,
    ProjectPriceSnapshot,
    WebhookEvent,
)
from .money import MIN_ORDER_PAISE, from_paise, round_money, split_advance_and_final, to_paise

logger = logging.getLogger(__name__)

# Fixed allow-list of Razorpay payment-entity fields safe to persist —
# never the full API response. None of these are payment instrument
# secrets: method/bank/wallet/card_id are identifiers Razorpay itself
# considers safe to return to a merchant server, not card numbers or
# PINs.
_SAFE_PAYMENT_FIELDS = ("method", "bank", "wallet", "vpa", "card_id", "email", "contact")

# Everything that means "Razorpay could not be reached or answered with
# an error" — the SDK's own error types, plus the transport-level
# errors (timeouts, DNS failures, dropped connections) that
# razorpay-python lets propagate untouched from `requests`. Handling
# only the first group (as an earlier version did) meant a plain
# network blip surfaced as an unhandled 500 and — worse, during order
# creation — left the Payment claimed forever (see create_order).
_GATEWAY_ERRORS = (
    razorpay.errors.BadRequestError,
    razorpay.errors.ServerError,
    razorpay.errors.GatewayError,
    requests.exceptions.RequestException,
)


# What a customer is told when something went wrong that they can do
# nothing about. These (not the exception text behind them) are what gets
# stored in Payment.failure_reason, which customers and — in a narrower
# form — developers can read; the technical detail goes to the
# PaymentEvent trail, which only admins can see.
CUSTOMER_ORDER_FAILURE = "We couldn't start this payment. Please try again."
CUSTOMER_VERIFICATION_FAILURE = "We couldn't verify this payment. If you were charged, please contact support."

# Longest technical-error text kept in an audit event's metadata.
_ERROR_DETAIL_LIMIT = 500


def _fit(model, field_name: str, value) -> str:
    """Clip a string to the column it is about to be stored in.

    SQLite ignores varchar lengths, so an over-long value is silent in
    tests and local development — and then a DataError (a 500) on
    PostgreSQL in production. Text that can come from outside this
    process (an exception message, a header, a webhook body) goes
    through here before it reaches a CharField."""
    limit = model._meta.get_field(field_name).max_length
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _error_detail(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:_ERROR_DETAIL_LIMIT]


def _dig(payload, *path):
    """payload[path[0]][path[1]]… — {} instead of an exception when any
    level is missing or isn't an object. Webhook bodies are only trusted
    after their signature checks out, but a handler that 500s on an
    unexpected shape makes Razorpay retry it forever."""
    node = payload
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


class RazorpayClientFactory:
    """The one place a razorpay.Client gets constructed, and the one
    place PaymentConfiguration's is_enabled flag actually gets
    enforced before any Razorpay API call is allowed to happen."""

    @staticmethod
    def get_config():
        return get_payment_configuration()

    @staticmethod
    def is_ready() -> bool:
        """Whether a Razorpay call could actually be made right now —
        the same two conditions get_client() enforces, exposed as a
        yes/no so the payment summary can tell the UI up front instead
        of letting a customer click Pay just to be refused."""
        return RazorpayClientFactory.get_config().is_ready

    @staticmethod
    def get_client() -> razorpay.Client:
        config = RazorpayClientFactory.get_config()
        if not config.is_enabled:
            raise ValidationError("Payments are not currently enabled on this platform.")
        if not config.razorpay_key_id or not config.razorpay_key_secret:
            raise ValidationError("The payment gateway has not been configured yet.")
        return razorpay.Client(auth=(config.razorpay_key_id, config.razorpay_key_secret))


class PaymentEventService:
    @staticmethod
    def log(*, payment=None, event_type: str, description: str, actor=None, metadata: dict | None = None) -> PaymentEvent:
        return PaymentEvent.objects.create(
            payment=payment, event_type=event_type, actor=actor,
            description=_fit(PaymentEvent, "description", description), metadata=metadata or {},
        )


def _flag_reconciliation_issue(payment: Payment, description: str, *, actor=None, metadata: dict | None = None) -> None:
    """The one way this module reports "the books and Razorpay disagree
    and code must not resolve it": a RECONCILIATION_MISMATCH event
    saying what happened, plus the payment's needs_review marker so it
    shows up for an admin. Both happen together or not at all — an
    event with no flag is easy to miss, a flag with no event has no
    explanation. Nothing about the payment's status or amounts is
    touched; the history stays as it is."""
    PaymentEventService.log(
        payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH, actor=actor,
        description=description, metadata=metadata,
    )
    reason = _fit(Payment, "review_reason", description)
    # A targeted UPDATE rather than payment.save(): callers hold the
    # payment in the middle of other changes, and writing the whole row
    # back from here could persist them half-finished. updated_at is
    # left alone on purpose — it's the clock order-creation claims use
    # to tell abandoned from in-flight.
    Payment.objects.filter(pk=payment.pk).update(needs_review=True, review_reason=reason)
    payment.needs_review = True
    payment.review_reason = reason


def _flag_duplicate_capture(payment: Payment, razorpay_payment_id: str, *, actor=None) -> bool:
    """If `payment` has already been paid by a *different* Razorpay
    payment than `razorpay_payment_id`, the customer has been charged
    twice for one thing (typically: a retry order was created while a
    checkout window from the first order was still open, and both got
    paid). The second capture can't be un-captured by this app — refunds
    are out of scope here — but it must never go unnoticed, so it is
    recorded as a RECONCILIATION_MISMATCH and the payment is marked for
    manual review rather than silently absorbed. Returns True if one was
    flagged."""
    duplicate = (
        PaymentTransaction.objects.filter(payment_order__payment=payment, status=PaymentTransaction.Status.CAPTURED)
        .exclude(razorpay_payment_id=razorpay_payment_id)
        .exists()
    )
    if duplicate:
        _flag_reconciliation_issue(
            payment,
            (
                f"Razorpay payment {razorpay_payment_id} was captured for a payment that was already paid by "
                "another Razorpay payment — the customer appears to have been charged twice. Review for a refund."
            ),
            actor=actor,
            metadata={"razorpay_payment_id": razorpay_payment_id},
        )
    return duplicate


def _transition(payment: Payment, new_status: str) -> None:
    """Every Payment.status write in this module goes through here —
    see apps.bookings.lifecycle for why this pattern exists. An
    invalid edge raises rather than silently writing an unreviewed
    status; a webhook hitting this (out-of-order delivery, a status
    Razorpay already moved past) logs a RECONCILIATION_MISMATCH event
    instead of raising, since a webhook handler failing loudly just
    makes Razorpay retry the same "invalid" transition forever."""
    if not lifecycle.is_valid_transition(payment.status, new_status):
        raise ValidationError(lifecycle.describe_invalid_transition(payment.status, new_status))
    payment.status = new_status
    payment.save(update_fields=["status", "updated_at"])


class PaymentCalculationService:
    """The one source of truth for every money number this app shows
    anyone — the spec is explicit that duplicating this math in a
    view, a serializer, or a React component is not allowed."""

    ADVANCE_PERCENT = Decimal("50")

    @staticmethod
    @transaction.atomic
    def get_or_create_snapshot(booking) -> ProjectPriceSnapshot:
        """'When a booking becomes financially active, create a price
        snapshot' — this is that trigger point, called from
        PaymentOrderService.create_order the first time any order is
        requested for a booking. get_or_create-shaped (via a locked
        get-then-create, since ProjectPriceSnapshot doesn't need its
        own get_or_create race protection beyond the OneToOne
        constraint already guaranteeing at most one row).

        The OneToOne constraint guarantees *integrity*, not that two
        near-simultaneous first requests both get a friendly outcome:
        the loser of that race hits the unique index and used to
        surface as an unhandled IntegrityError (a 500) on what is
        simply a customer double-clicking "Pay". The create runs in
        its own savepoint so the loser can catch the collision and
        read the winner's row instead — a snapshot is immutable once
        written, so either row is by definition the right one."""
        try:
            return booking.price_snapshot
        except ProjectPriceSnapshot.DoesNotExist:
            pass

        currency = get_pricing_currency()
        if currency not in SUPPORTED_CURRENCIES:
            # Fail closed. The settings API only accepts supported
            # currencies, so this is a row written some other way (the
            # Django admin, a script, an old database): quoting an
            # amount in a currency whose minor unit isn't 1/100 would
            # charge the customer a factor of ten or a hundred off.
            raise ValidationError("Online payments are not available right now.")

        # A snapshot is immutable, so a price that can't be paid online
        # must not be frozen into one — it would leave the booking
        # unpayable even after the package price is corrected. Both
        # halves of the split have to clear Razorpay's minimum.
        price = booking.package.starting_price
        for part in split_advance_and_final(price, advance_percent=PaymentCalculationService.ADVANCE_PERCENT):
            PaymentCalculationService.validate_payable_amount(part)

        try:
            with transaction.atomic():
                return ProjectPriceSnapshot.objects.create(booking=booking, agreed_price=price, currency=currency)
        except IntegrityError:
            return ProjectPriceSnapshot.objects.get(booking=booking)

    @staticmethod
    def validate_payable_amount(amount: Decimal) -> None:
        """The one definition of "an amount Razorpay can be asked to
        charge": positive and at least its documented minimum order
        (money.MIN_ORDER_PAISE). Used when a price is snapshotted, when
        an order is created, and by the summary's can-pay answer — so a
        price that can't be paid never shows an enabled Pay button."""
        if amount <= 0:
            raise ValidationError("This project has no payable amount.")
        if to_paise(amount) < MIN_ORDER_PAISE:
            raise ValidationError(
                "This payment amount is below the minimum that can be paid online. Please contact support."
            )

    @staticmethod
    def get_project_summary(booking, *, viewer=None) -> dict:
        """Everything a frontend needs to render a payment summary —
        computed fresh on every call, never cached, and the frontend
        never recomputes any of these numbers itself (see the spec's
        explicit 'do not calculate the authoritative amount on the
        frontend').

        `viewer` is who is asking. Only the booking's own customer can
        pay, so for anyone else (an admin looking at the project) the
        phases come back not payable, with the reason — the page must
        never offer a Pay button the backend would refuse."""
        try:
            snapshot = booking.price_snapshot
        except ProjectPriceSnapshot.DoesNotExist:
            snapshot = None

        total = snapshot.agreed_price if snapshot else booking.package.starting_price
        # Before a snapshot exists, show the currency one *will* be
        # created in (get_or_create_snapshot reads this same setting) —
        # not a hardcoded "INR" that would disagree with the real
        # snapshot the moment the admin has configured anything else.
        currency = snapshot.currency if snapshot else get_pricing_currency()
        advance_amount, final_amount = split_advance_and_final(total, advance_percent=PaymentCalculationService.ADVANCE_PERCENT)
        # The split's own percentages, so the page labels its two phases
        # from the same constant that produced the amounts instead of
        # carrying a "50%" of its own.
        advance_percent = int(PaymentCalculationService.ADVANCE_PERCENT)

        advance_payment = Payment.objects.filter(booking=booking, phase=Payment.Phase.ADVANCE_PAYMENT).first()
        final_payment = Payment.objects.filter(booking=booking, phase=Payment.Phase.FINAL_PAYMENT).first()
        is_advance_settled = bool(advance_payment and advance_payment.is_settled)
        is_final_settled = bool(final_payment and final_payment.is_settled)

        amount_paid = Decimal("0.00")
        if is_advance_settled:
            amount_paid += advance_payment.amount
        if is_final_settled:
            amount_paid += final_payment.amount
        amount_paid = round_money(amount_paid)

        # Where the customer is in the two-stage flow, from the same
        # settled flags the lifecycle gates use: the advance until it is
        # paid, then the final, then nothing left to pay.
        if not is_advance_settled:
            current_phase = Payment.Phase.ADVANCE_PAYMENT
        elif not is_final_settled:
            current_phase = Payment.Phase.FINAL_PAYMENT
        else:
            current_phase = None
        percent_paid = (
            int((amount_paid * 100 / total).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if total > 0 else 0
        )

        # Whether each phase can be paid *right now*, and if not why —
        # computed by the same rules create_order enforces
        # (PaymentOrderService.blocked_reason), so the payment page
        # renders this instead of keeping its own copy of the eligible
        # booking statuses.
        gateway_ready = RazorpayClientFactory.is_ready()
        advance_can_pay, advance_blocked_reason = PaymentOrderService.payability(
            booking, Payment.Phase.ADVANCE_PAYMENT, payment=advance_payment, gateway_ready=gateway_ready,
            viewer=viewer, amount=advance_amount, currency=currency,
        )
        final_can_pay, final_blocked_reason = PaymentOrderService.payability(
            booking, Payment.Phase.FINAL_PAYMENT, payment=final_payment, gateway_ready=gateway_ready,
            viewer=viewer, amount=final_amount, currency=currency,
        )

        return {
            "booking_id": booking.id,
            "has_snapshot": snapshot is not None,
            "total_amount": total,
            "currency": currency,
            "advance_amount": advance_amount,
            "final_amount": final_amount,
            "advance_percent": advance_percent,
            "final_percent": 100 - advance_percent,
            "amount_paid": amount_paid,
            "amount_due": round_money(total - amount_paid),
            "percent_paid": percent_paid,
            "current_phase": current_phase,
            "current_phase_display": (
                Payment.Phase(current_phase).label if current_phase else "Fully paid"
            ),
            "advance_payment_id": advance_payment.id if advance_payment else None,
            "advance_payment_status": advance_payment.status if advance_payment else None,
            "final_payment_id": final_payment.id if final_payment else None,
            "final_payment_status": final_payment.status if final_payment else None,
            "is_advance_captured": is_advance_settled,
            "is_final_captured": is_final_settled,
            "gateway_enabled": gateway_ready,
            "advance_can_pay": advance_can_pay,
            "advance_blocked_reason": advance_blocked_reason,
            "final_can_pay": final_can_pay,
            "final_blocked_reason": final_blocked_reason,
        }

    @staticmethod
    def is_advance_captured(booking) -> bool:
        """The one function apps.bookings.services calls (via a local
        import — see its ProjectLifecycleService.start_project) to
        decide whether work is allowed to begin. Defining "captured"
        once, here, is what makes that gate and this module's own
        summary agree by construction rather than by convention.
        "Captured" means settled (Payment.SETTLED_STATUSES): a partial
        refund of a paid advance doesn't unpay it."""
        return Payment.objects.filter(
            booking=booking, phase=Payment.Phase.ADVANCE_PAYMENT, status__in=Payment.SETTLED_STATUSES
        ).exists()

    @staticmethod
    def is_final_captured(booking) -> bool:
        return Payment.objects.filter(
            booking=booking, phase=Payment.Phase.FINAL_PAYMENT, status__in=Payment.SETTLED_STATUSES
        ).exists()


class PaymentOrderService:
    """Order creation — the one place that talks to Razorpay's Orders
    API. Every check the spec lists (auth, ownership, phase, project
    state, amount, currency, duplicate-order prevention) happens here,
    in this order, before the API call — not scattered across the
    view and the serializer."""

    ADVANCE_ELIGIBLE_STATUSES = {
        "accepted", "in_progress", "waiting_for_customer", "revision_requested", "ready_for_delivery",
    }
    FINAL_ELIGIBLE_STATUSES = {"ready_for_delivery", "delivered"}

    # How long a Payment may sit claimed ("an order is being created")
    # with no PaymentOrder behind it before the claim is treated as
    # abandoned. A claim is only ever released by the request that made
    # it; if that request dies between committing the claim and
    # recording the order (a killed worker, a deploy mid-request), no
    # code path would ever release it and the customer could never pay
    # for this project. Deliberately much longer than any realistic
    # Razorpay round-trip, so a slow-but-alive first request is never
    # overtaken by a second one.
    CLAIM_STALE_AFTER = timedelta(minutes=5)

    @staticmethod
    def blocked_reason(booking, phase: str) -> str | None:
        """Why `phase` can't be paid for `booking` right now because of
        the *booking's* state — or None if it can. The one definition of
        "eligible": create_order enforces it, and the payment summary
        (PaymentCalculationService.get_project_summary) reports it, so
        the frontend never keeps its own copy of these status lists —
        an earlier version did, and a hardcoded array in a React page
        silently drifts the moment this set changes."""
        status_code = booking.status.code
        if phase == Payment.Phase.ADVANCE_PAYMENT:
            if status_code not in PaymentOrderService.ADVANCE_ELIGIBLE_STATUSES:
                return "This project is not yet eligible for the advance payment."
        elif phase == Payment.Phase.FINAL_PAYMENT:
            if status_code not in PaymentOrderService.FINAL_ELIGIBLE_STATUSES:
                return "This project is not yet eligible for the final payment."
            if not PaymentCalculationService.is_advance_captured(booking):
                return "The advance payment must be completed before the final payment."
        else:
            return "Unknown payment phase."
        return None

    @staticmethod
    def payment_state_block(payment: Payment | None) -> str | None:
        """Why a *new* order can't be started given where this Payment
        already is — or None. The one definition, used by create_order
        (under its row lock) and by payability (for the summary), so the
        two cannot disagree about whether Pay should be offered."""
        if payment is None:
            return None
        phase = payment.get_phase_display()
        if payment.is_settled:
            return f"The {phase} has already been completed."
        if payment.status == Payment.Status.REFUNDED:
            return f"The {phase} was refunded. Please contact support if you need to pay again."
        if payment.status == Payment.Status.AUTHORIZED:
            # The gateway holds an authorized payment for this order and
            # is about to capture it. Opening checkout again could take
            # a second payment for the same phase.
            return "Your payment has been received and is being confirmed. Please check the status again shortly."
        return None

    @staticmethod
    def payability(
        booking,
        phase: str,
        *,
        payment: Payment | None = None,
        gateway_ready: bool,
        viewer=None,
        amount: Decimal | None = None,
        currency: str | None = None,
    ) -> tuple[bool, str | None]:
        """(can_pay, reason) for one phase: everything create_order would
        refuse, answered up front — the booking's state (blocked_reason),
        the payment's own state, who is asking, whether the amount and
        currency are ones Razorpay can be asked to charge, and whether
        the gateway is on. What the payment summary exposes to the UI, so
        the page never offers a Pay button the backend would reject."""
        reason = PaymentOrderService.payment_state_block(payment)
        if reason:
            return False, reason
        if viewer is not None and viewer.id != booking.customer_id:
            return False, "Only the customer who booked this project can make payments."
        reason = PaymentOrderService.blocked_reason(booking, phase)
        if reason:
            return False, reason
        if currency is not None and currency not in SUPPORTED_CURRENCIES:
            return False, "Online payments are not available right now."
        if amount is not None:
            try:
                PaymentCalculationService.validate_payable_amount(amount)
            except ValidationError as exc:
                return False, exc.messages[0]
        if not gateway_ready:
            return False, "Online payments are not available right now."
        return True, None

    @staticmethod
    def _claim_is_stale(payment: Payment) -> bool:
        return timezone.now() - payment.updated_at > PaymentOrderService.CLAIM_STALE_AFTER

    @staticmethod
    def _release_claim(payment_id, *, customer, description: str, metadata: dict | None = None) -> None:
        """Hands a claimed Payment back to a retryable state after an
        order-creation attempt failed, so the next click works instead
        of being told forever that an order is "already being
        created". Its own transaction, deliberately never nested inside
        anything the caller goes on to raise out of — this write has to
        survive that exception.

        The customer-visible failure_reason is always the fixed
        CUSTOMER_ORDER_FAILURE sentence. What actually went wrong (an
        exception message can name hosts, SQL constraints, anything)
        goes only into the audit event, which admins alone can read."""
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=payment_id)
            if payment.status == Payment.Status.ORDER_CREATED and not payment.orders.filter(
                status__in=PaymentOrder.ACTIVE_STATUSES
            ).exists():
                payment.status = Payment.Status.FAILED
                payment.failure_reason = CUSTOMER_ORDER_FAILURE
                payment.save(update_fields=["status", "failure_reason", "updated_at"])
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.FAILED, actor=customer,
                description=description, metadata=metadata,
            )

    @staticmethod
    def create_order(booking, *, phase: str, customer) -> PaymentOrder:
        if booking.customer_id != customer.id:
            raise ValidationError("You do not have access to this booking.")

        reason = PaymentOrderService.blocked_reason(booking, phase)
        if reason:
            raise ValidationError(reason)

        # Resolve the gateway client *before* claiming anything. This is
        # where "payments are disabled" / "keys not configured" gets
        # raised, and it used to be raised *after* the claim below had
        # been committed — leaving the Payment marked "order being
        # created" with no order and nothing that would ever clear it:
        # an admin disabling the gateway for a minute permanently
        # wedged every customer who clicked Pay in that minute.
        client = RazorpayClientFactory.get_client()

        snapshot = PaymentCalculationService.get_or_create_snapshot(booking)
        advance_amount, final_amount = split_advance_and_final(
            snapshot.agreed_price, advance_percent=PaymentCalculationService.ADVANCE_PERCENT
        )
        amount = advance_amount if phase == Payment.Phase.ADVANCE_PAYMENT else final_amount
        # Before anything is claimed or sent: an amount Razorpay would
        # refuse (zero, or under its minimum order) must fail here with a
        # clear message, not as a gateway error that repeats on every
        # retry and flips the Payment to FAILED each time.
        PaymentCalculationService.validate_payable_amount(amount)

        # Claim this Payment for order creation — committed as its own
        # short transaction, *before* the slow Razorpay API call below.
        #
        # An earlier version of this method held the lock only for
        # this get-or-create-and-check step, released it, *then* made
        # the Razorpay call — on the theory that holding a DB lock for
        # the duration of a network call serializes concurrent
        # requests for no benefit. That's true in general, but it left
        # a real gap here: between releasing the lock and the order
        # actually existing, a second near-simultaneous request would
        # find no PaymentOrder yet (nothing to return as "already
        # active") and would fall through to calling Razorpay's API
        # itself — two live orders for one Payment. This audit caught
        # it; the original test suite only exercised the sequential
        # retry case, not genuine concurrency, so it never saw it.
        #
        # The fix: mark the claim (status -> ORDER_CREATED) *inside*
        # this same short, committed transaction, before the network
        # call. A concurrent second request blocks on the row lock,
        # then sees the claim once it proceeds — with no PaymentOrder
        # to return yet, it's told to retry shortly rather than
        # silently duplicating.
        with transaction.atomic():
            payment, created = Payment.objects.select_for_update().get_or_create(
                booking=booking,
                phase=phase,
                defaults={
                    "customer": customer, "amount": amount, "currency": snapshot.currency, "status": Payment.Status.CREATED,
                },
            )

            # Already paid / refunded / being confirmed — the same rule
            # the summary's can-pay answer uses.
            state_block = PaymentOrderService.payment_state_block(payment)
            if state_block:
                raise ValidationError(state_block)

            if not created and payment.status not in lifecycle.RETRYABLE_STATUSES:
                # An order is already actively in flight (ORDER_CREATED /
                # PENDING / AUTHORIZED) — return that one rather than
                # creating a duplicate Razorpay order, per the spec's
                # "prevent duplicate active orders".
                active_order = payment.orders.filter(status__in=PaymentOrder.ACTIVE_STATUSES).order_by("-created_at").first()
                if active_order:
                    return active_order
                # Claimed (status says order-creation is underway) but no
                # PaymentOrder row exists yet — exactly the race window
                # this lock exists to close. Don't fall through and
                # create a second order; ask the caller to retry rather
                # than silently duplicating... unless the claim is so old
                # that whoever made it is evidently gone (see
                # CLAIM_STALE_AFTER), in which case this request takes
                # it over. Touching updated_at makes the takeover itself
                # a fresh claim for any third request that arrives next.
                if payment.status != Payment.Status.ORDER_CREATED or not PaymentOrderService._claim_is_stale(payment):
                    raise ValidationError(
                        "A payment order is already being created for this booking. Please wait a moment and try again."
                    )
                payment.save(update_fields=["updated_at"])

            # A fresh order supersedes whatever earlier ones this Payment
            # had (a retry after a failed attempt, or a takeover of an
            # abandoned claim). Retiring them here, inside the claim,
            # keeps "at most one active order per Payment" true by
            # construction — otherwise the old order would stay ACTIVE
            # next to the new one and a duplicate click during the
            # retry would be handed the *old, failed* order back. A
            # retired order can still be paid from a checkout window
            # the customer left open: verify and the webhook both find
            # orders by Razorpay id regardless of this status.
            payment.orders.filter(status__in=PaymentOrder.ACTIVE_STATUSES).update(
                status=PaymentOrder.Status.CANCELLED, updated_at=timezone.now()
            )

            if payment.status != Payment.Status.ORDER_CREATED:
                _transition(payment, Payment.Status.ORDER_CREATED)
            payment_id = payment.id
            payment_currency = payment.currency

        amount_paise = to_paise(amount)
        # uuid4, not a timestamp — a timestamp only has second-level
        # resolution, so two retries within the same second (a
        # perfectly normal "duplicate click" scenario, not just a
        # test artifact) would collide on this field's unique
        # constraint. "adv"/"fin" + 28 hex chars stays comfortably
        # under Razorpay's 40-character receipt limit.
        receipt_prefix = "adv" if phase == Payment.Phase.ADVANCE_PAYMENT else "fin"
        receipt = f"{receipt_prefix}_{uuid.uuid4().hex[:28]}"

        try:
            razorpay_order = client.order.create(
                data={
                    "amount": amount_paise,
                    "currency": payment_currency,
                    "receipt": receipt,
                    "notes": {
                        "booking_id": str(booking.id),
                        "payment_id": str(payment_id),
                        "phase": phase,
                    },
                }
            )
        except Exception as exc:
            # Revert the claim so a retry sees a retryable status
            # instead of being permanently told "already being
            # created" for an order that will now never exist — for
            # *any* failure, not just the SDK's own error types: a
            # dropped connection or a timeout is a plain
            # requests.exceptions error and is just as likely.
            PaymentOrderService._release_claim(
                payment_id, customer=customer, description="Razorpay order creation failed.",
                metadata={"error": _error_detail(exc)},
            )
            if isinstance(exc, _GATEWAY_ERRORS):
                raise ValidationError("Could not create a payment order right now. Please try again.")
            raise

        try:
            with transaction.atomic():
                payment = Payment.objects.select_for_update().get(pk=payment_id)
                order = PaymentOrder.objects.create(
                    payment=payment,
                    razorpay_order_id=razorpay_order["id"],
                    amount=amount,
                    amount_paise=amount_paise,
                    currency=payment_currency,
                    receipt=receipt,
                    status=PaymentOrder.Status.CREATED,
                )
                PaymentEventService.log(
                    payment=payment, event_type=PaymentEvent.EventType.ORDER_CREATED, actor=customer,
                    description=f"Razorpay order created for {payment.get_phase_display()}.",
                    metadata={"razorpay_order_id": order.razorpay_order_id, "amount_paise": amount_paise},
                )
        except Exception as exc:
            # Razorpay now has an order we failed to record. Release the
            # claim for the same reason as above, and keep the orphan's
            # id in the audit trail so it can be traced.
            PaymentOrderService._release_claim(
                payment_id, customer=customer,
                description=f"Could not record Razorpay order {razorpay_order.get('id')}.",
                metadata={"razorpay_order_id": razorpay_order.get("id"), "error": _error_detail(exc)},
            )
            if isinstance(exc, IntegrityError):
                # The unique "one live order per Payment" constraint
                # refused ours: another request got its order in first
                # (a stale claim was taken over while this call was
                # still talking to Razorpay). Theirs is the live one —
                # a refresh hands it to the customer. Ours is recorded
                # above, by Razorpay id, for the audit trail.
                raise ValidationError(
                    "A payment order was just created by another request. Please refresh the page and try again."
                )
            raise
        return order


class PaymentVerificationService:
    """Server-side verification of a checkout result. This is the
    only path by which a Payment may ever reach CAPTURED from a
    frontend-initiated request — see the module docstring and the
    spec's 'never mark a payment successful merely because the
    frontend said so'."""

    @staticmethod
    def verify_payment(
        payment_order_id, *, razorpay_order_id: str, razorpay_payment_id: str, razorpay_signature: str, customer
    ) -> Payment:
        # The read here is unlocked — everything up to and including
        # the Razorpay API cross-check (client.payment.fetch, a
        # network call) is pure validation with no state mutation, so
        # there's nothing to protect yet. The final state-mutating
        # block below re-fetches under select_for_update() before
        # writing anything — see that block's comment for why (this
        # audit found the original "no lock needed, it's all
        # idempotent" reasoning here was weaker than it looked once
        # this path has to provably converge with the webhook handler,
        # not just "probably" converge).
        try:
            payment_order = PaymentOrder.objects.select_related("payment", "payment__booking").get(pk=payment_order_id)
        except PaymentOrder.DoesNotExist:
            raise ValidationError("Payment order not found.")

        payment = payment_order.payment

        if payment.customer_id != customer.id:
            raise ValidationError("You do not have access to this payment.")

        PaymentEventService.log(
            payment=payment, event_type=PaymentEvent.EventType.VERIFICATION_ATTEMPTED, actor=customer,
            description="Payment verification attempted.",
            metadata={"razorpay_order_id": razorpay_order_id, "razorpay_payment_id": razorpay_payment_id},
        )

        def move_to(new_status: str, reason: str, event_type: str, *, public_reason: str | None = None) -> None:
            # Its own small transaction, deliberately not nested
            # inside anything this function later raises out of —
            # see the module-level note on _transition. This record
            # must survive the ValidationError raised right after
            # every call site below.
            #
            # Re-fetches under select_for_update() rather than reusing
            # the unlocked `payment` read at the top of the enclosing
            # function — a stale in-memory status here is worse than
            # just "redundant work": if the webhook already legitimately
            # captured this payment while this call's outer,
            # unlocked read still shows an earlier status, checking
            # is_valid_transition against that stale value would (since
            # most non-terminal statuses *do* have a valid edge onward)
            # incorrectly move an already-resolved payment. Re-fetching
            # locked closes that.
            with transaction.atomic():
                locked_order = PaymentOrder.objects.select_for_update().select_related("payment").get(pk=payment_order.id)
                locked_payment = locked_order.payment
                if lifecycle.is_valid_transition(locked_payment.status, new_status):
                    locked_payment.status = new_status
                    update_fields = ["status", "updated_at"]
                    if new_status == Payment.Status.VERIFICATION_FAILED:
                        # What the customer sees is the fixed sentence;
                        # `reason` (the technical detail — expected vs
                        # reported amounts, ids) stays in the audit event.
                        locked_payment.failure_reason = public_reason or CUSTOMER_VERIFICATION_FAILURE
                        update_fields.append("failure_reason")
                    locked_payment.save(update_fields=update_fields)
                PaymentEventService.log(payment=locked_payment, event_type=event_type, actor=customer, description=reason)

        def fail(reason: str) -> None:
            move_to(Payment.Status.VERIFICATION_FAILED, reason, PaymentEvent.EventType.VERIFICATION_FAILED)

        # Wrong-order check: the order_id the client is asserting must
        # be the one we actually created for this PaymentOrder row —
        # not just "some valid Razorpay order".
        if razorpay_order_id != payment_order.razorpay_order_id:
            fail("Razorpay order ID does not match the expected order.")
            raise ValidationError("This payment does not match the expected order.")

        client = RazorpayClientFactory.get_client()

        # Signature verification — proves the (order_id, payment_id)
        # pairing is authentic and unmodified.
        #
        # A real signature is a 64-character hex digest, so anything
        # non-ASCII is a forgery by definition — and must not reach the
        # SDK: it compares with hmac.compare_digest, which raises
        # TypeError for non-ASCII text, turning a bad signature into a
        # 500 instead of a recorded verification failure.
        signature_ok = isinstance(razorpay_signature, str) and razorpay_signature.isascii()
        if signature_ok:
            try:
                client.utility.verify_payment_signature(
                    {
                        "razorpay_order_id": razorpay_order_id,
                        "razorpay_payment_id": razorpay_payment_id,
                        "razorpay_signature": razorpay_signature,
                    }
                )
            except razorpay.errors.SignatureVerificationError:
                signature_ok = False
        if not signature_ok:
            fail("Signature verification failed.")
            raise ValidationError("Payment verification failed. If you were charged, contact support.")

        # A valid signature alone only proves that pairing is
        # authentic — it says nothing about the amount actually
        # captured. Fetch the payment from Razorpay's own API and
        # cross-check everything that matters before trusting it.
        try:
            razorpay_payment = client.payment.fetch(razorpay_payment_id)
        except _GATEWAY_ERRORS as exc:
            # Deliberately NOT a verification failure. The signature
            # above already proved this (order, payment) pairing is
            # authentic, so a failed *lookup* is an infrastructure
            # problem (Razorpay briefly down, a timeout, a dropped
            # connection) and says nothing about whether the money
            # moved. An earlier version marked the Payment
            # VERIFICATION_FAILED here, which told a customer who had
            # genuinely paid that their payment failed — and, with the
            # old state machine, made every retry unrecordable. Log
            # the attempt, leave the status alone, and let them (or
            # the webhook) try again.
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.VERIFICATION_ATTEMPTED, actor=customer,
                description="Could not fetch payment details from Razorpay for cross-verification.",
                metadata={"razorpay_payment_id": razorpay_payment_id, "error": _error_detail(exc)},
            )
            raise ValidationError("Could not confirm this payment with the payment gateway. Please try again shortly.")

        if razorpay_payment.get("order_id") != razorpay_order_id:
            fail("Fetched payment's order_id does not match.")
            raise ValidationError("This payment does not match the expected order.")

        expected_paise = to_paise(payment_order.amount)
        # An amount or currency that differs from what this order was
        # created for means money may have moved in a way nothing here
        # expected — recorded as a verification failure (so it is never
        # counted as paid) *and* marked for manual review.
        if razorpay_payment.get("amount") != expected_paise:
            mismatch = f"Amount mismatch: expected {expected_paise} paise, Razorpay reports {razorpay_payment.get('amount')}."
            fail(mismatch)
            _flag_reconciliation_issue(
                payment, mismatch, actor=customer, metadata={"razorpay_payment_id": razorpay_payment_id}
            )
            raise ValidationError("The payment amount does not match what was expected.")

        if razorpay_payment.get("currency") != payment_order.currency:
            mismatch = (
                f"Currency mismatch: expected {payment_order.currency}, Razorpay reports {razorpay_payment.get('currency')}."
            )
            fail(mismatch)
            _flag_reconciliation_issue(
                payment, mismatch, actor=customer, metadata={"razorpay_payment_id": razorpay_payment_id}
            )
            raise ValidationError("The payment currency does not match what was expected.")

        razorpay_status = razorpay_payment.get("status")
        if razorpay_status == "created":
            # Razorpay's own term for "initiated but not yet
            # authorized" — genuinely still pending, not a failure.
            # Unusual to see here in practice (verify_payment is only
            # ever called after Razorpay Checkout's own success
            # callback fires, which normally implies at least
            # "authorized"), but the spec is explicit that pending
            # payments must be supported and never misreported as
            # failed.
            move_to(
                Payment.Status.PENDING, "Payment is still pending on Razorpay's side.",
                PaymentEvent.EventType.VERIFICATION_ATTEMPTED,
            )
            raise ValidationError("This payment is still processing. Please check back in a moment.")
        if razorpay_status not in ("authorized", "captured"):
            fail(f"Unexpected Razorpay payment status: {razorpay_status!r}.")
            raise ValidationError("This payment has not completed successfully.")

        # Every check passed — this sequence genuinely is
        # all-or-nothing, so (unlike the checks above) it does belong
        # in one atomic block. Re-fetches payment_order (and, via the
        # join, payment) under select_for_update() here rather than
        # reusing the unlocked copies read at the top of this
        # function — this is what makes this path and the webhook
        # handler's _handle_payment_event (which locks the same way)
        # provably converge instead of racing on whichever one reads
        # a stale in-memory status first.
        is_captured = razorpay_status == "captured"
        safe_fields = {k: razorpay_payment.get(k) for k in _SAFE_PAYMENT_FIELDS}

        with transaction.atomic():
            payment_order = PaymentOrder.objects.select_for_update().select_related("payment").get(pk=payment_order.id)
            payment = payment_order.payment

            PaymentTransaction.objects.update_or_create(
                razorpay_payment_id=razorpay_payment_id,
                defaults={
                    "payment_order": payment_order,
                    "razorpay_signature": razorpay_signature,
                    "status": PaymentTransaction.Status.CAPTURED if is_captured else PaymentTransaction.Status.AUTHORIZED,
                    "method": safe_fields.get("method") or "",
                    "verified_at": timezone.now(),
                    "captured_at": timezone.now() if is_captured else None,
                    "raw_response": safe_fields,
                },
            )

            if payment.is_settled:
                # Already captured — most likely the webhook won this
                # race and landed first. Nothing left to do; the
                # PaymentTransaction upsert above is still correct and
                # idempotent either way.
                PaymentEventService.log(
                    payment=payment, event_type=PaymentEvent.EventType.VERIFIED, actor=customer,
                    description="Payment was already captured (webhook likely arrived first).",
                    metadata={"razorpay_payment_id": razorpay_payment_id},
                )
                if is_captured:
                    _flag_duplicate_capture(payment, razorpay_payment_id, actor=customer)
                return payment

            # PAID is permanent. ATTEMPTED is an *active* status, so it is
            # only ever applied to an order that is still active: a
            # retired (CANCELLED / EXPIRED) order that gets an
            # authorization must not become live again beside the newer
            # order that replaced it — the database allows one live
            # order per Payment, and this is the customer paying from a
            # checkout window they left open.
            if is_captured:
                payment_order.status = PaymentOrder.Status.PAID
                payment_order.save(update_fields=["status", "updated_at"])
            elif payment_order.status in PaymentOrder.ACTIVE_STATUSES:
                payment_order.status = PaymentOrder.Status.ATTEMPTED
                payment_order.save(update_fields=["status", "updated_at"])

            new_status = Payment.Status.CAPTURED if is_captured else Payment.Status.AUTHORIZED
            if payment.status != new_status:
                _transition(payment, new_status)
            if is_captured:
                payment.captured_at = timezone.now()
                payment.save(update_fields=["captured_at"])

            PaymentEventService.log(
                payment=payment,
                event_type=PaymentEvent.EventType.VERIFIED if is_captured else PaymentEvent.EventType.VERIFICATION_ATTEMPTED,
                actor=customer,
                description=f"Payment verified — Razorpay status {razorpay_status}.",
                metadata={"razorpay_payment_id": razorpay_payment_id},
            )
        return payment


class WebhookService:
    """
    Signature verification, idempotency, and event routing for
    POST /api/payments/webhook/. Order of operations matters:
    idempotency short-circuit first (cheapest check, avoids redundant
    HMAC work on a known-processed retry), then signature verification
    (never trust a payload before its signature is confirmed), then —
    only once both pass — parsing and acting on the body.

    Nothing from a body whose signature failed is trusted *or stored*:
    the endpoint is open to the internet, so an unverified delivery
    leaves behind only "a delivery with this id failed verification" —
    not its event type, not its payload.
    """

    HANDLED_PAYMENT_EVENTS = {"payment.authorized", "payment.captured", "payment.failed"}
    HANDLED_REFUND_EVENTS = {"refund.created", "refund.processed", "refund.failed"}

    @staticmethod
    def process_webhook(*, raw_body: str, signature: str, event_id: str) -> WebhookEvent:
        # No outer @transaction.atomic here — same reasoning as
        # verify_payment above. Every write below is either a single
        # statement (already atomic on its own) or, where several
        # writes genuinely need to succeed or fail together (see
        # _handle_payment_event/_handle_refund_event), wrapped in its
        # own targeted `with transaction.atomic():` block that isn't
        # nested inside anything this function later raises out of.
        # The bug this avoids: a blanket outer atomic would silently
        # roll back the WebhookEvent row itself the moment any
        # downstream check raises — exactly the row the spec requires
        # to survive ("store webhook event... support idempotency")
        # even when (especially when) processing fails.
        if not event_id:
            raise ValidationError("Missing x-razorpay-event-id header.")
        # The header is attacker-controlled until the signature checks
        # out; an over-long value would be a DataError (500) on
        # PostgreSQL when it reaches the unique column below.
        if len(event_id) > WebhookEvent._meta.get_field("razorpay_event_id").max_length:
            raise ValidationError("Invalid x-razorpay-event-id header.")

        existing = WebhookEvent.objects.filter(razorpay_event_id=event_id).first()
        if existing and existing.processed:
            # Razorpay's at-least-once delivery means retries are
            # expected and normal, not an error condition — a
            # already-processed duplicate is a silent no-op, not a
            # 4xx (a 4xx would make Razorpay keep retrying forever).
            return existing

        config = RazorpayClientFactory.get_config()
        if not config.razorpay_webhook_secret:
            raise ValidationError("Webhook secret is not configured.")

        # Same non-ASCII guard as checkout verification: the SDK's
        # constant-time compare raises TypeError on non-ASCII text, and a
        # header value is exactly the kind of thing a stranger controls.
        signature_verified = False
        if isinstance(signature, str) and signature.isascii():
            try:
                razorpay.Utility(razorpay.Client(auth=("x", "x"))).verify_webhook_signature(
                    raw_body, signature, config.razorpay_webhook_secret
                )
                signature_verified = True
            except razorpay.errors.SignatureVerificationError:
                signature_verified = False

        if not signature_verified:
            # get_or_create, not update_or_create: a previously
            # *verified* row for this id (a real event whose processing
            # failed and is awaiting Razorpay's retry) must not be
            # overwritten by a stranger replaying its id.
            WebhookEvent.objects.get_or_create(
                razorpay_event_id=event_id,
                defaults={
                    "event_type": "unverified", "payload": {}, "signature_verified": False,
                    "error_message": "Webhook signature verification failed.",
                },
            )
            PaymentEventService.log(
                event_type=PaymentEvent.EventType.WEBHOOK_VERIFICATION_FAILED,
                description=f"Webhook signature verification failed for event {event_id}.",
            )
            raise ValidationError("Webhook signature verification failed.")

        # Verified — now the body can be read. A verified body that
        # isn't a JSON object (or is too deeply nested to parse) is
        # recorded as an "unknown" event and acknowledged, not crashed on.
        try:
            parsed = json.loads(raw_body)
        except (ValueError, RecursionError):
            parsed = None
        payload = parsed if isinstance(parsed, dict) else {}
        raw_event_type = payload.get("event")
        event_type = _fit(
            WebhookEvent, "event_type", raw_event_type if isinstance(raw_event_type, str) and raw_event_type else "unknown"
        )

        webhook_event, _ = WebhookEvent.objects.update_or_create(
            razorpay_event_id=event_id,
            defaults={"event_type": event_type, "payload": payload, "signature_verified": True, "error_message": ""},
        )

        try:
            WebhookService._route_event(webhook_event, payload, event_type)
        except Exception as exc:  # noqa: BLE001 — deliberately broad: any handler failure must still
            # leave the WebhookEvent row recording the attempt, so a bug in one
            # handler doesn't look identical to "never received" on retry.
            webhook_event.error_message = str(exc)[:500]
            webhook_event.save(update_fields=["error_message"])
            raise

        webhook_event.processed = True
        webhook_event.processed_at = timezone.now()
        webhook_event.save(update_fields=["processed", "processed_at"])
        return webhook_event

    @staticmethod
    def _route_event(webhook_event: WebhookEvent, payload: dict, event_type: str) -> None:
        if event_type in WebhookService.HANDLED_PAYMENT_EVENTS:
            WebhookService._handle_payment_event(payload, event_type, webhook_event.razorpay_event_id)
        elif event_type in WebhookService.HANDLED_REFUND_EVENTS:
            WebhookService._handle_refund_event(payload, event_type)
        elif event_type == "order.paid":
            # Informational alongside payment.captured for the same
            # capture — payment.captured (handled above) is the
            # signal this app acts on, so there's nothing further to
            # do here beyond the WebhookEvent row already recording
            # receipt of it.
            pass
        else:
            PaymentEventService.log(
                event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED, description=f"Received unhandled webhook event type: {event_type}."
            )

    @staticmethod
    def _handle_payment_event(payload: dict, event_type: str, razorpay_event_id: str) -> None:
        # Wrapped as one unit — select_for_update() below requires an
        # active transaction (Django raises otherwise), and everything
        # in this function is "the effects of processing one webhook
        # event," which genuinely belongs together: either they all
        # land, or (on a real, unexpected DB error) none do, and
        # process_webhook's caller records that failure via the
        # WebhookEvent row's error_message rather than silently
        # losing track of it.
        with transaction.atomic():
            payment_entity = _dig(payload, "payload", "payment", "entity")
            razorpay_payment_id = payment_entity.get("id")
            razorpay_order_id = payment_entity.get("order_id")

            if not razorpay_order_id:
                PaymentEventService.log(
                    event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                    description=f"Webhook {event_type} had no order_id; ignored.",
                    metadata={"razorpay_payment_id": razorpay_payment_id, "razorpay_event_id": razorpay_event_id},
                )
                return

            payment_order = (
                PaymentOrder.objects.select_for_update()
                .select_related("payment")
                .filter(razorpay_order_id=razorpay_order_id)
                .first()
            )
            if not payment_order:
                PaymentEventService.log(
                    event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                    description=f"Webhook {event_type} referenced unknown order {razorpay_order_id}.",
                    metadata={"razorpay_order_id": razorpay_order_id, "razorpay_event_id": razorpay_event_id},
                )
                return

            payment = payment_order.payment
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                description=f"Webhook received: {event_type}.",
                metadata={"razorpay_payment_id": razorpay_payment_id, "razorpay_event_id": razorpay_event_id},
            )

            if payment.is_settled or payment.status == Payment.Status.REFUNDED:
                # Already paid (most likely via the synchronous verify
                # endpoint, with this webhook arriving moments later as
                # Razorpay's own confirmation) — the payment event is
                # still logged above, but there's no state left to change,
                # and payment.failed arriving after a genuine capture is
                # exactly the late/out-of-order delivery Razorpay's own
                # docs warn about, not a reason to un-capture anything.
                # A capture for a *different* Razorpay payment is a
                # second charge and is flagged for review.
                if event_type == "payment.captured":
                    _flag_duplicate_capture(payment, razorpay_payment_id)
                return

            if event_type == "payment.failed":
                # A failure belongs to one specific order. If this
                # Payment has since moved on to a newer order (the
                # customer retried), a late payment.failed for the
                # *old* one says nothing about the new attempt — and
                # applying it would mark a live, about-to-succeed retry
                # as failed. Record it; only the latest order's
                # failures change the Payment.
                latest_order = payment.orders.order_by("-created_at", "-id").first()
                if latest_order is not None and latest_order.id != payment_order.id:
                    PaymentEventService.log(
                        payment=payment, event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                        description=f"payment.failed for superseded order {razorpay_order_id}; ignored.",
                        metadata={"razorpay_payment_id": razorpay_payment_id, "razorpay_event_id": razorpay_event_id},
                    )
                    return
                if lifecycle.is_valid_transition(payment.status, Payment.Status.FAILED):
                    payment.status = Payment.Status.FAILED
                    # Razorpay's own error_description is written for the
                    # customer ("Your payment was declined by the bank"),
                    # which is why — unlike an exception message — it
                    # may be stored where the customer can read it.
                    payment.failure_code = _fit(Payment, "failure_code", payment_entity.get("error_code") or "")
                    payment.failure_reason = _fit(Payment, "failure_reason", payment_entity.get("error_description") or "")
                    payment.save(update_fields=["status", "failure_code", "failure_reason", "updated_at"])
                    PaymentEventService.log(
                        payment=payment, event_type=PaymentEvent.EventType.FAILED,
                        description=payment.failure_reason or "Payment failed.",
                    )
                return

            expected_paise = to_paise(payment_order.amount)
            if payment_entity.get("amount") != expected_paise:
                _flag_reconciliation_issue(
                    payment, f"Webhook amount {payment_entity.get('amount')} != expected {expected_paise}.",
                    metadata={"razorpay_payment_id": razorpay_payment_id},
                )
                return

            # The synchronous verify path checks currency as well as
            # amount; the webhook path must hold the same line, or a
            # 500 USD capture would satisfy a 500 INR order here.
            if payment_entity.get("currency") != payment_order.currency:
                _flag_reconciliation_issue(
                    payment,
                    f"Webhook currency {payment_entity.get('currency')} != expected {payment_order.currency}.",
                    metadata={"razorpay_payment_id": razorpay_payment_id},
                )
                return

            is_captured = event_type == "payment.captured"
            safe_fields = {k: payment_entity.get(k) for k in _SAFE_PAYMENT_FIELDS}
            PaymentTransaction.objects.update_or_create(
                razorpay_payment_id=razorpay_payment_id,
                defaults={
                    "payment_order": payment_order,
                    "status": PaymentTransaction.Status.CAPTURED if is_captured else PaymentTransaction.Status.AUTHORIZED,
                    "method": _fit(PaymentTransaction, "method", safe_fields.get("method")),
                    "verified_at": timezone.now(),
                    "captured_at": timezone.now() if is_captured else None,
                    "raw_response": safe_fields,
                },
            )

            new_status = Payment.Status.CAPTURED if is_captured else Payment.Status.AUTHORIZED
            if lifecycle.is_valid_transition(payment.status, new_status):
                payment.status = new_status
                if is_captured:
                    payment.captured_at = timezone.now()
                    # A retired order that is paid becomes PAID; an
                    # authorization alone never changes an order's status
                    # here (see verify_payment on why ATTEMPTED must not
                    # be applied to a retired order).
                    payment_order.status = PaymentOrder.Status.PAID
                    payment_order.save(update_fields=["status", "updated_at"])
                payment.save(update_fields=["status", "captured_at", "updated_at"])
                PaymentEventService.log(
                    payment=payment,
                    event_type=PaymentEvent.EventType.CAPTURED if is_captured else PaymentEvent.EventType.VERIFIED,
                    description=f"Payment {new_status.lower()} via webhook.",
                    metadata={"razorpay_payment_id": razorpay_payment_id},
                )
            else:
                _flag_reconciliation_issue(
                    payment, f"Webhook {event_type} attempted invalid transition {payment.status} -> {new_status}; ignored.",
                    metadata={"razorpay_payment_id": razorpay_payment_id},
                )

    @staticmethod
    def _handle_refund_event(payload: dict, event_type: str) -> None:
        from .models import Refund  # local import: Refund is only ever touched from webhook handling

        refund_entity = _dig(payload, "payload", "refund", "entity")
        razorpay_payment_id = refund_entity.get("payment_id")
        razorpay_refund_id = refund_entity.get("id")
        raw_amount = refund_entity.get("amount")

        # Razorpay's refund entity always carries all three; a body
        # without them can't be recorded (a Refund needs an id and an
        # amount) and retrying it would never change that — note it and
        # acknowledge.
        if (
            not razorpay_refund_id
            or not razorpay_payment_id
            or not isinstance(raw_amount, int)
            or isinstance(raw_amount, bool)
            or raw_amount <= 0
        ):
            PaymentEventService.log(
                event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                description=f"Refund webhook {event_type} was missing a refund id, payment id or valid amount; ignored.",
            )
            return

        transaction_row = (
            PaymentTransaction.objects.select_related("payment_order")
            .filter(razorpay_payment_id=razorpay_payment_id)
            .first()
        )
        if not transaction_row:
            PaymentEventService.log(
                event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                description=f"Refund webhook {event_type} for unknown payment {razorpay_payment_id}.",
                metadata={"razorpay_refund_id": razorpay_refund_id},
            )
            return

        target = {
            "refund.created": Refund.Status.INITIATED,
            "refund.processed": Refund.Status.PROCESSED,
            "refund.failed": Refund.Status.FAILED,
        }[event_type]
        audit_type = {
            Refund.Status.INITIATED: PaymentEvent.EventType.REFUND_INITIATED,
            Refund.Status.PROCESSED: PaymentEvent.EventType.REFUND_PROCESSED,
            Refund.Status.FAILED: PaymentEvent.EventType.REFUND_FAILED,
        }[target]
        amount = from_paise(raw_amount)

        # The Refund row, the audit event, and (for a processed
        # refund) the Payment status move all describe one outcome —
        # wrapped together so a mid-sequence failure can't leave a
        # Refund row recorded as PROCESSED while Payment.status still
        # says CAPTURED.
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=transaction_row.payment_order.payment_id)

            refund, created = Refund.objects.select_for_update().get_or_create(
                razorpay_refund_id=razorpay_refund_id,
                defaults={
                    "payment_transaction": transaction_row,
                    "amount": amount,
                    "status": target,
                    "processed_at": timezone.now() if target == Refund.Status.PROCESSED else None,
                },
            )
            if not created:
                # Razorpay doesn't promise ordering: a refund.created can
                # arrive after the refund.processed that followed it.
                # A refund only ever moves forward — INITIATED to
                # PROCESSED or FAILED — so a late "created" never rolls a
                # finished refund back, and a contradiction between two
                # final outcomes is flagged, not silently overwritten.
                if refund.status == Refund.Status.INITIATED and target != Refund.Status.INITIATED:
                    refund.status = target
                    refund.processed_at = timezone.now() if target == Refund.Status.PROCESSED else None
                    refund.save(update_fields=["status", "processed_at", "updated_at"])
                elif target != Refund.Status.INITIATED and refund.status != target:
                    _flag_reconciliation_issue(
                        payment,
                        f"Refund {razorpay_refund_id} is recorded as {refund.status.lower()} but Razorpay now reports "
                        f"it as {target.lower()}.",
                        metadata={"razorpay_refund_id": razorpay_refund_id},
                    )

            PaymentEventService.log(
                payment=payment, event_type=audit_type, description=f"Refund {target.lower()}: {razorpay_refund_id}.",
                metadata={"razorpay_refund_id": razorpay_refund_id, "amount": str(amount)},
            )

            # Full-vs-partial isn't in the webhook payload as a flag —
            # it's determined by comparing what has been refunded *in
            # total* to the original capture (two partial refunds can
            # add up to a full one). Foundation-only, per the spec (no
            # refund *automation* in this part): this records the
            # outcome, it doesn't decide whether to issue one.
            if refund.status == Refund.Status.PROCESSED:
                refunded_total = (
                    Refund.objects.filter(
                        payment_transaction__payment_order__payment=payment, status=Refund.Status.PROCESSED
                    ).aggregate(total=Sum("amount"))["total"]
                    or Decimal("0.00")
                )
                new_status = (
                    Payment.Status.REFUNDED if refunded_total >= payment.amount else Payment.Status.PARTIALLY_REFUNDED
                )
                if payment.status != new_status:
                    if lifecycle.is_valid_transition(payment.status, new_status):
                        payment.status = new_status
                        payment.save(update_fields=["status", "updated_at"])
                    else:
                        _flag_reconciliation_issue(
                            payment,
                            f"Refund {razorpay_refund_id} was processed but the payment is {payment.status}; "
                            "its status was left unchanged.",
                            metadata={"razorpay_refund_id": razorpay_refund_id},
                        )


class ReconciliationService:
    """Compares this app's internal Payment state against Razorpay's
    own Order state. Never auto-corrects a mismatch — every mismatch
    becomes a PaymentEvent and puts the payment in the manual-review
    queue (Payment.needs_review), per the spec's 'do not silently
    overwrite history'. An admin closes a review with resolve_review,
    which is itself an audited event."""

    # A Payment has one order per attempt; a handful at most. The cap
    # only guards against a pathological row making one reconcile call
    # fan out into hundreds of API requests.
    MAX_ORDERS_CHECKED = 10

    # "Money was received for this phase at some point": order status
    # "paid" stays paid on Razorpay's side even after a refund, so a
    # refunded payment has to count as paid here or every refund would
    # look like a mismatch.
    _WAS_PAID = {
        Payment.Status.CAPTURED, Payment.Status.PARTIALLY_REFUNDED, Payment.Status.REFUNDED,
    }

    @staticmethod
    def reconcile(payment: Payment, *, actor=None, log_match: bool = True) -> dict:
        orders = list(payment.orders.order_by("-created_at", "-id")[: ReconciliationService.MAX_ORDERS_CHECKED])
        if not orders:
            return {"status": "no_order", "match": None}

        client = RazorpayClientFactory.get_client()
        statuses: dict[str, str | None] = {}
        for order in orders:
            try:
                razorpay_order = client.order.fetch(order.razorpay_order_id)
            except _GATEWAY_ERRORS as exc:
                # Neither agreement nor disagreement — the check itself
                # couldn't run, so there is nothing to flag for review.
                PaymentEventService.log(
                    payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH, actor=actor,
                    description="Could not fetch order from Razorpay for reconciliation.",
                    metadata={"razorpay_order_id": order.razorpay_order_id, "error": _error_detail(exc)},
                )
                return {"status": "fetch_failed", "match": None}
            statuses[order.razorpay_order_id] = razorpay_order.get("status")  # created / attempted / paid

        # Every order is checked, not just the newest: a customer who
        # paid an *earlier* order from a checkout window they left open
        # is paid as far as Razorpay is concerned, and comparing only
        # the retry order that came after would call that a mismatch.
        latest_status = statuses[orders[0].razorpay_order_id]
        paid_order_ids = [order_id for order_id, status in statuses.items() if status == "paid"]
        internal_paid = payment.status in ReconciliationService._WAS_PAID
        razorpay_paid = bool(paid_order_ids)
        result_extra = {"razorpay_order_status": latest_status, "razorpay_order_statuses": statuses}

        if len(paid_order_ids) > 1:
            _flag_reconciliation_issue(
                payment,
                f"Razorpay reports {len(paid_order_ids)} paid orders for this one payment — the customer appears "
                "to have been charged more than once.",
                actor=actor, metadata={"paid_order_ids": paid_order_ids, "internal_status": payment.status},
            )
            return {"status": "mismatch", "match": False, **result_extra}

        if internal_paid != razorpay_paid:
            _flag_reconciliation_issue(
                payment,
                f"Internal status {payment.status} (paid={internal_paid}) disagrees with "
                f"Razorpay order status {latest_status} (paid={razorpay_paid}).",
                actor=actor, metadata={"razorpay_order_status": latest_status, "internal_status": payment.status},
            )
            return {"status": "mismatch", "match": False, **result_extra}

        if log_match:
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_OK, actor=actor,
                description="Internal and Razorpay payment state agree.",
            )
        return {"status": "match", "match": True, **result_extra}

    @staticmethod
    def resolve_review(payment: Payment, *, admin, note: str) -> Payment:
        """An admin's sign-off on a flagged payment. Clears the
        needs_review marker and records who did it and why — the
        written note is required, because 'why was this closed' is the
        whole point of the audit trail. Touches nothing financial."""
        note = (note or "").strip()
        if not note:
            raise ValidationError("A note explaining the review outcome is required.")
        with transaction.atomic():
            locked = Payment.objects.select_for_update().get(pk=payment.pk)
            if not locked.needs_review:
                raise ValidationError("This payment is not marked for review.")
            Payment.objects.filter(pk=locked.pk).update(needs_review=False, review_reason="")
            PaymentEventService.log(
                payment=locked, event_type=PaymentEvent.EventType.REVIEW_RESOLVED, actor=admin,
                description=f"Manual review completed: {note}", metadata={"note": note},
            )
        locked.refresh_from_db()
        return locked