# File Path: backend/apps/payments/tests/test_constraints.py
"""
Regression tests for the database-level guarantees behind the payment
rules, and for the migrations that put them there.

The service layer already checks all of these (a payment for nothing is
refused, a retry retires the previous live order). The constraints exist
for the case where that checking has a hole — a new code path, a script,
a manual edit — so each one gets a test that goes around the service and
proves the *database* refuses.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.bookings.testing import ensure_project_statuses_seeded
from apps.payments.models import (
    Payment,
    PaymentEvent,
    PaymentOrder,
    ProjectPriceSnapshot,
)
from apps.payments.services import PaymentOrderService, PaymentVerificationService, WebhookService

from .test_order_creation import PaymentFixtureMixin
from .test_verification import _razorpay_payment_entity
from .test_webhooks import _payment_captured_payload, _signed_body

ADVANCE = Payment.Phase.ADVANCE_PAYMENT
GET_CLIENT = "apps.payments.services.RazorpayClientFactory.get_client"


class AmountConstraintTests(PaymentFixtureMixin, TestCase):
    def test_a_payment_for_nothing_is_refused_by_the_database(self):
        booking = self._accepted_booking()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.create(
                booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("0.00"), currency="INR",
            )

    def test_a_negative_payment_is_refused_by_the_database(self):
        booking = self._accepted_booking()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Payment.objects.create(
                booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("-1.00"), currency="INR",
            )

    def test_a_positive_payment_is_accepted(self):
        booking = self._accepted_booking()
        Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("0.01"), currency="INR",
        )

    def test_an_order_for_nothing_is_refused_by_the_database(self):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"), currency="INR",
        )
        for amount, paise in ((Decimal("0.00"), 50000), (Decimal("500.00"), 0)):
            with self.assertRaises(IntegrityError), transaction.atomic():
                PaymentOrder.objects.create(
                    payment=payment, razorpay_order_id="order_ZERO", amount=amount, amount_paise=paise,
                    currency="INR", receipt="zero-receipt",
                )

    def test_a_price_snapshot_for_nothing_is_refused_by_the_database(self):
        booking = self._accepted_booking()
        for price in (Decimal("0.00"), Decimal("-10.00")):
            with self.assertRaises(IntegrityError), transaction.atomic():
                ProjectPriceSnapshot.objects.create(booking=booking, agreed_price=price, currency="INR")


class OneActiveOrderConstraintTests(PaymentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.payment = Payment.objects.create(
            booking=self.booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        self._numbers = iter(range(1, 1000))

    def _order(self, status, payment=None):
        n = next(self._numbers)
        return PaymentOrder.objects.create(
            payment=payment or self.payment, razorpay_order_id=f"order_C{n}", amount=Decimal("500.00"),
            amount_paise=50000, currency="INR", receipt=f"c-receipt-{n}", status=status,
        )

    def test_the_constraint_covers_exactly_the_statuses_the_service_calls_active(self):
        """The constraint's status list is written out in models.py; this
        fails if it and PaymentOrder.ACTIVE_STATUSES ever drift apart."""
        constraint = next(c for c in PaymentOrder._meta.constraints if c.name == "unique_active_order_per_payment")
        ((lookup, values),) = constraint.condition.children
        self.assertEqual(lookup, "status__in")
        self.assertEqual(set(values), set(PaymentOrder.ACTIVE_STATUSES))

    def test_two_created_orders_for_one_payment_are_refused(self):
        self._order(PaymentOrder.Status.CREATED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._order(PaymentOrder.Status.CREATED)

    def test_a_created_and_an_attempted_order_count_as_two_live_orders(self):
        self._order(PaymentOrder.Status.CREATED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._order(PaymentOrder.Status.ATTEMPTED)

    def test_a_second_live_order_is_refused_even_by_changing_a_retired_orders_status(self):
        self._order(PaymentOrder.Status.CREATED)
        retired = self._order(PaymentOrder.Status.CANCELLED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            retired.status = PaymentOrder.Status.ATTEMPTED
            retired.save(update_fields=["status"])

    def test_retired_orders_do_not_count_as_live(self):
        for status in (PaymentOrder.Status.CANCELLED, PaymentOrder.Status.EXPIRED, PaymentOrder.Status.PAID):
            self._order(status)
        self._order(PaymentOrder.Status.CREATED)  # still exactly one live order
        self.assertEqual(self.payment.orders.count(), 4)

    def test_many_retired_orders_are_fine(self):
        for _ in range(5):
            self._order(PaymentOrder.Status.CANCELLED)
        self.assertEqual(self.payment.orders.count(), 5)

    def test_each_payment_may_have_its_own_live_order(self):
        other_booking = self._accepted_booking(customer=self.other_customer)
        other_payment = Payment.objects.create(
            booking=other_booking, customer=self.other_customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        self._order(PaymentOrder.Status.CREATED)
        self._order(PaymentOrder.Status.CREATED, payment=other_payment)  # no error

    def test_the_final_payment_of_one_booking_has_its_own_live_order_too(self):
        final = Payment.objects.create(
            booking=self.booking, customer=self.customer, phase=Payment.Phase.FINAL_PAYMENT,
            amount=Decimal("500.00"), currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        self._order(PaymentOrder.Status.CREATED)
        self._order(PaymentOrder.Status.CREATED, payment=final)


class CompetingOrderTests(PaymentFixtureMixin, TestCase):
    """What the customer sees when the constraint is what stops a
    duplicate: a friendly message, not a 500 — and the order Razorpay
    created for the losing request stays traceable."""

    def _create_with_a_competing_order_appearing_mid_request(self, booking):
        """A stale claim taken over by a second request while the first is
        still talking to Razorpay: the second request's order is recorded
        while the first request's Razorpay call is still in flight."""
        client = MagicMock()

        def razorpay_call(data):
            payment = Payment.objects.get(booking=booking, phase=ADVANCE)
            PaymentOrder.objects.create(
                payment=payment, razorpay_order_id="order_WINNER", amount=Decimal("500.00"),
                amount_paise=50000, currency="INR", receipt="winner-receipt", status=PaymentOrder.Status.CREATED,
            )
            return {"id": "order_LOSER", "status": "created"}

        client.order.create.side_effect = razorpay_call
        with patch(GET_CLIENT, return_value=client):
            return PaymentOrderService.create_order(booking, phase=ADVANCE, customer=self.customer)

    def test_the_loser_gets_a_friendly_validation_error(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError) as caught:
            self._create_with_a_competing_order_appearing_mid_request(booking)
        self.assertIn("created by another request", caught.exception.messages[0])

    def test_the_winners_order_stays_the_only_live_one_and_the_payment_is_not_failed(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError):
            self._create_with_a_competing_order_appearing_mid_request(booking)

        payment = Payment.objects.get(booking=booking, phase=ADVANCE)
        live = list(payment.orders.filter(status__in=PaymentOrder.ACTIVE_STATUSES))
        self.assertEqual([o.razorpay_order_id for o in live], ["order_WINNER"])
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED)  # the winner's attempt is still good
        self.assertEqual(payment.failure_reason, "")

    def test_the_orphaned_razorpay_order_is_recorded_for_the_audit_trail(self):
        booking = self._accepted_booking()
        with self.assertRaises(ValidationError):
            self._create_with_a_competing_order_appearing_mid_request(booking)

        event = PaymentEvent.objects.get(
            payment__booking=booking, event_type=PaymentEvent.EventType.FAILED,
            description="Could not record Razorpay order order_LOSER.",
        )
        self.assertEqual(event.metadata["razorpay_order_id"], "order_LOSER")
        self.assertIn("IntegrityError", event.metadata["error"])


