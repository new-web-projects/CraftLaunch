"""
The payment state machine. Same role and same shape as
apps.bookings.lifecycle — a pure, side-effect-free adjacency graph
that services.py checks every transition against, so "arbitrary status
changes" (explicitly disallowed by the spec) simply can't happen: any
edge not listed here is rejected before a single field gets written.

Kept as its own module for the same reason bookings/lifecycle.py is —
so the graph itself is unit-testable without spinning up a Payment,
and so PaymentVerificationService/WebhookService/services.py don't
each carry their own copy of "which moves are legal."
"""

from __future__ import annotations

# Every valid edge. A status with no key here has no outgoing edges —
# REFUNDED is the only fully terminal one; PARTIALLY_REFUNDED can
# still move to a full REFUNDED later.
TRANSITIONS: dict[str, set[str]] = {
    "CREATED": {"ORDER_CREATED", "CANCELLED"},
    "ORDER_CREATED": {"PENDING", "AUTHORIZED", "CAPTURED", "FAILED", "CANCELLED", "EXPIRED", "VERIFICATION_FAILED"},
    "PENDING": {"AUTHORIZED", "CAPTURED", "FAILED", "CANCELLED", "EXPIRED", "VERIFICATION_FAILED"},
    "AUTHORIZED": {"CAPTURED", "FAILED", "REFUNDED"},
    "CAPTURED": {"REFUNDED", "PARTIALLY_REFUNDED"},
    # Every non-terminal failure-ish state can retry — a new
    # PaymentOrder gets created against the same Payment row, which is
    # what actually drives the ORDER_CREATED edge (see
    # PaymentOrderService).
    #
    # They can ALSO still move forward to PENDING / AUTHORIZED /
    # CAPTURED, because "failed" is a statement about one *attempt*,
    # not about the order: Razorpay Checkout lets a customer retry
    # inside the same modal after a failed attempt (a declined card,
    # then UPI), and the retry can succeed on the very same order —
    # and a transient verification error (Razorpay briefly
    # unreachable) says nothing about whether the money moved. When
    # verified evidence of a successful payment arrives, refusing it
    # because an earlier attempt failed would leave a customer who
    # genuinely paid showing as unpaid forever. A rejected edge here is
    # not a safe default for money — it silently discards it.
    "FAILED": {"ORDER_CREATED", "PENDING", "AUTHORIZED", "CAPTURED"},
    "VERIFICATION_FAILED": {"ORDER_CREATED", "PENDING", "AUTHORIZED", "CAPTURED"},
    "CANCELLED": {"ORDER_CREATED", "PENDING", "AUTHORIZED", "CAPTURED"},
    "EXPIRED": {"ORDER_CREATED", "PENDING", "AUTHORIZED", "CAPTURED"},
    "PARTIALLY_REFUNDED": {"REFUNDED"},
}

TERMINAL_STATUSES = {"REFUNDED"}

# Statuses from which creating a fresh PaymentOrder (a retry) is
# allowed. Anything actively in flight (ORDER_CREATED, PENDING,
# AUTHORIZED) must resolve or be explicitly cancelled first — this is
# the rule behind "prevent duplicate active orders".
RETRYABLE_STATUSES = {"CREATED", "FAILED", "VERIFICATION_FAILED", "CANCELLED", "EXPIRED"}


def is_valid_transition(from_status: str, to_status: str) -> bool:
    return to_status in TRANSITIONS.get(from_status, set())


def describe_invalid_transition(from_status: str, to_status: str) -> str:
    # str() so a TextChoices member (what the services pass in) reads as
    # its plain value rather than "Payment.Status.CAPTURED" in the
    # message a customer or admin ends up seeing.
    from_status, to_status = str(from_status), str(to_status)
    if from_status in TERMINAL_STATUSES:
        return f"Payment status {from_status!r} is final and cannot be changed further."
    return f"Cannot move a payment from {from_status!r} to {to_status!r} directly."


# ---------------------------------------------------------------------------
# Part 7 — what a customer is shown.
#
# The status above is the books' own vocabulary (ten-odd values, several
# of which mean the same thing to a person). What the customer — and the
# admin looking over their shoulder — sees is one of nine display states,
# and *the backend decides which*: the browser never maps a raw status to
# a label, so it cannot invent "Paid" for money the backend has not
# verified. This is the single place that mapping lives.
# ---------------------------------------------------------------------------

NOT_DUE = "NOT_DUE"
DUE = "DUE"
PROCESSING = "PROCESSING"
VERIFICATION_PENDING = "VERIFICATION_PENDING"
PAID = "PAID"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
REFUNDED = "REFUNDED"

DISPLAY_STATE_LABELS: dict[str, str] = {
    NOT_DUE: "Not due",
    DUE: "Due",
    PROCESSING: "Processing",
    VERIFICATION_PENDING: "Verification pending",
    PAID: "Paid",
    FAILED: "Failed",
    CANCELLED: "Cancelled",
    RECONCILIATION_REQUIRED: "Reconciliation required",
    REFUNDED: "Refunded",
}

# Money may be on its way: the customer is asked to wait and check again,
# not to pay a second time.
PENDING_STATES = {PROCESSING, VERIFICATION_PENDING}

# "This phase has been paid for" — mirrors Payment.SETTLED_STATUSES. A
# partial refund leaves the money received and mostly kept.
SETTLED_STATUSES = {"CAPTURED", "PARTIALLY_REFUNDED"}


def display_state(status: str | None, *, needs_review: bool = False, is_due: bool = False) -> str:
    """The state shown for one payment phase.

    `status` is the Payment's status, or None when the phase has no
    Payment yet (nothing has been attempted); then it is DUE if the
    project is at the point where the phase can be paid, NOT_DUE if not.
    Money received always shows as PAID — a flag for review does not
    un-pay a customer — and a fully refunded payment as REFUNDED. Any
    other payment the books and Razorpay disagree about shows as
    RECONCILIATION_REQUIRED rather than as a guess at its outcome."""
    status = str(status) if status is not None else None
    if status is None:
        return DUE if is_due else NOT_DUE
    if status in SETTLED_STATUSES:
        return PAID
    if status == "REFUNDED":
        return REFUNDED
    if needs_review:
        return RECONCILIATION_REQUIRED
    if status == "AUTHORIZED":
        return VERIFICATION_PENDING
    if status == "PENDING":
        return PROCESSING
    if status in ("FAILED", "VERIFICATION_FAILED"):
        return FAILED
    if status in ("CANCELLED", "EXPIRED"):
        return CANCELLED
    # CREATED / ORDER_CREATED: an order exists (or is being made) and the
    # customer has not paid yet.
    return DUE


def is_pending_state(state: str | None) -> bool:
    return state in PENDING_STATES


# The one-line answer to "where is this project's money?", for the
# project page and — because it says nothing about amounts or
# reconciliation — the developer as well.
ADVANCE_PENDING = "ADVANCE_PENDING"
ADVANCE_PAID = "ADVANCE_PAID"
FINAL_PENDING = "FINAL_PENDING"
FULLY_PAID = "FULLY_PAID"

PROJECT_PAYMENT_STATUS_LABELS: dict[str, str] = {
    ADVANCE_PENDING: "Advance pending",
    ADVANCE_PAID: "Advance paid",
    FINAL_PENDING: "Final payment pending",
    FULLY_PAID: "Fully paid",
}
