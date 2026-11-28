# File Path: backend/apps/payments/tests/test_part7_concurrency.py
"""
Part 7 — the convergence guarantees, under real threads.

A customer's checkout verification, Razorpay's webhook and the customer's
own "check my payment" refresh all learn about one payment, at roughly the
same moment, and they must leave the books exactly as if only one of them
had. The sequential tests (test_part7_convergence.py) prove that for every
*order* the three can arrive in; these prove it for the three arriving *at
once*: one transaction per Razorpay payment, one capture in the ledger, a
webhook event applied once however many times it is delivered, and a
project that completes exactly once however many routes notice that it
can.

How a race is run: every racer is a zero-argument callable run in its own
thread, all released together by a barrier, each with its own database
connection (TransactionTestCase — a TestCase wraps everything in one
uncommitted transaction the threads could not see). What is asserted
afterwards is the database's end state, never which thread "won".

SQLite vs PostgreSQL. This suite runs on in-memory SQLite by default (see
config/settings/test.py), and SQLite has no row locks: select_for_update()
is a no-op there, and two writers contending are told "database table is
locked" instead of being queued. So that is the one thing a racer may do
on SQLite besides succeed — fail with the engine's own OperationalError —
and when it does, the test does what Razorpay's webhook redelivery and the
customer's next click do: it makes the same call again, alone, and checks
the invariants after that. Anything else a racer raises is a failure. On
PostgreSQL — the engine production runs on, where the row locks in
PaymentSettlementService._lock_payment_and_order queue the second writer
behind the first — no racer may fail at all, no error may be swallowed
into a log, and no thread may hang waiting on another; the same tests
assert all three there. (The Part 7 verification run executes this file
against a real PostgreSQL server for exactly that reason.)
"""

import threading
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, connections
from django.test import TransactionTestCase

from apps.bookings.models import BookingTimeline, NotificationEvent, ProjectDelivery
from apps.bookings.testing import ensure_project_statuses_seeded
from apps.payments.models import (
    Payment,
    PaymentEvent,
    PaymentOrder,
    PaymentTransaction,
    ProjectPriceSnapshot,
    WebhookEvent,
)
from apps.payments.services import (
    FINDING_DUPLICATE_TRANSACTION,
    PaymentCalculationService,
    PaymentFinalizationService,
    ProjectCompletionService,
)

from .part7_support import ADVANCE, FINAL, LogCapture, Part7Mixin

ON_POSTGRES = connection.vendor == "postgresql"
EV = PaymentEvent.EventType

# What the app logs, and carries on from, when a step *after* the money is
# committed fails (see PaymentFinalizationService / ProjectCompletionService).
# On PostgreSQL none of them may ever be needed by a race.
SWALLOWED_ERROR_MARKERS = (
    "Could not finalize payment",
    "Could not complete booking",
    "Could not record final-payment eligibility",
)


class Outcome:
    """What one racer did: it returned a value, or it raised."""

    def __init__(self):
        self.value = None
        self.error = None
        self.retried = False

    @property
    def ok(self) -> bool:
        """Its call went through — in the race itself, or when it was repeated."""
        return self.error is None or self.retried


