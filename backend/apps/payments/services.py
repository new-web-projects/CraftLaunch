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
                             number this app shows anyone — including
                             the 50/50 split, which is cut once, when a
                             project's terms are snapshotted.
  PaymentOrderService        Order creation: ownership, project-state,
                             phase, and duplicate-order checks, then
                             the actual Razorpay API call.
  PaymentSettlementService   The one write path for "Razorpay says this
                             payment was authorized / captured /
                             failed" — checkout verification, the
                             webhook and the status refresh all end
                             here, so they cannot disagree.
  PaymentFinalizationService What a settled payment means for the
                             project (final payment eligible, fully
                             paid) — after the money is committed.
  ProjectCompletionService   Moves a delivered, fully paid project to
                             COMPLETED through the Part 5 state machine.
  PaymentVerificationService Server-side signature + Razorpay-API
                             cross-check verification of a checkout
                             result. Never trusts the frontend.
  PaymentRefreshService      "Ask Razorpay what really happened" — the
                             customer's way back after a closed tab.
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
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import razorpay
import razorpay.errors
import requests
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max, Sum
from django.utils import timezone

from apps.bookings import lifecycle as booking_lifecycle
from apps.configuration.models import SUPPORTED_CURRENCIES
from apps.configuration.services import get_feature_flags, get_payment_configuration, get_pricing_currency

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

# The same idea for a *failed* attempt: Razorpay's own error fields,
# which describe what the bank or the customer did ("declined",
# "cancelled at the payment page"), never what the customer typed. Kept
# on the PaymentTransaction so a failed attempt is preserved, not just
# summarised on the Payment.
_SAFE_FAILURE_FIELDS = ("error_code", "error_description", "error_source", "error_step", "error_reason")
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


# The finding codes the reconciliation check reports (and that
# _flag_reconciliation_issue records in the event's metadata). The admin
# panel names each one; the sentence that goes with it carries the details.
FINDING_INTERNAL_PAID_RAZORPAY_DIFFERS = "internal_paid_razorpay_differs"
FINDING_RAZORPAY_CAPTURED_INTERNAL_PENDING = "razorpay_captured_internal_pending"
FINDING_AMOUNT_MISMATCH = "amount_mismatch"
FINDING_CURRENCY_MISMATCH = "currency_mismatch"
FINDING_MISSING_INTERNAL_TRANSACTION = "missing_internal_transaction"
FINDING_DUPLICATE_TRANSACTION = "duplicate_transaction"

# A mismatch that has its own entry in the payment-event ledger, in
# addition to the generic "flagged for review" entry every finding gets.
_SPECIFIC_MISMATCH_EVENTS = {
    FINDING_AMOUNT_MISMATCH: PaymentEvent.EventType.AMOUNT_MISMATCH,
    FINDING_CURRENCY_MISMATCH: PaymentEvent.EventType.CURRENCY_MISMATCH,
}


def _flag_reconciliation_issue(
    payment: Payment, description: str, *, actor=None, metadata: dict | None = None, finding: str | None = None
) -> None:
    """The one way this module reports "the books and Razorpay disagree
    and code must not resolve it": a RECONCILIATION_MISMATCH event
    saying what happened, plus the payment's needs_review marker so it
    shows up for an admin. Both happen together or not at all — an
    event with no flag is easy to miss, a flag with no event has no
    explanation. Nothing about the payment's status or amounts is
    touched; the history stays as it is.

    `finding` (one of the FINDING_* codes) says what kind of
    disagreement it is. It is kept in the event's metadata, and an
    amount or currency mismatch additionally gets its own ledger entry
    — "what was wrong" next to "it was flagged"."""
    metadata = dict(metadata or {})
    if finding:
        metadata["finding"] = finding
        specific = _SPECIFIC_MISMATCH_EVENTS.get(finding)
        if specific:
            PaymentEventService.log(
                payment=payment, event_type=specific, actor=actor, description=description, metadata=metadata
            )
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
            finding=FINDING_DUPLICATE_TRANSACTION,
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


def _lock_payment_and_order(payment_order_id) -> tuple[Payment, PaymentOrder]:
    """Locks an order and the Payment it belongs to, in the one order
    every writer in this module takes them — the Payment first, then the
    order. Two code paths locking the same pair in opposite orders is the
    classic way for two near-simultaneous requests (a checkout
    verification and a webhook, say) to wait on each other forever on
    PostgreSQL, so there is exactly one way to do it. Two plain
    statements rather than one joined one, so only the rows that are
    meant to be locked are. Must be called inside transaction.atomic()."""
    payment_id = PaymentOrder.objects.filter(pk=payment_order_id).values_list("payment_id", flat=True).first()
    if payment_id is None:
        raise PaymentOrder.DoesNotExist(f"No payment order {payment_order_id}.")
    payment = Payment.objects.select_for_update().get(pk=payment_id)
    order = PaymentOrder.objects.select_for_update().get(pk=payment_order_id)
    order.payment = payment  # the locked copy — no second, stale read through the relation
    return payment, order


@dataclass(frozen=True)
class ProjectTerms:
    """A project's agreed money terms: what its snapshot froze, or — for
    a project that hasn't become financially active yet — what the
    snapshot *will* hold, worked out by the same function."""

    total: Decimal
    currency: str
    advance_amount: Decimal
    final_amount: Decimal
    advance_percent: int
    has_snapshot: bool