class RetiredOrderIsNeverRevivedTests(PaymentFixtureMixin, TestCase):
    """A customer can pay from a checkout window they left open after
    retrying. That payment lands on a *retired* order while a newer one
    is live; making the retired one ATTEMPTED would make two live orders
    — which the database refuses, as a 500 at the worst moment."""

    def setUp(self):
        super().setUp()
        self.booking = self._accepted_booking()
        self.payment = Payment.objects.create(
            booking=self.booking, customer=self.customer, phase=ADVANCE, amount=Decimal("500.00"),
            currency="INR", status=Payment.Status.ORDER_CREATED,
        )
        self.old_order = PaymentOrder.objects.create(
            payment=self.payment, razorpay_order_id="order_OLD", amount=Decimal("500.00"), amount_paise=50000,
            currency="INR", receipt="old-receipt", status=PaymentOrder.Status.CANCELLED,
        )
        self.new_order = PaymentOrder.objects.create(
            payment=self.payment, razorpay_order_id="order_NEW", amount=Decimal("500.00"), amount_paise=50000,
            currency="INR", receipt="new-receipt", status=PaymentOrder.Status.CREATED,
        )

    def _verify_old_order(self, razorpay_status):
        client = MagicMock()
        client.payment.fetch.return_value = _razorpay_payment_entity(
            id="pay_OLDWINDOW", order_id="order_OLD", status=razorpay_status
        )
        with patch(GET_CLIENT, return_value=client):
            PaymentVerificationService.verify_payment(
                self.old_order.id, razorpay_order_id="order_OLD", razorpay_payment_id="pay_OLDWINDOW",
                razorpay_signature="sig", customer=self.customer,
            )

    def test_an_authorization_on_the_retired_order_does_not_make_it_live_again(self):
        self._verify_old_order("authorized")  # used to be an IntegrityError once the constraint existed

        self.old_order.refresh_from_db()
        self.new_order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.old_order.status, PaymentOrder.Status.CANCELLED)
        self.assertEqual(self.new_order.status, PaymentOrder.Status.CREATED)
        self.assertEqual(self.payment.status, Payment.Status.AUTHORIZED)

    def test_a_capture_on_the_retired_order_marks_it_paid(self):
        self._verify_old_order("captured")

        self.old_order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.old_order.status, PaymentOrder.Status.PAID)
        self.assertEqual(self.payment.status, Payment.Status.CAPTURED)

    def test_an_authorization_on_the_live_order_still_marks_it_attempted(self):
        client = MagicMock()
        client.payment.fetch.return_value = _razorpay_payment_entity(
            id="pay_NEWWINDOW", order_id="order_NEW", status="authorized"
        )
        with patch(GET_CLIENT, return_value=client):
            PaymentVerificationService.verify_payment(
                self.new_order.id, razorpay_order_id="order_NEW", razorpay_payment_id="pay_NEWWINDOW",
                razorpay_signature="sig", customer=self.customer,
            )
        self.new_order.refresh_from_db()
        self.assertEqual(self.new_order.status, PaymentOrder.Status.ATTEMPTED)

    def _webhook(self, event_type, status):
        payload = _payment_captured_payload(order_id="order_OLD", payment_id="pay_OLDWINDOW")
        payload["event"] = event_type
        payload["payload"]["payment"]["entity"]["status"] = status
        body, signature = _signed_body(payload)
        WebhookService.process_webhook(raw_body=body, signature=signature, event_id=f"evt_{event_type}")

    def test_a_webhook_authorization_on_the_retired_order_does_not_make_it_live_again(self):
        self._webhook("payment.authorized", "authorized")

        self.old_order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.old_order.status, PaymentOrder.Status.CANCELLED)
        self.assertEqual(self.payment.status, Payment.Status.AUTHORIZED)

    def test_a_webhook_capture_on_the_retired_order_marks_it_paid(self):
        self._webhook("payment.captured", "captured")

        self.old_order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.old_order.status, PaymentOrder.Status.PAID)
        self.assertEqual(self.payment.status, Payment.Status.CAPTURED)