def race(*calls, timeout=60) -> list[Outcome]:
    """Runs every call in its own thread, started together, and returns
    what each did, in order. A thread that never finishes is a failure
    (a lock nobody releases), not a hung test run."""
    barrier = threading.Barrier(len(calls))
    outcomes = [Outcome() for _ in calls]

    def run(outcome, call):
        try:
            barrier.wait(timeout=timeout)
            outcome.value = call()
        except Exception as exc:  # noqa: BLE001 — recorded; the test decides what it means
            outcome.error = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(o, c), daemon=True) for o, c in zip(outcomes, calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
    hung = [thread for thread in threads if thread.is_alive()]
    if hung:
        raise AssertionError(f"{len(hung)} of {len(calls)} racers never finished — a lock that is never released?")
    return outcomes


class RaceTestCase(Part7Mixin, TransactionTestCase):
    # TransactionTestCase flushes every table after each test, which also
    # removes the project statuses a migration seeds. serialized_rollback
    # would restore them but is known to collide with contenttypes when
    # several such classes share a run (the same reason Part 6's
    # test_concurrency.py re-seeds by hand).
    def setUp(self):
        ensure_project_statuses_seeded()
        super().setUp()

    # ---- running a race ------------------------------------------------

    @staticmethod
    def unexpected_errors(outcomes, refusals=()) -> list[Exception]:
        """What racers raised other than the app's own refusals a test
        expects (`refusals`)."""
        return [o.error for o in outcomes if o.error is not None and not isinstance(o.error, refusals)]

    def race_then_retry(self, *calls, refusals=()) -> list[Outcome]:
        """Races the calls; then, one at a time, repeats each that the
        SQLite engine cut off with its own lock error. Any other failure —
        and any failure at all on PostgreSQL — fails the test."""
        with LogCapture() as logs:
            outcomes = race(*calls)
        self.race_log = logs.text

        for call, outcome in zip(calls, outcomes):
            error = outcome.error
            if error is None or isinstance(error, refusals):
                continue
            if not ON_POSTGRES and isinstance(error, OperationalError):
                call()  # alone now: it must go through
                outcome.retried = True
                continue
            raise AssertionError(f"A racer failed with {error!r}") from error
        return outcomes

    def assert_nothing_swallowed(self):
        """PostgreSQL only: a post-commit step that failed and was logged
        (and would be redone by the next trigger) is still a failure of the
        locking design, and must not be hidden by that retry."""
        if not ON_POSTGRES:
            return
        for marker in SWALLOWED_ERROR_MARKERS:
            self.assertNotIn(marker, self.race_log)

    # ---- fixtures ------------------------------------------------------

    def open_advance(self):
        """An accepted project whose advance order exists and which the
        customer has paid at Razorpay — and nothing more: the backend has
        not yet heard of it from any channel."""
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        return booking, order, self.checkout(order)

    # ---- what "once" means --------------------------------------------

    def assert_settled_once(self, booking, phase, razorpay_payment_id, *, amount):
        payment = self.payment_of(booking, phase)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertFalse(payment.needs_review)
        self.assertEqual(payment.failure_reason, "")
        transactions = PaymentTransaction.objects.filter(razorpay_payment_id=razorpay_payment_id)
        self.assertEqual(transactions.count(), 1)
        self.assertEqual(transactions.get().status, PaymentTransaction.Status.CAPTURED)
        self.assertEqual(self.count_events(payment, PaymentEvent.EventType.CAPTURED), 1)
        self.assertEqual(payment.orders.filter(status=PaymentOrder.Status.PAID).count(), 1)
        self.assertEqual(payment.amount, amount)
        return payment

    def assert_completed_once(self, booking):
        booking = self.fresh(booking)
        self.assertEqual(booking.status.code, "completed")
        timeline = BookingTimeline.objects.filter(booking=booking)
        self.assertEqual(
            timeline.filter(event_type=BookingTimeline.EventType.STATUS_CHANGED, to_status__code="completed").count(), 1
        )
        self.assertEqual(timeline.filter(event_type=BookingTimeline.EventType.PROJECT_COMPLETED).count(), 1)
        self.assertEqual(timeline.filter(event_type=BookingTimeline.EventType.DELIVERY_ACCEPTED).count(), 1)
        told = NotificationEvent.objects.filter(booking=booking, event_type=NotificationEvent.EventType.PROJECT_COMPLETED)
        self.assertEqual(told.filter(recipient=booking.customer).count(), 1)
        self.assertEqual(told.filter(recipient=self.developer).count(), 1)
        self.assertIsNotNone(ProjectDelivery.objects.get(booking=booking).accepted_at)


# ---------------------------------------------------------------------------
# The agreed terms are frozen once
# ---------------------------------------------------------------------------


class SnapshotRaceTests(RaceTestCase):
    def test_two_simultaneous_first_requests_freeze_one_snapshot(self):
        """The moment a project becomes financially active is the first
        request to pay for it — and a customer who double-clicks makes two
        of them. Exactly one snapshot may come out of that, and both
        requests must be told the same terms."""
        booking = self._accepted_booking()

        def freeze():
            return PaymentCalculationService.get_or_create_snapshot(self.fresh(booking)).pk

        outcomes = self.race_then_retry(freeze, freeze)

        snapshot = ProjectPriceSnapshot.objects.get(booking=booking)  # raises if there are two
        self.assertEqual(
            (snapshot.agreed_price, snapshot.advance_amount, snapshot.final_amount, snapshot.advance_percent),
            (Decimal("1000.00"), Decimal("500.00"), Decimal("500.00"), 50),
        )
        for outcome in outcomes:
            if outcome.error is None:
                self.assertEqual(outcome.value, snapshot.pk)
        self.assertTrue(all(o.ok for o in outcomes))


# ---------------------------------------------------------------------------
# One live order per payment
# ---------------------------------------------------------------------------


class OrderRaceTests(RaceTestCase):
    """Two clicks on Pay at once. Whatever else happens, Razorpay is asked
    for one order, not two."""

    def assert_one_live_order(self, booking, phase, outcomes, orders_before):
        unexpected = self.unexpected_errors(outcomes, refusals=(ValidationError,))
        if ON_POSTGRES:
            self.assertEqual(unexpected, [])
        else:
            for error in unexpected:
                self.assertIsInstance(error, OperationalError)  # SQLite's lock error, nothing else
        if not unexpected:
            # Nothing but the app's own refusals: Razorpay was asked for at
            # most one order. (A lock error on SQLite can leave an order
            # Razorpay made but the app never recorded — traced in the
            # audit trail by design, and not a duplicate *live* order.)
            self.assertLessEqual(len(self.gateway.orders) - orders_before, 1)
        won = [o.value for o in outcomes if o.error is None]
        self.assertEqual(len({order.pk for order in won}), min(len(won), 1))  # every winner holds the same order

        payments = Payment.objects.filter(booking=booking, phase=phase)
        self.assertLessEqual(payments.count(), 1)  # none only if SQLite turned both clicks away
        live = PaymentOrder.objects.filter(payment__in=payments, status__in=PaymentOrder.ACTIVE_STATUSES)
        self.assertLessEqual(live.count(), 1)
        if ON_POSTGRES:
            self.assertEqual(payments.count(), 1)
            self.assertTrue(won, "one click was served")

        # The customer's next click lands on the one order.
        order = self.create_order(booking, phase)
        self.assertEqual(payments.count(), 1)
        self.assertEqual(live.count(), 1)
        self.assertEqual(live.get().pk, order.pk)
        return order

    def test_a_double_clicked_final_payment_opens_one_order(self):
        booking = self.booking_ready_for_final()
        orders_before = len(self.gateway.orders)

        def click():
            return self.create_order(booking, FINAL)

        # The raw race, not race_then_retry: a retry would blur what Razorpay was asked for.
        outcomes = race(click, click)

        order = self.assert_one_live_order(booking, FINAL, outcomes, orders_before)
        self.assertEqual(order.amount, Decimal("500.00"))

    def test_a_double_clicked_retry_after_a_failed_attempt_opens_one_order(self):
        """The payment row already exists this time — failed, so a new order
        is allowed — and it is the row lock, not the unique constraint a
        brand-new payment is protected by, that makes the second click wait."""
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        failure = {"error_code": "BAD_REQUEST_ERROR", "error_description": "Your payment was declined by the bank."}
        self.webhook("payment.failed", first, self.checkout(first, status="failed", **failure), **failure)
        self.assertEqual(self.payment_of(booking, ADVANCE).status, Payment.Status.FAILED)
        orders_before = len(self.gateway.orders)

        def click():
            return self.create_order(booking, ADVANCE)

        outcomes = race(click, click)

        order = self.assert_one_live_order(booking, ADVANCE, outcomes, orders_before)
        self.assertNotEqual(order.pk, first.pk, "the retry has an order of its own")
        # The failed attempt's order is still on record beside the one live order — and no third.
        self.assertEqual(PaymentOrder.objects.filter(payment__booking=booking).count(), 2)


# ---------------------------------------------------------------------------
# A payment reaching the backend by several channels at once
# ---------------------------------------------------------------------------


class PaymentChannelRaceTests(RaceTestCase):
    def test_checkout_verification_and_webhook_record_one_payment(self):
        booking, order, payment_id = self.open_advance()

        outcomes = self.race_then_retry(
            lambda: self.verify(order, payment_id),
            lambda: self.webhook("payment.captured", order, payment_id, event_id="evt_race_verify_vs_webhook"),
        )

        payment = self.assert_settled_once(booking, ADVANCE, payment_id, amount=Decimal("500.00"))
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("500.00"))
        self.assertTrue(PaymentCalculationService.is_work_eligible(self.fresh(booking)))
        self.assertTrue(all(o.ok for o in outcomes))
        self.assertEqual(payment.status, Payment.Status.CAPTURED)

    def test_a_double_clicked_verification_records_one_payment(self):
        booking, order, payment_id = self.open_advance()

        def verify():
            return self.verify(order, payment_id)

        outcomes = self.race_then_retry(verify, verify)

        self.assert_settled_once(booking, ADVANCE, payment_id, amount=Decimal("500.00"))
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("500.00"))
        self.assertTrue(all(o.ok for o in outcomes))

    def test_a_webhook_delivered_twice_at_once_is_applied_once(self):
        booking, order, payment_id = self.open_advance()

        def deliver():
            return self.webhook("payment.captured", order, payment_id, event_id="evt_delivered_twice")

        outcomes = self.race_then_retry(deliver, deliver)

        event = WebhookEvent.objects.get(razorpay_event_id="evt_delivered_twice")  # one row, or this raises
        self.assertTrue(event.processed)
        payment = self.assert_settled_once(booking, ADVANCE, payment_id, amount=Decimal("500.00"))
        # The event's effects were applied once…
        self.assertEqual(self.count_events(payment, PaymentEvent.EventType.WEBHOOK_RECEIVED), 1)
        # …and every other delivery that went through was recognised and noted as a duplicate.
        deliveries = sum(1 for o in outcomes if o.ok)
        self.assertEqual(deliveries, 2)
        self.assertEqual(PaymentEvent.objects.filter(event_type=PaymentEvent.EventType.WEBHOOK_DUPLICATE).count(), deliveries - 1)

    def test_authorized_and_captured_notifications_racing_leave_the_payment_captured(self):
        """Razorpay does not promise the order its notifications arrive in:
        an authorization that lands after the capture must not undo it."""
        booking, order, payment_id = self.open_advance()

        outcomes = self.race_then_retry(
            lambda: self.webhook("payment.authorized", order, payment_id, event_id="evt_race_authorized"),
            lambda: self.webhook("payment.captured", order, payment_id, event_id="evt_race_captured"),
        )

        payment = self.assert_settled_once(booking, ADVANCE, payment_id, amount=Decimal("500.00"))
        self.assertLessEqual(self.count_events(payment, PaymentEvent.EventType.PAYMENT_AUTHORIZED), 1)
        self.assertTrue(all(o.ok for o in outcomes))

    def test_every_route_at_once_still_records_one_payment(self):
        """The checkout verification, the webhook and two browser tabs
        refreshing, all in the same instant."""
        booking, order, payment_id = self.open_advance()

        outcomes = self.race_then_retry(
            lambda: self.verify(order, payment_id),
            lambda: self.webhook("payment.captured", order, payment_id, event_id="evt_race_all_routes"),
            lambda: self.refresh(booking),
            lambda: self.refresh(booking),
        )

        self.assert_settled_once(booking, ADVANCE, payment_id, amount=Decimal("500.00"))
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("500.00"))
        self.assertTrue(all(o.ok for o in outcomes))
        self.assert_nothing_swallowed()

    def test_a_failed_attempt_and_the_successful_retry_racing_end_paid(self):
        """One Razorpay order can see a failed attempt and then a paid one.
        Whichever notification arrives first, the failure must not outlive
        the payment that followed it — and must not be lost either."""
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        failure = {"error_code": "BAD_REQUEST_ERROR", "error_description": "Your payment was declined by the bank."}
        failed_id = self.checkout(order, status="failed", **failure)
        paid_id = self.checkout(order)

        outcomes = self.race_then_retry(
            lambda: self.webhook("payment.failed", order, failed_id, event_id="evt_race_failed", **failure),
            lambda: self.webhook("payment.captured", order, paid_id, event_id="evt_race_paid"),
        )

        payment = self.assert_settled_once(booking, ADVANCE, paid_id, amount=Decimal("500.00"))
        self.assertEqual(
            PaymentTransaction.objects.get(razorpay_payment_id=failed_id).status, PaymentTransaction.Status.FAILED
        )
        self.assertLessEqual(self.count_events(payment, PaymentEvent.EventType.FAILED), 1)
        self.assertTrue(all(o.ok for o in outcomes))

    def test_two_payments_for_one_phase_arriving_together_settle_once_and_flag_the_other(self):
        """The customer retried, then paid in the first checkout window they
        had left open as well as the new one. Razorpay has taken two
        payments; the books must say the phase is paid once, keep both
        charges on record, and put the extra one in front of an admin."""
        booking = self._accepted_booking()
        first_order = self.create_order(booking, ADVANCE)
        failure = {"error_code": "BAD_REQUEST_ERROR", "error_description": "Your payment was declined by the bank."}
        failed_id = self.checkout(first_order, status="failed", **failure)
        self.webhook("payment.failed", first_order, failed_id, **failure)
        second_order = self.create_order(booking, ADVANCE)  # the retry; the first order is retired
        self.assertNotEqual(first_order.pk, second_order.pk)
        paid_first = self.checkout(first_order)
        paid_second = self.checkout(second_order)

        outcomes = self.race_then_retry(
            lambda: self.verify(first_order, paid_first),
            lambda: self.verify(second_order, paid_second),
        )

        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.CAPTURED)
        self.assertEqual(self.count_events(payment, PaymentEvent.EventType.CAPTURED), 1)
        both = PaymentTransaction.objects.filter(
            payment_order__payment=payment, status=PaymentTransaction.Status.CAPTURED
        )
        self.assertEqual(
            set(both.values_list("razorpay_payment_id", flat=True)), {paid_first, paid_second}
        )  # neither charge is forgotten
        self.assertTrue(payment.needs_review)
        flagged = [
            event
            for event in payment.events.filter(event_type=PaymentEvent.EventType.RECONCILIATION_MISMATCH)
            if event.metadata.get("finding") == FINDING_DUPLICATE_TRANSACTION
        ]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("500.00"))  # counted once
        self.assertEqual(PaymentCalculationService.overpaid_amount(booking), Decimal("500.00"))  # but seen
        self.assertTrue(all(o.ok for o in outcomes))