class PaymentCalculationService:
    """The one source of truth for every money number this app shows
    anyone — the spec is explicit that duplicating this math in a
    view, a serializer, or a React component is not allowed.

    The 50/50 split is worked out in exactly one place:
    `split_terms`, which both the snapshot (when the terms are frozen)
    and the preview (before they are) call. Everything after that reads
    the frozen terms — the advance amount, the final amount and the
    split itself are properties of the project, not of the catalog."""

    # The platform's default split — the advance share, in whole percent.
    # There is no administrator-configurable split in this codebase
    # (PaymentConfiguration holds keys and the enabled flag, nothing
    # about shares), so this stays the one default; a project's own
    # share lives on its snapshot (ProjectPriceSnapshot.advance_percent),
    # which is where a configurable split would write it.
    ADVANCE_PERCENT = Decimal("50")

    @staticmethod
    def split_terms(price: Decimal, *, advance_percent: Decimal | None = None) -> tuple[Decimal, Decimal, int]:
        """(advance_amount, final_amount, advance_percent) for a price."""
        percent = PaymentCalculationService.ADVANCE_PERCENT if advance_percent is None else Decimal(advance_percent)
        advance, final = split_advance_and_final(Decimal(price), advance_percent=percent)
        return advance, final, int(percent)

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

        The snapshot holds the whole of the project's agreed terms: the
        price and currency, the advance and final amounts, the split
        they were cut by, the package it came from and the booking it
        belongs to. It is written once and never changed.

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
        package = booking.package
        price = package.starting_price
        advance_amount, final_amount, advance_percent = PaymentCalculationService.split_terms(price)
        for part in (advance_amount, final_amount):
            PaymentCalculationService.validate_payable_amount(part)

        try:
            with transaction.atomic():
                return ProjectPriceSnapshot.objects.create(
                    booking=booking,
                    agreed_price=price,
                    currency=currency,
                    advance_percent=advance_percent,
                    advance_amount=advance_amount,
                    final_amount=final_amount,
                    package=package,
                    package_name=_fit(ProjectPriceSnapshot, "package_name", package.name),
                )
        except IntegrityError:
            return ProjectPriceSnapshot.objects.get(booking=booking)

    @staticmethod
    def terms_from_snapshot(snapshot: ProjectPriceSnapshot) -> ProjectTerms:
        return ProjectTerms(
            total=snapshot.agreed_price, currency=snapshot.currency, advance_amount=snapshot.advance_amount,
            final_amount=snapshot.final_amount, advance_percent=snapshot.advance_percent, has_snapshot=True,
        )

    @staticmethod
    def get_terms(booking) -> ProjectTerms:
        """The project's agreed terms: the frozen snapshot's, or the
        preview of what it will freeze. Never from the catalog once a
        snapshot exists."""
        try:
            snapshot = booking.price_snapshot
        except ProjectPriceSnapshot.DoesNotExist:
            snapshot = None
        if snapshot is not None:
            return PaymentCalculationService.terms_from_snapshot(snapshot)
        total = booking.package.starting_price
        advance_amount, final_amount, advance_percent = PaymentCalculationService.split_terms(total)
        # Before a snapshot exists, show the currency one *will* be
        # created in (get_or_create_snapshot reads this same setting) —
        # not a hardcoded "INR" that would disagree with the real
        # snapshot the moment the admin has configured anything else.
        return ProjectTerms(
            total=total, currency=get_pricing_currency(), advance_amount=advance_amount,
            final_amount=final_amount, advance_percent=advance_percent, has_snapshot=False,
        )

    @staticmethod
    def verified_paid_amount(booking) -> Decimal:
        """What this project has verifiably paid: the sum of its settled
        payments (captured by Razorpay and confirmed by this backend).
        Nothing else counts — not an order that exists, not an attempt,
        not a checkout that reported success. The amount on a settled
        Payment is the amount Razorpay was verified to have captured: a
        payment whose captured amount differed is never settled."""
        total = Payment.objects.filter(booking=booking, status__in=Payment.SETTLED_STATUSES).aggregate(
            total=Sum("amount")
        )["total"]
        return round_money(total or Decimal("0.00"))

    @staticmethod
    def remaining_balance(booking, terms: ProjectTerms | None = None) -> Decimal:
        """Agreed price minus the verified amount already paid — never
        below zero. The final payment's order is for exactly this."""
        terms = terms or PaymentCalculationService.get_terms(booking)
        paid = PaymentCalculationService.verified_paid_amount(booking)
        return max(Decimal("0.00"), round_money(terms.total - paid))

    @staticmethod
    def amount_for_phase(booking, phase: str, terms: ProjectTerms | None = None) -> Decimal:
        """What an order for `phase` is for. The advance is the snapshot's
        advance amount; the final is *the remaining balance* (agreed
        price minus what has been verified as paid), which is the
        snapshot's final amount whenever the advance was paid in full —
        and never a number the browser supplied."""
        terms = terms or PaymentCalculationService.get_terms(booking)
        if phase == Payment.Phase.ADVANCE_PAYMENT:
            return terms.advance_amount
        return PaymentCalculationService.remaining_balance(booking, terms)

    @staticmethod
    def amount_refunded(booking) -> Decimal:
        from .models import Refund

        total = Refund.objects.filter(
            payment_transaction__payment_order__payment__booking=booking, status=Refund.Status.PROCESSED
        ).aggregate(total=Sum("amount"))["total"]
        return round_money(total or Decimal("0.00"))

    @staticmethod
    def overpaid_amount(booking) -> Decimal:
        """Money Razorpay captured for this project beyond what its
        payments are for — a second capture against an already-paid
        phase. Always the customer's money to be looked at (the payment
        is flagged for review when it is detected); the app never
        absorbs it silently and never refunds it by itself."""
        captured = (
            PaymentTransaction.objects.filter(
                payment_order__payment__booking=booking, status=PaymentTransaction.Status.CAPTURED
            )
            .values("payment_order__payment_id", "payment_order__payment__amount")
            .annotate(total=Sum("payment_order__amount"))
        )
        extra = Decimal("0.00")
        for row in captured:
            surplus = row["total"] - row["payment_order__payment__amount"]
            if surplus > 0:
                extra += surplus
        return round_money(extra)

    @staticmethod
    def is_fully_paid(booking) -> bool:
        """Both phases settled and the whole agreed price accounted for —
        verified money, never a checkout's say-so."""
        settled = set(
            Payment.objects.filter(booking=booking, status__in=Payment.SETTLED_STATUSES).values_list("phase", flat=True)
        )
        if settled != {Payment.Phase.ADVANCE_PAYMENT, Payment.Phase.FINAL_PAYMENT}:
            return False
        return PaymentCalculationService.remaining_balance(booking) == 0

    @staticmethod
    def is_work_eligible(booking) -> bool:
        """May the developer start work? When payments are switched on,
        only a settled advance makes the project eligible; with payments
        off nothing gates it (Parts 1–5 behave exactly as they did). The
        one definition: the developer's start action and the payment
        summary both ask here."""
        if not get_feature_flags().payments_enabled:
            return True
        return PaymentCalculationService.is_advance_captured(booking)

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
        terms = PaymentCalculationService.get_terms(booking)
        total = terms.total
        currency = terms.currency
        # The split's own percentages, so the page labels its two phases
        # from the figures that produced the amounts instead of carrying
        # a "50%" of its own.
        advance_percent = terms.advance_percent

        payments = {p.phase: p for p in Payment.objects.filter(booking=booking)}
        advance_payment = payments.get(Payment.Phase.ADVANCE_PAYMENT)
        final_payment = payments.get(Payment.Phase.FINAL_PAYMENT)
        is_advance_settled = bool(advance_payment and advance_payment.is_settled)
        is_final_settled = bool(final_payment and final_payment.is_settled)

        amount_paid = PaymentCalculationService.verified_paid_amount(booking)
        amount_due = max(Decimal("0.00"), round_money(total - amount_paid))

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
        is_fully_paid = is_advance_settled and is_final_settled and amount_due == 0

        # Whether each phase can be paid *right now*, and if not why —
        # computed by the same rules create_order enforces
        # (PaymentOrderService.blocked_reason), so the payment page
        # renders this instead of keeping its own copy of the eligible
        # booking statuses. The final phase's amount is the remaining
        # balance, exactly what its order would be for.
        gateway_ready = RazorpayClientFactory.is_ready()
        final_due = PaymentCalculationService.amount_for_phase(booking, Payment.Phase.FINAL_PAYMENT, terms)
        advance_can_pay, advance_blocked_reason = PaymentOrderService.payability(
            booking, Payment.Phase.ADVANCE_PAYMENT, payment=advance_payment, gateway_ready=gateway_ready,
            viewer=viewer, amount=terms.advance_amount, currency=currency,
        )
        final_can_pay, final_blocked_reason = PaymentOrderService.payability(
            booking, Payment.Phase.FINAL_PAYMENT, payment=final_payment, gateway_ready=gateway_ready,
            viewer=viewer, amount=final_due, currency=currency,
        )

        # What the customer is shown for each phase: the backend's own
        # decision (lifecycle.display_state), made from the payment's
        # status — or, before there is a payment, from whether the
        # project has reached the point where the phase can be paid.
        advance_is_due = PaymentOrderService.blocked_reason(booking, Payment.Phase.ADVANCE_PAYMENT) is None
        final_is_due = PaymentOrderService.blocked_reason(booking, Payment.Phase.FINAL_PAYMENT) is None
        advance_state = lifecycle.display_state(
            advance_payment.status if advance_payment else None,
            needs_review=bool(advance_payment and advance_payment.needs_review), is_due=advance_is_due,
        )
        final_state = lifecycle.display_state(
            final_payment.status if final_payment else None,
            needs_review=bool(final_payment and final_payment.needs_review), is_due=final_is_due,
        )

        # The one-line answer to "where is this project's money?".
        if is_fully_paid:
            project_payment_status = lifecycle.FULLY_PAID
        elif is_advance_settled and final_is_due:
            project_payment_status = lifecycle.FINAL_PENDING
        elif is_advance_settled:
            project_payment_status = lifecycle.ADVANCE_PAID
        else:
            project_payment_status = lifecycle.ADVANCE_PENDING

        status_code = booking.status.code
        return {
            "booking_id": booking.id,
            "has_snapshot": terms.has_snapshot,
            "total_amount": total,
            "currency": currency,
            "advance_amount": terms.advance_amount,
            "final_amount": terms.final_amount,
            "advance_percent": advance_percent,
            "final_percent": 100 - advance_percent,
            "amount_paid": amount_paid,
            "amount_due": amount_due,
            "overpaid_amount": PaymentCalculationService.overpaid_amount(booking),
            "amount_refunded": PaymentCalculationService.amount_refunded(booking),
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
            "is_fully_paid": is_fully_paid,
            "advance_state": advance_state,
            "advance_state_display": lifecycle.DISPLAY_STATE_LABELS[advance_state],
            "final_state": final_state,
            "final_state_display": lifecycle.DISPLAY_STATE_LABELS[final_state],
            "project_payment_status": project_payment_status,
            "project_payment_status_display": lifecycle.PROJECT_PAYMENT_STATUS_LABELS[project_payment_status],
            "needs_review": any(p.needs_review for p in payments.values()),
            "work_eligible": PaymentCalculationService.is_work_eligible(booking),
            # Paid ahead of the delivery: the project completes by itself
            # the moment it is delivered (ProjectCompletionService), so
            # there is nothing further for the customer to do.
            "completes_on_delivery": is_final_settled and status_code not in booking_lifecycle.TERMINAL_STATUSES
            and status_code != "delivered",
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
        if status_code == "completed":
            # "Paying a completed project again" is one of the things the
            # backend refuses outright — whatever the phase, whatever the
            # payment rows say.
            return "This project is already completed, so nothing further is due."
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
        if payment.needs_review:
            # The books and Razorpay disagree about this payment and an
            # admin has yet to look: starting another order now is how a
            # customer ends up charged twice for one thing.
            return (
                f"The {phase} is being reviewed by our team, so a new payment can't be started right now. "
                "If you were charged, please contact support."
            )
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
        terms = PaymentCalculationService.terms_from_snapshot(snapshot)
        # The advance is the snapshot's advance amount; the final is the
        # remaining balance — agreed price minus what has been verified
        # as paid. Both worked out here, from the backend's own records;
        # the request carries no amount at all.
        amount = PaymentCalculationService.amount_for_phase(booking, phase, terms)
        if phase == Payment.Phase.FINAL_PAYMENT and amount <= 0:
            raise ValidationError("There is no remaining balance to pay for this project.")
        # Before anything is claimed or sent: an amount Razorpay would
        # refuse (zero, or under its minimum order) must fail here with a
        # clear message, not as a gateway error that repeats on every
        # retry and flips the Payment to FAILED each time.
        PaymentCalculationService.validate_payable_amount(amount)

        # Defensive: the amount a phase is for is fixed by the frozen
        # terms, so a payment whose recorded amount differs from what
        # they now say has been tampered with or corrupted. Refuse to
        # open an order for it, and put it in front of an admin — this
        # write is outside any transaction, so the flag survives the
        # refusal.
        recorded = Payment.objects.filter(booking=booking, phase=phase).first()
        if recorded is not None and recorded.amount != amount and not recorded.is_settled:
            _flag_reconciliation_issue(
                recorded,
                f"The amount on record for this payment ({recorded.amount}) does not match the amount the "
                f"project's agreed terms call for ({amount}); no order was created.",
                actor=customer, finding=FINDING_AMOUNT_MISMATCH,
            )
            raise ValidationError("This payment can't be started right now. Our team has been notified.")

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


# How each channel that can report a payment is named in the ledger.
SOURCE_VERIFY = "verify"
SOURCE_WEBHOOK = "webhook"
SOURCE_REFRESH = "refresh"
_SOURCE_LABELS = {
    SOURCE_VERIFY: "checkout verification",
    SOURCE_WEBHOOK: "webhook",
    SOURCE_REFRESH: "status refresh",
}

# A PaymentTransaction only ever moves forward. Razorpay does not promise
# the order its notifications arrive in (an "authorized" can be delivered
# after the "captured" that followed it), and a late, lower-ranked
# observation must never turn a captured payment back into an authorized
# one.
_TRANSACTION_RANK = {
    PaymentTransaction.Status.FAILED: 0,
    PaymentTransaction.Status.AUTHORIZED: 1,
    PaymentTransaction.Status.CAPTURED: 2,
    PaymentTransaction.Status.PARTIALLY_REFUNDED: 3,
    PaymentTransaction.Status.REFUNDED: 4,
}


@dataclass(frozen=True)
class SettlementResult:
    """What recording one observation from the gateway did."""

    payment: Payment
    settled: bool  # the Payment is paid — by this observation or already
    changed: bool = False  # this call moved the Payment's status
    invalid_transition: bool = False  # the state machine refused the move (flagged for review)
    duplicate_capture: bool = False  # a second capture for an already-paid phase (flagged for review)


class PaymentSettlementService:
    """The one write path for "Razorpay says this payment was authorized,
    captured or failed".

    A customer's checkout verification, Razorpay's webhook and the
    customer's own "check my payment" refresh all learn the same fact
    from the same place and at different times. Each does its own
    checking first — a signature, a webhook signature, a direct lookup —
    but once it has a validated observation it hands it here, and nothing
    else in the app writes a Payment's status from gateway news. That is
    what makes the three converge on one state machine instead of racing:
    they take the same locks in the same order, apply the same rules, and
    are each safe to run any number of times, in any order.

    Everything that decides "what happens next" happens under the row
    locks, on freshly read rows; what the settled payment *means* for the
    project (completion, eligibility) is decided afterwards, by
    PaymentFinalizationService, once the money itself is committed."""

    @staticmethod
    def _record_transaction(order: PaymentOrder, razorpay_payment_id: str, *, status: str, fields: dict, signature: str = ""):
        """Records one gateway payment against its order, once.

        Returns (transaction, created, previous_status). `transaction` is
        None when that Razorpay payment is already on record against a
        *different* order — it is never re-pointed. Must be called under
        the locks _lock_payment_and_order takes."""
        now = timezone.now()
        txn = PaymentTransaction.objects.select_for_update().filter(razorpay_payment_id=razorpay_payment_id).first()
        if txn is None:
            txn = PaymentTransaction.objects.create(
                payment_order=order,
                razorpay_payment_id=razorpay_payment_id,
                razorpay_signature=_fit(PaymentTransaction, "razorpay_signature", signature),
                status=status,
                method=_fit(PaymentTransaction, "method", fields.get("method")),
                verified_at=None if status == PaymentTransaction.Status.FAILED else now,
                captured_at=now if status == PaymentTransaction.Status.CAPTURED else None,
                raw_response=fields,
            )
            return txn, True, None
        if txn.payment_order_id != order.id:
            return None, False, txn.status

        previous = txn.status
        changed = []
        if _TRANSACTION_RANK[status] > _TRANSACTION_RANK.get(previous, 0):
            txn.status = status
            changed.append("status")
            if status == PaymentTransaction.Status.CAPTURED and txn.captured_at is None:
                txn.captured_at = now
                changed.append("captured_at")
        if signature and not txn.razorpay_signature:
            txn.razorpay_signature = _fit(PaymentTransaction, "razorpay_signature", signature)
            changed.append("razorpay_signature")
        if txn.verified_at is None and status != PaymentTransaction.Status.FAILED:
            txn.verified_at = now
            changed.append("verified_at")
        if not txn.raw_response and fields:
            txn.raw_response = fields
            changed.append("raw_response")
        if changed:
            txn.save(update_fields=[*changed, "updated_at"])
        return txn, False, previous

    @staticmethod
    def record_payment(
        payment_order_id,
        *,
        razorpay_payment_id: str,
        razorpay_status: str,
        safe_fields: dict,
        source: str,
        actor=None,
        signature: str = "",
    ) -> SettlementResult:
        """Applies a *validated* "this Razorpay payment is authorized /
        captured" observation — the caller has already checked that it
        belongs to this order and that its amount and currency are the
        ones the order was created for."""
        is_captured = razorpay_status == "captured"
        label = _SOURCE_LABELS[source]
        metadata = {"razorpay_payment_id": razorpay_payment_id, "source": source}
        txn_status = PaymentTransaction.Status.CAPTURED if is_captured else PaymentTransaction.Status.AUTHORIZED

        with transaction.atomic():
            payment, order = _lock_payment_and_order(payment_order_id)
            txn, txn_created, previous = PaymentSettlementService._record_transaction(
                order, razorpay_payment_id, status=txn_status, fields=safe_fields, signature=signature
            )

            if txn is None:
                _flag_reconciliation_issue(
                    payment,
                    f"Razorpay payment {razorpay_payment_id} is already recorded against a different order; ignored.",
                    actor=actor, metadata=metadata,
                )
                result = SettlementResult(payment, payment.is_settled, invalid_transition=True)
            else:
                if txn_created:
                    PaymentEventService.log(
                        payment=payment, event_type=PaymentEvent.EventType.PAYMENT_ATTEMPTED, actor=actor,
                        description="A payment attempt was recorded.", metadata=metadata,
                    )
                newly_captured = is_captured and previous != PaymentTransaction.Status.CAPTURED

                if payment.is_settled:
                    # Already paid — most likely the other channel won the
                    # race and landed first. Nothing left to do to the
                    # Payment; the transaction above is still recorded,
                    # which is what lets a second charge be seen at all.
                    if source == SOURCE_VERIFY:
                        PaymentEventService.log(
                            payment=payment, event_type=PaymentEvent.EventType.VERIFIED, actor=actor,
                            description="Payment was already captured (webhook likely arrived first).",
                            metadata=metadata,
                        )
                    duplicate = False
                    if newly_captured:
                        duplicate = _flag_duplicate_capture(payment, razorpay_payment_id, actor=actor)
                    result = SettlementResult(payment, True, duplicate_capture=duplicate)
                else:
                    new_status = Payment.Status.CAPTURED if is_captured else Payment.Status.AUTHORIZED
                    if payment.status != new_status and not lifecycle.is_valid_transition(payment.status, new_status):
                        _flag_reconciliation_issue(
                            payment,
                            f"{label.capitalize()} reported the payment as {razorpay_status}: attempted invalid "
                            f"transition {payment.status} -> {new_status}; ignored.",
                            actor=actor, metadata=metadata,
                        )
                        result = SettlementResult(payment, False, invalid_transition=True)
                    else:
                        # PAID is permanent. ATTEMPTED is an *active* status,
                        # so it is only ever applied to an order that is
                        # still active: a retired (CANCELLED / EXPIRED)
                        # order that gets an authorization must not become
                        # live again beside the newer order that replaced
                        # it — the database allows one live order per
                        # Payment.
                        if is_captured:
                            order.status = PaymentOrder.Status.PAID
                            order.save(update_fields=["status", "updated_at"])
                        elif order.status in PaymentOrder.ACTIVE_STATUSES and order.status != PaymentOrder.Status.ATTEMPTED:
                            order.status = PaymentOrder.Status.ATTEMPTED
                            order.save(update_fields=["status", "updated_at"])

                        changed = payment.status != new_status
                        payment.status = new_status
                        # A success supersedes the explanation of an earlier
                        # failed attempt — leaving it would show a customer
                        # who has paid a reason they failed.
                        payment.failure_code = ""
                        payment.failure_reason = ""
                        if is_captured:
                            payment.captured_at = timezone.now()
                        payment.save(update_fields=["status", "failure_code", "failure_reason", "captured_at", "updated_at"])

                        if is_captured:
                            PaymentEventService.log(
                                payment=payment, event_type=PaymentEvent.EventType.CAPTURED, actor=actor,
                                description=f"Payment captured via {label}.", metadata=metadata,
                            )
                            if source == SOURCE_VERIFY:
                                PaymentEventService.log(
                                    payment=payment, event_type=PaymentEvent.EventType.VERIFIED, actor=actor,
                                    description="Payment verified — Razorpay status captured.", metadata=metadata,
                                )
                        else:
                            PaymentEventService.log(
                                payment=payment, event_type=PaymentEvent.EventType.PAYMENT_AUTHORIZED, actor=actor,
                                description=f"Payment authorized via {label} — awaiting capture.", metadata=metadata,
                            )
                            if source == SOURCE_VERIFY:
                                PaymentEventService.log(
                                    payment=payment, event_type=PaymentEvent.EventType.VERIFICATION_ATTEMPTED,
                                    actor=actor, description="Payment verified — Razorpay status authorized.",
                                    metadata=metadata,
                                )
                            elif source == SOURCE_WEBHOOK:
                                PaymentEventService.log(
                                    payment=payment, event_type=PaymentEvent.EventType.VERIFIED, actor=actor,
                                    description="Payment authorized via webhook.", metadata=metadata,
                                )
                        result = SettlementResult(payment, payment.is_settled, changed=changed)

        # The money is committed. What it means for the project is worked
        # out now, separately: a problem there must never undo, or hide,
        # a payment that really happened.
        PaymentFinalizationService.after_payment_change(payment.id)
        return result

    @staticmethod
    def record_failure(
        payment_order_id, *, razorpay_payment_id: str | None, entity: dict, source: str, actor=None
    ) -> SettlementResult:
        """Applies a "this attempt failed" observation. The attempt is
        always kept — as a FAILED transaction and a ledger entry — and
        the Payment moves to FAILED (so the customer can try again) only
        when this is the live order's failure and the payment isn't
        already paid."""
        code = _fit(Payment, "failure_code", entity.get("error_code") or "")
        # Razorpay's own error_description is written for the customer
        # ("Your payment was declined by the bank"), which is why — unlike
        # an exception message — it may be stored where the customer can
        # read it.
        reason = _fit(Payment, "failure_reason", entity.get("error_description") or "")
        fields = {k: entity.get(k) for k in (*_SAFE_PAYMENT_FIELDS, *_SAFE_FAILURE_FIELDS)}
        metadata = {"razorpay_payment_id": razorpay_payment_id, "source": source}

        with transaction.atomic():
            payment, order = _lock_payment_and_order(payment_order_id)
            txn_created = False
            if razorpay_payment_id:
                txn, txn_created, _previous = PaymentSettlementService._record_transaction(
                    order, razorpay_payment_id, status=PaymentTransaction.Status.FAILED, fields=fields
                )
                if txn_created:
                    PaymentEventService.log(
                        payment=payment, event_type=PaymentEvent.EventType.PAYMENT_ATTEMPTED, actor=actor,
                        description="A payment attempt was recorded.", metadata=metadata,
                    )

            if payment.is_settled or payment.status == Payment.Status.REFUNDED:
                # An earlier attempt failing after a later one was paid is
                # the out-of-order delivery Razorpay's own docs warn about,
                # not a reason to un-pay anything.
                result = SettlementResult(payment, True)
            else:
                # A failure belongs to one specific order. If this Payment
                # has since moved on to a newer order (the customer
                # retried), a late failure for the *old* one says nothing
                # about the new attempt — and applying it would mark a
                # live, about-to-succeed retry as failed. Record it; only
                # the latest order's failures change the Payment.
                latest_order = payment.orders.order_by("-created_at", "-id").first()
                if latest_order is not None and latest_order.id != order.id:
                    PaymentEventService.log(
                        payment=payment, event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED, actor=actor,
                        description=f"payment.failed for superseded order {order.razorpay_order_id}; ignored.",
                        metadata=metadata,
                    )
                    result = SettlementResult(payment, False)
                elif payment.status == Payment.Status.FAILED:
                    # Another failed attempt on the same order (a declined
                    # card, then a declined UPI): the customer is shown the
                    # latest explanation.
                    payment.failure_code, payment.failure_reason = code, reason
                    payment.save(update_fields=["failure_code", "failure_reason", "updated_at"])
                    if txn_created:
                        PaymentEventService.log(
                            payment=payment, event_type=PaymentEvent.EventType.FAILED, actor=actor,
                            description=reason or "Payment failed.", metadata=metadata,
                        )
                    result = SettlementResult(payment, False)
                elif lifecycle.is_valid_transition(payment.status, Payment.Status.FAILED):
                    payment.status = Payment.Status.FAILED
                    payment.failure_code, payment.failure_reason = code, reason
                    payment.save(update_fields=["status", "failure_code", "failure_reason", "updated_at"])
                    PaymentEventService.log(
                        payment=payment, event_type=PaymentEvent.EventType.FAILED, actor=actor,
                        description=reason or "Payment failed.", metadata=metadata,
                    )
                    result = SettlementResult(payment, False, changed=True)
                else:
                    result = SettlementResult(payment, False)
        return result

    @staticmethod
    def record_pending(payment_order_id, *, razorpay_payment_id: str, source: str, actor=None) -> bool:
        """Applies a "this payment has started but isn't authorized yet"
        observation (Razorpay's `created`): the Payment is PROCESSING,
        not failed and not paid. Returns True if this moved it."""
        with transaction.atomic():
            payment, _order = _lock_payment_and_order(payment_order_id)
            if payment.status != Payment.Status.ORDER_CREATED or not lifecycle.is_valid_transition(
                payment.status, Payment.Status.PENDING
            ):
                return False
            payment.status = Payment.Status.PENDING
            payment.save(update_fields=["status", "updated_at"])
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.VERIFICATION_ATTEMPTED, actor=actor,
                description="Payment is still pending on Razorpay's side.",
                metadata={"razorpay_payment_id": razorpay_payment_id, "source": source},
            )
            return True