class OneActiveOrderMigrationTests(PaymentFixtureMixin, TransactionTestCase):
    """0003 retires duplicate live orders so that 0004 can create the
    unique constraint on a database that already holds some. Run for real
    — rolled back to 0002, given duplicates, migrated forward — because
    a data migration that has only ever seen an empty table has not been
    tested."""

    before = [("payments", "0002_payment_manual_review_and_event_types")]
    after = [("payments", "0004_one_active_order_per_payment")]

    def setUp(self):
        super().setUp()
        ensure_project_statuses_seeded()  # a TransactionTestCase flush removes the migration-seeded rows
        self.addCleanup(self._migrate_to_latest)

    @staticmethod
    def _migrate_to_latest():
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _seed_duplicates_at_0002(self):
        booking = self._accepted_booking()
        other_booking = self._accepted_booking(customer=self.other_customer)

        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        HistoricalPayment = apps.get_model("payments", "Payment")
        HistoricalOrder = apps.get_model("payments", "PaymentOrder")

        crowded = HistoricalPayment.objects.create(
            booking_id=booking.id, customer_id=self.customer.id, phase="ADVANCE_PAYMENT",
            amount=Decimal("500.00"), currency="INR", status="ORDER_CREATED",
        )
        tidy = HistoricalPayment.objects.create(
            booking_id=other_booking.id, customer_id=self.other_customer.id, phase="ADVANCE_PAYMENT",
            amount=Decimal("500.00"), currency="INR", status="ORDER_CREATED",
        )

        base = timezone.now() - timedelta(hours=1)
        created = {}
        for minutes, name, payment, status in (
            (0, "order_PAID", crowded, "PAID"),
            (1, "order_OLDEST", crowded, "CREATED"),
            (2, "order_CANCELLED", crowded, "CANCELLED"),
            (3, "order_MIDDLE", crowded, "ATTEMPTED"),
            (4, "order_NEWEST", crowded, "CREATED"),
            (5, "order_ONLY", tidy, "CREATED"),
        ):
            order = HistoricalOrder.objects.create(
                payment_id=payment.pk, razorpay_order_id=name, amount=Decimal("500.00"), amount_paise=50000,
                currency="INR", receipt=f"mig-{name}", status=status,
            )
            HistoricalOrder.objects.filter(pk=order.pk).update(created_at=base + timedelta(minutes=minutes))
            created[name] = order.pk
        return crowded, tidy

    def _statuses(self):
        return dict(PaymentOrder.objects.values_list("razorpay_order_id", "status"))

    def test_duplicates_exist_at_0002_so_the_test_is_not_vacuous(self):
        self._seed_duplicates_at_0002()
        live = PaymentOrder.objects.filter(status__in=["CREATED", "ATTEMPTED"], payment__phase=ADVANCE)
        self.assertGreater(live.filter(razorpay_order_id__in=["order_OLDEST", "order_MIDDLE", "order_NEWEST"]).count(), 1)

    def test_the_newest_live_order_stays_live_and_the_older_ones_are_cancelled(self):
        self._seed_duplicates_at_0002()

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)

        statuses = self._statuses()
        self.assertEqual(statuses["order_NEWEST"], "CREATED")
        self.assertEqual(statuses["order_MIDDLE"], "CANCELLED")
        self.assertEqual(statuses["order_OLDEST"], "CANCELLED")

    def test_orders_that_were_not_live_are_left_exactly_as_they_were(self):
        self._seed_duplicates_at_0002()
        MigrationExecutor(connection).migrate(self.after)

        statuses = self._statuses()
        self.assertEqual(statuses["order_PAID"], "PAID")
        self.assertEqual(statuses["order_CANCELLED"], "CANCELLED")

    def test_a_payment_with_a_single_live_order_is_untouched(self):
        self._seed_duplicates_at_0002()
        MigrationExecutor(connection).migrate(self.after)
        self.assertEqual(self._statuses()["order_ONLY"], "CREATED")

    def test_no_order_is_deleted_so_every_razorpay_id_is_still_findable(self):
        self._seed_duplicates_at_0002()
        before = set(PaymentOrder.objects.values_list("razorpay_order_id", flat=True))
        MigrationExecutor(connection).migrate(self.after)
        self.assertEqual(set(PaymentOrder.objects.values_list("razorpay_order_id", flat=True)), before)

    def test_once_migrated_the_database_refuses_a_second_live_order(self):
        crowded, _ = self._seed_duplicates_at_0002()
        MigrationExecutor(connection).migrate(self.after)

        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentOrder.objects.create(
                payment_id=crowded.pk, razorpay_order_id="order_TOO_MANY", amount=Decimal("500.00"),
                amount_paise=50000, currency="INR", receipt="mig-too-many", status=PaymentOrder.Status.CREATED,
            )

    def test_migrating_a_clean_database_changes_nothing(self):
        booking = self._accepted_booking()
        MigrationExecutor(connection).migrate(self.before)
        apps = MigrationExecutor(connection).loader.project_state(self.before).apps
        payment = apps.get_model("payments", "Payment").objects.create(
            booking_id=booking.id, customer_id=self.customer.id, phase="ADVANCE_PAYMENT",
            amount=Decimal("500.00"), currency="INR", status="ORDER_CREATED",
        )
        apps.get_model("payments", "PaymentOrder").objects.create(
            payment_id=payment.pk, razorpay_order_id="order_SOLE", amount=Decimal("500.00"), amount_paise=50000,
            currency="INR", receipt="mig-sole", status="CREATED",
        )

        MigrationExecutor(connection).migrate(self.after)

        self.assertEqual(self._statuses(), {"order_SOLE": "CREATED"})