# ---------------------------------------------------------------------------
# A project completes once
# ---------------------------------------------------------------------------


class CompletionRaceTests(RaceTestCase):
    def test_the_final_payment_arriving_by_every_route_completes_the_project_once(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        payment_id = self.checkout(order)

        outcomes = self.race_then_retry(
            lambda: self.verify(order, payment_id),
            lambda: self.webhook("payment.captured", order, payment_id, event_id="evt_race_final"),
            lambda: self.refresh(booking),
            lambda: self.refresh(booking),
        )

        self.assert_settled_once(booking, FINAL, payment_id, amount=Decimal("500.00"))
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("1000.00"))
        # A route that found the project already settled and went no further may leave completion to
        # the next trigger on SQLite; after one more, it is done — and done once.
        ProjectCompletionService.complete_if_ready(booking.id)
        self.assert_completed_once(booking)
        self.assertEqual(self.count_events(self.payment_of(booking, FINAL), PaymentEvent.EventType.PROJECT_PAYMENT_COMPLETED), 1)
        self.assertTrue(all(o.ok for o in outcomes))
        self.assert_nothing_swallowed()

    def test_completion_requested_by_many_at_once_happens_once(self):
        """Everything that completes a project is true, and four callers
        notice at the same instant — a duplicate webhook, a refresh, the
        sweep. The booking row's lock and a re-read of its status are what
        make that one completion."""
        booking = self.booking_delivered_final_due()
        advance = self.payment_of(booking, ADVANCE)
        # Hold completion open while the final payment settles…
        Payment.objects.filter(pk=advance.pk).update(needs_review=True, review_reason="Held for the test.")
        self.pay_final(booking)
        self.assertEqual(self.fresh(booking).status.code, "delivered")
        # …then let every condition be true at once.
        Payment.objects.filter(pk=advance.pk).update(needs_review=False, review_reason="")

        def complete():
            return ProjectCompletionService.complete_if_ready(booking.id)

        with LogCapture() as logs:
            outcomes = race(complete, complete, complete, complete)
        self.race_log = logs.text

        self.assertEqual([o.error for o in outcomes], [None] * 4)  # complete_if_ready never raises
        completions = sum(1 for o in outcomes if o.value is True)
        self.assertLessEqual(completions, 1)
        if completions == 0:
            # Only possible on SQLite, where every caller can be turned away by a lock
            # (and says so in the log). The next trigger completes it.
            self.assertFalse(ON_POSTGRES)
            completions += int(ProjectCompletionService.complete_if_ready(booking.id))
        self.assertEqual(completions, 1)
        self.assert_completed_once(booking)
        self.assertFalse(ProjectCompletionService.complete_if_ready(booking.id))  # and never again
        self.assert_nothing_swallowed()

    def test_a_delivery_landing_with_the_payment_notifications_completes_the_project_once(self):
        """The customer paid the balance while the work was being finished,
        so the delivery is the last condition to arrive — and a late
        duplicate payment notification and a refresh arrive with it."""
        booking = self.booking_ready_for_final()
        self.pay_final(booking)
        final = self.payment_of(booking, FINAL)
        self.assertEqual(self.fresh(booking).status.code, "ready_for_delivery")  # paid, but not yet delivered

        def deliver():
            # Repeated only if the delivery did not happen: a second one is, rightly, refused.
            if self.fresh(booking).status.code in ("waiting_for_customer", "ready_for_delivery"):
                return self.deliver(booking)

        def late_notification():
            PaymentFinalizationService.after_payment_change(final.id)

        outcomes = self.race_then_retry(deliver, late_notification, lambda: self.refresh(booking))

        # The delivery runs the completion check itself; if every route was turned away by a lock
        # (SQLite), the next trigger finishes the job.
        ProjectCompletionService.complete_if_ready(booking.id)
        self.assert_completed_once(booking)
        self.assertEqual(PaymentCalculationService.verified_paid_amount(booking), Decimal("1000.00"))
        self.assertTrue(all(o.ok for o in outcomes))
        self.assert_nothing_swallowed()