class PaymentFinalizationService:
    """What a settled payment means for the *project*, worked out after
    the money is committed.

    Deliberately not part of the settlement transaction: the payment is a
    fact the moment Razorpay confirms it, and the project catching up with
    that fact is a separate step that may be retried — by a refresh, a
    later webhook, the delivery hook or the reconcile_payments sweep —
    without ever risking the money record. Every step here is safe to run
    more than once, and none of it raises: a failure is logged and the
    next trigger does it again."""

    @staticmethod
    def after_payment_change(payment_id) -> None:
        try:
            payment = Payment.objects.select_related("booking", "booking__status").get(pk=payment_id)
            if not payment.is_settled:
                return
            if payment.phase == Payment.Phase.ADVANCE_PAYMENT:
                # The advance is what makes the project eligible for work
                # (PaymentCalculationService.is_work_eligible reads it
                # straight from the settled payment). If the project has
                # meanwhile reached delivery, the final payment is due too.
                PaymentFinalizationService.mark_final_payment_eligible(payment.booking)
            else:
                PaymentFinalizationService._after_final_settled(payment)
        except Exception:  # noqa: BLE001 — see the class docstring: the money is already recorded.
            logger.exception("Could not finalize payment %s; it will be retried.", payment_id)

    @staticmethod
    def _log_once(payment: Payment, event_type: str, description: str, metadata: dict | None = None) -> bool:
        """Appends a ledger entry unless this payment already has one of
        that type — under the payment's row lock, so two callers can't
        both add it. Returns True if this call wrote it."""
        with transaction.atomic():
            locked = Payment.objects.select_for_update().get(pk=payment.pk)
            if locked.events.filter(event_type=event_type).exists():
                return False
            PaymentEventService.log(payment=locked, event_type=event_type, description=description, metadata=metadata)
            return True

    @staticmethod
    def mark_final_payment_eligible(booking) -> bool:
        """Records, once, that the project reached the point where its
        final payment is due — called when the project becomes ready for
        delivery or is delivered (apps.bookings.services), and when an
        advance is settled on a project that is already there. Anchored on
        the advance payment: it is the project's one payment that exists
        by then. Returns True if this call recorded it."""
        try:
            booking = booking.__class__.objects.select_related("status").get(pk=booking.pk)
            if PaymentOrderService.blocked_reason(booking, Payment.Phase.FINAL_PAYMENT) is not None:
                return False
            advance = Payment.objects.filter(booking=booking, phase=Payment.Phase.ADVANCE_PAYMENT).first()
            if advance is None:
                return False
            return PaymentFinalizationService._log_once(
                advance, PaymentEvent.EventType.FINAL_PAYMENT_ELIGIBLE,
                "The project reached delivery — the final payment is now due.",
                {"booking_id": str(booking.id), "project_status": booking.status.code},
            )
        except Exception:  # noqa: BLE001
            logger.exception("Could not record final-payment eligibility for booking %s.", booking.pk)
            return False

    @staticmethod
    def _after_final_settled(payment: Payment) -> None:
        booking = payment.booking
        if PaymentCalculationService.is_fully_paid(booking):
            PaymentFinalizationService._log_once(
                payment, PaymentEvent.EventType.PROJECT_PAYMENT_COMPLETED,
                "The project is fully paid — nothing further is due.",
                {"booking_id": str(booking.id)},
            )
        ProjectCompletionService.complete_if_ready(booking.id)


class ProjectCompletionService:
    """Moves a delivered, fully paid project to COMPLETED — through the
    Part 5 state machine (BookingService.transition_status), never around
    it.

    Completion is decided from the backend's verified financial state and
    the project's own state, never from a browser: the final payment
    settled and confirmed by Razorpay, the whole agreed price accounted
    for, no payment of the project waiting on a review, and the delivery
    on record. The first moment all of those are true — whichever of the
    final payment, the delivery or an admin's sign-off comes last — the
    project completes, exactly once."""

    @staticmethod
    def blocking_reason(booking) -> str | None:
        """Why this project can't be completed by its payments right now,
        or None when it can. The status must be `delivered` — the only
        state the existing machine moves to `completed` from."""
        from apps.bookings.models import ProjectDelivery

        if booking.status.code != "delivered":
            return "The project has not been delivered."
        delivery = ProjectDelivery.objects.filter(booking=booking).first()
        if delivery is None or delivery.delivered_at is None:
            return "There is no delivery on record for this project."
        if not PaymentCalculationService.is_fully_paid(booking):
            return "The project is not fully paid."
        if Payment.objects.filter(booking=booking, needs_review=True).exists():
            return "A payment for this project is waiting for review."
        return None

    @staticmethod
    def complete_if_ready(booking_id) -> bool:
        """Completes the project if every condition holds. Returns True
        only for the call that actually completed it: the booking row is
        locked and its status re-read, so two callers racing — a
        duplicate payment notification, the delivery hook, a sweep — end
        with exactly one completion, one timeline entry, one set of
        notifications."""
        from apps.bookings.models import Booking, BookingTimeline, NotificationEvent, ProjectDelivery
        from apps.bookings.services import BookingService, NotificationService

        try:
            with transaction.atomic():
                booking = Booking.objects.select_for_update(of=("self",)).select_related("status").get(pk=booking_id)
                if ProjectCompletionService.blocking_reason(booking) is not None:
                    return False

                booking = BookingService.transition_status(
                    booking, "completed", actor=None,
                    note="Final payment verified — the project is complete.",
                )
                # Paying the balance on a delivered project is the
                # customer's acceptance of it, the same terminal condition
                # the customer's own "Accept delivery" reaches.
                ProjectDelivery.objects.filter(booking=booking, accepted_at__isnull=True).update(
                    accepted_at=timezone.now()
                )
                BookingTimeline.objects.create(
                    booking=booking,
                    event_type=BookingTimeline.EventType.DELIVERY_ACCEPTED,
                    actor=None,
                    description="Delivery accepted — the final payment was verified.",
                    metadata={"trigger": "final_payment_verified"},
                )
                BookingTimeline.objects.create(
                    booking=booking,
                    event_type=BookingTimeline.EventType.PROJECT_COMPLETED,
                    actor=None,
                    description="Project completed — delivered and fully paid.",
                    metadata={"trigger": "final_payment_verified"},
                )
                NotificationService.notify(
                    recipient=booking.customer,
                    booking=booking,
                    event_type=NotificationEvent.EventType.PROJECT_COMPLETED,
                    message=f'Your project "{booking.website_name}" is complete — thank you for your payment.',
                )
                # No amounts in what the developer is told.
                NotificationService.notify_many(
                    recipients=[a.developer for a in booking.developer_assignments.filter(is_active=True)],
                    booking=booking,
                    event_type=NotificationEvent.EventType.PROJECT_COMPLETED,
                    message=f'"{booking.website_name}" is complete — the final payment has been received.',
                )
                return True
        except Booking.DoesNotExist:
            return False
        except Exception:  # noqa: BLE001 — the payment is already recorded; the sweep completes it later.
            logger.exception("Could not complete booking %s after its final payment.", booking_id)
            return False