# ---------------------------------------------------------------------------
# A ledger entry that is meant to exist once
# ---------------------------------------------------------------------------


class LedgerEntryRaceTests(RaceTestCase):
    """Two ledger entries are written "unless one is already there": that
    the final payment became due, and that the project is fully paid. Every
    channel that notices tries, and several notice at the same moment; the
    payment row's lock is what turns check-then-write into one step. The
    window between the check and the write is a few milliseconds wide, so
    each test races many callers, several times over."""

    CALLERS = 8
    ROUNDS = 5

    def race_noticers(self, notice, payment, event_type):
        """Each round: forget the entry, let CALLERS notice at once, and
        require exactly one entry at the end."""
        for _ in range(self.ROUNDS):
            # Back to "not yet recorded" — as it is for a project that reached this point before
            # the entry existed. (QuerySet.delete goes around the model's append-only guard, which
            # says it does; nothing in the app ever does this.)
            PaymentEvent.objects.filter(payment=payment, event_type=event_type).delete()
            with LogCapture() as logs:
                outcomes = race(*[notice] * self.CALLERS)
            self.race_log = logs.text

            self.assertEqual([o.error for o in outcomes], [None] * self.CALLERS)  # a notice never raises
            self.assertLessEqual(self.count_events(payment, event_type), 1)
            if self.count_events(payment, event_type) == 0:
                # Only possible on SQLite, where every caller can be turned away by a lock.
                self.assertFalse(ON_POSTGRES)
                notice()
            self.assertEqual(self.count_events(payment, event_type), 1)
            self.assert_nothing_swallowed()
        return outcomes

    def test_the_final_payment_becoming_due_is_recorded_once(self):
        booking = self.booking_ready_for_final()
        advance = self.payment_of(booking, ADVANCE)

        def notice():
            return PaymentFinalizationService.mark_final_payment_eligible(booking)

        outcomes = self.race_noticers(notice, advance, EV.FINAL_PAYMENT_ELIGIBLE)

        if ON_POSTGRES:  # the last round, where nothing can have gone wrong silently
            self.assertEqual(sum(1 for o in outcomes if o.value is True), 1, "exactly one caller wrote it")

    def test_the_project_becoming_fully_paid_is_recorded_once(self):
        booking = self.booking_delivered_final_due()
        self.pay_final(booking)
        final = self.payment_of(booking, FINAL)

        def notice():
            PaymentFinalizationService.after_payment_change(final.id)

        self.race_noticers(notice, final, EV.PROJECT_PAYMENT_COMPLETED)
        self.assertEqual(self.fresh(booking).status.code, "completed")