class PaymentVerificationService:
    """Server-side verification of a checkout result. This is the
    only path by which a Payment may ever reach CAPTURED from a
    frontend-initiated request — see the module docstring and the
    spec's 'never mark a payment successful merely because the
    frontend said so'.

    What the browser sends is three strings Razorpay Checkout handed it.
    Nothing it says — not a status, not an amount, not "success" — is
    believed: the signature proves the (order, payment) pairing is
    authentic, and Razorpay's own API is then asked what the payment
    actually is (its order, amount, currency and status) before
    anything is recorded."""

    @staticmethod
    def verify_payment(
        payment_order_id, *, razorpay_order_id: str, razorpay_payment_id: str, razorpay_signature: str, customer
    ) -> Payment:
        # The read here is unlocked — everything up to and including
        # the Razorpay API cross-check (client.payment.fetch, a
        # network call) is pure validation with no state mutation, so
        # there's nothing to protect yet. The final state-mutating
        # step re-fetches under the row locks before writing anything
        # (PaymentSettlementService), which is what makes this path and
        # the webhook provably converge instead of racing on whichever
        # one reads a stale in-memory status first.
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
            # Re-fetches under the row locks rather than reusing the
            # unlocked `payment` read at the top of the enclosing
            # function — a stale in-memory status here is worse than
            # just "redundant work": if the webhook already legitimately
            # captured this payment while this call's outer,
            # unlocked read still shows an earlier status, checking
            # is_valid_transition against that stale value would (since
            # most non-terminal statuses *do* have a valid edge onward)
            # incorrectly move an already-resolved payment. Re-fetching
            # locked closes that.
            with transaction.atomic():
                locked_payment, _locked_order = _lock_payment_and_order(payment_order.id)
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
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.SIGNATURE_FAILED, actor=customer,
                description="The checkout signature did not verify.",
                metadata={"razorpay_order_id": razorpay_order_id, "razorpay_payment_id": razorpay_payment_id},
            )
            fail("Signature verification failed.")
            raise ValidationError("Payment verification failed. If you were charged, contact support.")
        PaymentEventService.log(
            payment=payment, event_type=PaymentEvent.EventType.SIGNATURE_VERIFIED, actor=customer,
            description="The checkout signature verified.",
            metadata={"razorpay_order_id": razorpay_order_id, "razorpay_payment_id": razorpay_payment_id},
        )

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
            # the webhook, or a status refresh) try again.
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
                payment, mismatch, actor=customer, metadata={"razorpay_payment_id": razorpay_payment_id},
                finding=FINDING_AMOUNT_MISMATCH,
            )
            raise ValidationError("The payment amount does not match what was expected.")

        if razorpay_payment.get("currency") != payment_order.currency:
            mismatch = (
                f"Currency mismatch: expected {payment_order.currency}, Razorpay reports {razorpay_payment.get('currency')}."
            )
            fail(mismatch)
            _flag_reconciliation_issue(
                payment, mismatch, actor=customer, metadata={"razorpay_payment_id": razorpay_payment_id},
                finding=FINDING_CURRENCY_MISMATCH,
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

        # Every check passed. Hand the validated observation to the one
        # place that writes a payment's status from gateway news — the
        # same place the webhook and the status refresh end up.
        result = PaymentSettlementService.record_payment(
            payment_order.id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_status=razorpay_status,
            safe_fields={k: razorpay_payment.get(k) for k in _SAFE_PAYMENT_FIELDS},
            source=SOURCE_VERIFY,
            actor=customer,
            signature=razorpay_signature,
        )
        if result.invalid_transition:
            # Flagged for review inside record_payment; the customer is
            # told the truth — we saw the payment and a person will look.
            raise ValidationError(
                "We received your payment but couldn't record it automatically. Our team will review it — "
                "please contact support if you don't hear from us."
            )
        return result.payment


def _gateway_payment_entities(client, razorpay_order_id: str) -> list[dict]:
    """The payments Razorpay has recorded against one order (its
    "Fetch payments for an order" API), as plain dicts, oldest first.
    Anything that isn't a payment object is dropped rather than trusted."""
    response = client.order.payments(razorpay_order_id)
    items = response.get("items") if isinstance(response, dict) else None
    entities = [item for item in (items or []) if isinstance(item, dict)]
    return sorted(entities, key=lambda e: e.get("created_at") if isinstance(e.get("created_at"), int) else 0)


class PaymentRefreshService:
    """The customer's way back after a closed tab, a lost connection or
    a webhook that is running late: ask Razorpay what really happened to
    this project's unfinished payments, and record it.

    It is the webhook's twin, not a shortcut around it. What Razorpay
    returns is checked against the order exactly as a webhook is (same
    amount, same currency, same order) and recorded through the same
    PaymentSettlementService, so a refresh, a webhook and a checkout
    verification can arrive in any order, any number of times, and the
    payment ends in the one state. The browser supplies nothing but "look
    again": no status, no amount, no payment id."""

    # Orders checked per payment, newest first — a retry creates a new
    # order, but a customer can still pay from an older checkout window.
    MAX_ORDERS_CHECKED = 5

    # Not paid and not refunded: the payments whose real state might be
    # ahead of ours.
    _UNFINISHED = (
        Payment.Status.ORDER_CREATED, Payment.Status.PENDING, Payment.Status.AUTHORIZED,
        Payment.Status.FAILED, Payment.Status.VERIFICATION_FAILED, Payment.Status.CANCELLED, Payment.Status.EXPIRED,
    )

    @staticmethod
    def refresh(booking, *, customer) -> dict:
        """Returns {"status": ..., "refreshed": bool}. status is one of
        "updated" (a payment's state changed), "unchanged" (Razorpay was
        asked; nothing new), "nothing_to_check" (no unfinished payment)
        or "unavailable" (the gateway can't be reached or is switched
        off). `refreshed` says whether Razorpay was actually consulted."""
        payments = list(
            Payment.objects.filter(booking=booking, customer=customer, status__in=PaymentRefreshService._UNFINISHED)
            .prefetch_related("orders")
            .order_by("created_at")
        )

        changed = False
        consulted = False
        unavailable = False
        if payments:
            try:
                client = RazorpayClientFactory.get_client()
            except ValidationError:
                client = None
                unavailable = True
            if client is not None:
                for payment in payments:
                    outcome = PaymentRefreshService._refresh_payment(client, payment, customer)
                    if outcome is None:
                        unavailable = True
                        break
                    consulted = True
                    changed = changed or outcome

        # Healing pass. Whether or not Razorpay was consulted, a payment
        # that is settled but whose project hasn't caught up (the
        # process died between the two steps) is finished here — this is
        # the "customer comes back later" path for that case.
        for settled in Payment.objects.filter(booking=booking, status__in=Payment.SETTLED_STATUSES):
            PaymentFinalizationService.after_payment_change(settled.id)

        if unavailable and not consulted:
            return {"status": "unavailable", "refreshed": False}
        if not payments:
            return {"status": "nothing_to_check", "refreshed": False}
        return {"status": "updated" if changed else "unchanged", "refreshed": consulted}

    @staticmethod
    def _refresh_payment(client, payment: Payment, customer) -> bool | None:
        """Checks one payment's orders. Returns whether anything changed,
        or None if Razorpay could not be reached."""
        changed = False
        orders = sorted(payment.orders.all(), key=lambda o: (o.created_at, str(o.id)), reverse=True)
        for order in orders[: PaymentRefreshService.MAX_ORDERS_CHECKED]:
            try:
                entities = _gateway_payment_entities(client, order.razorpay_order_id)
            except _GATEWAY_ERRORS as exc:
                PaymentEventService.log(
                    payment=payment, event_type=PaymentEvent.EventType.VERIFICATION_ATTEMPTED, actor=customer,
                    description="Could not fetch payment details from Razorpay for a status refresh.",
                    metadata={"razorpay_order_id": order.razorpay_order_id, "error": _error_detail(exc)},
                )
                return None
            for entity in entities:
                changed = PaymentRefreshService._apply_entity(order, payment, entity, customer) or changed
        return changed

    @staticmethod
    def _apply_entity(order: PaymentOrder, payment: Payment, entity: dict, customer) -> bool:
        razorpay_payment_id = entity.get("id")
        status = entity.get("status")
        if (
            entity.get("order_id") != order.razorpay_order_id
            or not isinstance(razorpay_payment_id, str)
            or not 0 < len(razorpay_payment_id) <= PaymentTransaction._meta.get_field("razorpay_payment_id").max_length
        ):
            return False
        metadata = {"razorpay_payment_id": razorpay_payment_id}

        if status == "created":
            return PaymentSettlementService.record_pending(
                order.id, razorpay_payment_id=razorpay_payment_id, source=SOURCE_REFRESH, actor=customer
            )
        if status == "failed":
            return PaymentSettlementService.record_failure(
                order.id, razorpay_payment_id=razorpay_payment_id, entity=entity, source=SOURCE_REFRESH, actor=customer
            ).changed
        if status not in ("authorized", "captured"):
            # "refunded" is the refund webhooks' to record; anything else
            # is not something to act on.
            return False

        # Same two checks the webhook and the checkout verification make:
        # money of a different amount or currency than the order was
        # created for is recorded as a mismatch for an admin and never
        # counted as paid.
        expected_paise = to_paise(order.amount)
        if entity.get("amount") != expected_paise:
            _flag_reconciliation_issue(
                payment, f"Razorpay reports amount {entity.get('amount')} but the order was for {expected_paise}.",
                actor=customer, metadata=metadata, finding=FINDING_AMOUNT_MISMATCH,
            )
            return False
        if entity.get("currency") != order.currency:
            _flag_reconciliation_issue(
                payment, f"Razorpay reports currency {entity.get('currency')} but the order was in {order.currency}.",
                actor=customer, metadata=metadata, finding=FINDING_CURRENCY_MISMATCH,
            )
            return False

        before = payment.status
        result = PaymentSettlementService.record_payment(
            order.id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_status=status,
            safe_fields={k: entity.get(k) for k in _SAFE_PAYMENT_FIELDS},
            source=SOURCE_REFRESH,
            actor=customer,
        )
        return result.changed or (result.payment.status != before)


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
    def _signature_is_valid(raw_body: str, signature, secret: str) -> bool:
        """Whether `signature` is Razorpay's HMAC of `raw_body` under the
        webhook secret. Same non-ASCII guard as checkout verification: the
        SDK's constant-time compare raises TypeError on non-ASCII text,
        and a header value is exactly the kind of thing a stranger
        controls."""
        if not (isinstance(signature, str) and signature.isascii()):
            return False
        try:
            razorpay.Utility(razorpay.Client(auth=("x", "x"))).verify_webhook_signature(raw_body, signature, secret)
        except razorpay.errors.SignatureVerificationError:
            return False
        return True

    @staticmethod
    def process_webhook(*, raw_body: str, signature: str, event_id: str) -> WebhookEvent:
        # Three stages, each in its own transaction on purpose:
        #   1. the *claim* — the delivery is recorded (and committed) first,
        #      so that a handler that fails still leaves the
        #      WebhookEvent row recording the attempt, exactly the row the
        #      spec requires to survive ("store webhook event... support
        #      idempotency") even when — especially when — processing fails;
        #   2. the *processing* — under a lock on that row, with the
        #      "processed" mark written in the same transaction as the
        #      handler's effects, so an event's effects and its processed
        #      flag land together or not at all;
        #   3. on failure, the error is written to the claimed row.
        # A second delivery of the same event id — Razorpay's at-least-once
        # retries, or a genuinely concurrent duplicate — waits on the row
        # lock in stage 2 and then finds it processed: the event is never
        # processed twice.
        if not event_id:
            raise ValidationError("Missing x-razorpay-event-id header.")
        # The header is attacker-controlled until the signature checks
        # out; an over-long value would be a DataError (500) on
        # PostgreSQL when it reaches the unique column below.
        if len(event_id) > WebhookEvent._meta.get_field("razorpay_event_id").max_length:
            raise ValidationError("Invalid x-razorpay-event-id header.")

        config = RazorpayClientFactory.get_config()
        secret = config.razorpay_webhook_secret

        existing = WebhookEvent.objects.filter(razorpay_event_id=event_id).first()
        if existing and existing.processed:
            # Razorpay's at-least-once delivery means retries are
            # expected and normal, not an error condition — an
            # already-processed duplicate is a silent no-op, not a
            # 4xx (a 4xx would make Razorpay keep retrying forever).
            # Cheapest check first, before any HMAC work. It is noted in
            # the ledger only when the delivery is genuinely Razorpay's
            # (its signature checks out), so a stranger replaying a known
            # event id cannot write ledger rows.
            if secret and WebhookService._signature_is_valid(raw_body, signature, secret):
                PaymentEventService.log(
                    event_type=PaymentEvent.EventType.WEBHOOK_DUPLICATE,
                    description=f"Duplicate delivery of webhook event {event_id} ignored.",
                    metadata={"razorpay_event_id": event_id},
                )
            return existing

        if not secret:
            raise ValidationError("Webhook secret is not configured.")

        if not WebhookService._signature_is_valid(raw_body, signature, secret):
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

        # Stage 1: claim. A row left by an earlier *unverified* delivery
        # of this id is upgraded to the verified one.
        with transaction.atomic():
            claimed, created = WebhookEvent.objects.select_for_update().get_or_create(
                razorpay_event_id=event_id,
                defaults={"event_type": event_type, "payload": payload, "signature_verified": True, "error_message": ""},
            )
            if not created and not claimed.signature_verified:
                claimed.event_type = event_type
                claimed.payload = payload
                claimed.signature_verified = True
                claimed.error_message = ""
                claimed.save(update_fields=["event_type", "payload", "signature_verified", "error_message"])

        # Stage 2: process, once.
        try:
            with transaction.atomic():
                webhook_event = WebhookEvent.objects.select_for_update().get(pk=claimed.pk)
                if webhook_event.processed:
                    PaymentEventService.log(
                        event_type=PaymentEvent.EventType.WEBHOOK_DUPLICATE,
                        description=f"Duplicate delivery of webhook event {event_id} ignored.",
                        metadata={"razorpay_event_id": event_id},
                    )
                    return webhook_event
                WebhookService._route_event(webhook_event, payload, event_type)
                webhook_event.processed = True
                webhook_event.processed_at = timezone.now()
                webhook_event.error_message = ""
                webhook_event.save(update_fields=["processed", "processed_at", "error_message"])
        except Exception as exc:  # noqa: BLE001 — deliberately broad: any handler failure must still
            # leave the WebhookEvent row recording the attempt, so a bug in one
            # handler doesn't look identical to "never received" on retry.
            WebhookEvent.objects.filter(pk=claimed.pk, processed=False).update(error_message=str(exc)[:500])
            raise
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
            # receipt of it. (A capture whose payment.captured was never
            # delivered is found by the customer's status refresh and by
            # the reconciliation check.)
            pass
        else:
            PaymentEventService.log(
                event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED, description=f"Received unhandled webhook event type: {event_type}."
            )

    @staticmethod
    def _handle_payment_event(payload: dict, event_type: str, razorpay_event_id: str) -> None:
        """payment.authorized / payment.captured / payment.failed. This
        handler validates what the webhook says against the order it names
        and then hands the observation to PaymentSettlementService — the
        same place a checkout verification ends up — so the two arrive at
        one state however they interleave."""
        payment_entity = _dig(payload, "payload", "payment", "entity")
        razorpay_payment_id = payment_entity.get("id")
        razorpay_order_id = payment_entity.get("order_id")
        event_metadata = {"razorpay_payment_id": razorpay_payment_id, "razorpay_event_id": razorpay_event_id}

        if not razorpay_order_id:
            PaymentEventService.log(
                event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                description=f"Webhook {event_type} had no order_id; ignored.",
                metadata=event_metadata,
            )
            return

        payment_order = PaymentOrder.objects.select_related("payment").filter(razorpay_order_id=razorpay_order_id).first()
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
            description=f"Webhook received: {event_type}.", metadata=event_metadata,
        )

        # A payment id is what a transaction is recorded under; a body
        # without a usable one can't be recorded, and retrying it would
        # never change that.
        has_payment_id = (
            isinstance(razorpay_payment_id, str)
            and 0 < len(razorpay_payment_id) <= PaymentTransaction._meta.get_field("razorpay_payment_id").max_length
        )

        if event_type == "payment.failed":
            PaymentSettlementService.record_failure(
                payment_order.id,
                razorpay_payment_id=razorpay_payment_id if has_payment_id else None,
                entity=payment_entity, source=SOURCE_WEBHOOK,
            )
            return

        if not has_payment_id:
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.WEBHOOK_RECEIVED,
                description=f"Webhook {event_type} had no usable payment id; ignored.", metadata=event_metadata,
            )
            return

        expected_paise = to_paise(payment_order.amount)
        if payment_entity.get("amount") != expected_paise:
            _flag_reconciliation_issue(
                payment, f"Webhook amount {payment_entity.get('amount')} != expected {expected_paise}.",
                metadata={"razorpay_payment_id": razorpay_payment_id}, finding=FINDING_AMOUNT_MISMATCH,
            )
            return

        # The synchronous verify path checks currency as well as
        # amount; the webhook path must hold the same line, or a
        # 500 USD capture would satisfy a 500 INR order here.
        if payment_entity.get("currency") != payment_order.currency:
            _flag_reconciliation_issue(
                payment,
                f"Webhook currency {payment_entity.get('currency')} != expected {payment_order.currency}.",
                metadata={"razorpay_payment_id": razorpay_payment_id}, finding=FINDING_CURRENCY_MISMATCH,
            )
            return

        result = PaymentSettlementService.record_payment(
            payment_order.id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_status="captured" if event_type == "payment.captured" else "authorized",
            safe_fields={k: payment_entity.get(k) for k in _SAFE_PAYMENT_FIELDS},
            source=SOURCE_WEBHOOK,
        )
        if result.invalid_transition:
            # Already flagged for review inside record_payment. Not an
            # error to raise: a handler failing loudly just makes Razorpay
            # retry the same "invalid" transition forever.
            return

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
    which is itself an audited event.

    A check looks at three things on Razorpay's side — each order's
    status, and the payments recorded against each order — and reports
    findings by code (the FINDING_* constants): the internal record says
    paid and Razorpay doesn't, Razorpay captured and the internal record
    doesn't say paid, an amount or currency that differs from the order,
    a captured payment with no transaction on record, and more than one
    captured payment for what should have been paid once."""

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

    # Razorpay payment statuses that mean the money was captured at some
    # point (a fully refunded payment reads "refunded").
    _GATEWAY_PAID = {"captured", "refunded"}

    @staticmethod
    def reconcile(payment: Payment, *, actor=None, log_match: bool = True) -> dict:
        orders = list(payment.orders.order_by("-created_at", "-id")[: ReconciliationService.MAX_ORDERS_CHECKED])
        if not orders:
            return {"status": "no_order", "match": None, "findings": []}

        client = RazorpayClientFactory.get_client()
        statuses: dict[str, str | None] = {}
        gateway_payments: list[tuple[PaymentOrder, dict]] = []
        for order in orders:
            try:
                razorpay_order = client.order.fetch(order.razorpay_order_id)
                entities = _gateway_payment_entities(client, order.razorpay_order_id)
            except _GATEWAY_ERRORS as exc:
                # Neither agreement nor disagreement — the check itself
                # couldn't run, so there is nothing to flag for review.
                PaymentEventService.log(
                    payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH, actor=actor,
                    description="Could not fetch order from Razorpay for reconciliation.",
                    metadata={"razorpay_order_id": order.razorpay_order_id, "error": _error_detail(exc)},
                )
                return {"status": "fetch_failed", "match": None, "findings": []}
            statuses[order.razorpay_order_id] = razorpay_order.get("status")  # created / attempted / paid
            gateway_payments.extend((order, entity) for entity in entities)

        # Every order is checked, not just the newest: a customer who
        # paid an *earlier* order from a checkout window they left open
        # is paid as far as Razorpay is concerned, and comparing only
        # the retry order that came after would call that a mismatch.
        latest_status = statuses[orders[0].razorpay_order_id]
        paid_order_ids = [order_id for order_id, status in statuses.items() if status == "paid"]
        paid_entities = [
            (order, entity) for order, entity in gateway_payments
            if entity.get("status") in ReconciliationService._GATEWAY_PAID
        ]
        paid_payment_ids = {entity.get("id") for _order, entity in paid_entities if entity.get("id")}
        internal_paid = payment.status in ReconciliationService._WAS_PAID
        razorpay_paid = bool(paid_order_ids) or bool(paid_entities)
        result_extra = {"razorpay_order_status": latest_status, "razorpay_order_statuses": statuses}

        findings: list[dict] = []

        def finding(code: str, detail: str, metadata: dict | None = None) -> None:
            findings.append({"code": code, "detail": detail})
            _flag_reconciliation_issue(payment, detail, actor=actor, metadata=metadata, finding=code)

        # More than one capture for what should be one payment.
        if len(paid_order_ids) > 1 or len(paid_payment_ids) > 1:
            finding(
                FINDING_DUPLICATE_TRANSACTION,
                f"Razorpay reports {max(len(paid_order_ids), len(paid_payment_ids))} paid orders or captured payments "
                "for this one payment — the customer appears to have been charged more than once.",
                {"paid_order_ids": paid_order_ids, "paid_payment_ids": sorted(paid_payment_ids),
                 "internal_status": payment.status},
            )

        # Every captured payment, against the order it was made for.
        known_ids = set(
            PaymentTransaction.objects.filter(razorpay_payment_id__in=paid_payment_ids).values_list(
                "razorpay_payment_id", flat=True
            )
        )
        for order, entity in paid_entities:
            razorpay_payment_id = entity.get("id")
            metadata = {"razorpay_payment_id": razorpay_payment_id, "razorpay_order_id": order.razorpay_order_id}
            expected_paise = to_paise(order.amount)
            if entity.get("amount") != expected_paise:
                finding(
                    FINDING_AMOUNT_MISMATCH,
                    f"Razorpay payment {razorpay_payment_id} was captured for {entity.get('amount')} but the order "
                    f"was for {expected_paise}.",
                    metadata,
                )
            if entity.get("currency") != order.currency:
                finding(
                    FINDING_CURRENCY_MISMATCH,
                    f"Razorpay payment {razorpay_payment_id} was captured in {entity.get('currency')} but the order "
                    f"was in {order.currency}.",
                    metadata,
                )
            if razorpay_payment_id and razorpay_payment_id not in known_ids:
                finding(
                    FINDING_MISSING_INTERNAL_TRANSACTION,
                    f"Razorpay payment {razorpay_payment_id} was captured but no transaction for it is recorded here.",
                    metadata,
                )

        if internal_paid and not razorpay_paid:
            finding(
                FINDING_INTERNAL_PAID_RAZORPAY_DIFFERS,
                f"Internal status {payment.status} (paid={internal_paid}) disagrees with "
                f"Razorpay order status {latest_status} (paid={razorpay_paid}).",
                {"razorpay_order_status": latest_status, "internal_status": payment.status},
            )
        elif razorpay_paid and not internal_paid:
            finding(
                FINDING_RAZORPAY_CAPTURED_INTERNAL_PENDING,
                f"Internal status {payment.status} (paid={internal_paid}) disagrees with "
                f"Razorpay order status {latest_status} (paid={razorpay_paid}).",
                {"razorpay_order_status": latest_status, "internal_status": payment.status},
            )

        if findings:
            return {"status": "mismatch", "match": False, "findings": findings, **result_extra}

        if log_match:
            PaymentEventService.log(
                payment=payment, event_type=PaymentEvent.EventType.RECONCILIATION_OK, actor=actor,
                description="Internal and Razorpay payment state agree.",
            )
        return {"status": "match", "match": True, "findings": [], **result_extra}

    @staticmethod
    def resolve_review(payment: Payment, *, admin, note: str) -> Payment:
        """An admin's sign-off on a flagged payment. Clears the
        needs_review marker and records who did it and why — the
        written note is required, because 'why was this closed' is the
        whole point of the audit trail. Touches nothing financial —
        except that a project whose completion was waiting only on this
        review now completes."""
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
        ProjectCompletionService.complete_if_ready(locked.booking_id)
        return locked

    @staticmethod
    def overview() -> dict:
        """The counts and the latest findings the admin's reconciliation
        panel shows — read from the records, never computed in the
        browser. `last_checked_at` is when a reconciliation check (an
        admin's, or the scheduled one) last ran."""
        flagged = Payment.objects.filter(needs_review=True)
        money_received = list(ReconciliationService._WAS_PAID)
        recent = (
            PaymentEvent.objects.filter(event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH)
            .select_related("actor")
            .order_by("-created_at", "-id")[:10]
        )
        last_checked = PaymentEvent.objects.filter(
            event_type__in=[PaymentEvent.EventType.RECONCILIATION_OK, PaymentEvent.EventType.RECONCILIATION_MISMATCH]
        ).aggregate(last=Max("created_at"))["last"]
        return {
            "needs_review": flagged.count(),
            "needs_review_settled": flagged.filter(status__in=money_received).count(),
            "needs_review_unsettled": flagged.exclude(status__in=money_received).count(),
            "needs_review_advance": flagged.filter(phase=Payment.Phase.ADVANCE_PAYMENT).count(),
            "needs_review_final": flagged.filter(phase=Payment.Phase.FINAL_PAYMENT).count(),
            "verification_failed": Payment.objects.filter(status=Payment.Status.VERIFICATION_FAILED).count(),
            "last_checked_at": last_checked,
            "recent_findings": list(recent),
        }
