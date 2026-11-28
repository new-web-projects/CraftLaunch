# File Path: backend/apps/payments/tests/test_part7_migrations.py
"""
The Part 7 migrations, run for real against a database that already holds
Part 6 data.

Part 7 changed the price snapshot from "a price and a currency" to the
project's whole frozen terms (the advance and final amounts, the split they
were cut by, the package they came from), in three steps so that a table
that already has rows can be altered:

  0005  add the new columns, nullable; widen the payment-event vocabulary
  0006  fill them in for every snapshot Part 6 wrote (a data migration)
  0007  make the two amounts mandatory and add the constraints that tie
        them to the price

A data migration that has only ever seen an empty table has not been
tested, so these tests roll the database back to the last Part 6 migration,
write snapshots the way Part 6 did, and migrate forward. (The reverse
direction is exercised by Part 6's own migration tests too, which roll all
the way back to 0002 and forward again.)
"""

from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from apps.bookings.testing import ensure_project_statuses_seeded
from apps.payments.models import PaymentEvent, ProjectPriceSnapshot
from apps.payments.money import split_advance_and_final

from .test_order_creation import PaymentFixtureMixin

LAST_PART_6 = [("payments", "0004_one_active_order_per_payment")]
COLUMNS_ADDED = [("payments", "0005_snapshot_terms_and_ledger_events")]
BACKFILLED = [("payments", "0006_backfill_snapshot_terms")]

# Agreed prices a Part 6 database could hold: round, odd-paisa (where the
# half-up rounding of the advance matters), and the widest the column allows.
PRICES = [Decimal(p) for p in ("1000.00", "999.99", "1234.56", "333.33", "10.01", "99999999.99")]

# The same prices, split by the rule Part 6 documented and money.py keeps:
# the advance is rounded half-up to the paisa, the final is the remainder.
EXPECTED_SPLIT = {
    Decimal("1000.00"): (Decimal("500.00"), Decimal("500.00")),
    Decimal("999.99"): (Decimal("500.00"), Decimal("499.99")),  # 499.995 rounds up
    Decimal("1234.56"): (Decimal("617.28"), Decimal("617.28")),
    Decimal("333.33"): (Decimal("166.67"), Decimal("166.66")),  # 166.665 rounds up
    Decimal("10.01"): (Decimal("5.01"), Decimal("5.00")),  # 5.005 rounds up
    Decimal("99999999.99"): (Decimal("50000000.00"), Decimal("49999999.99")),
}

PART_7_EVENT_TYPES = {
    "PAYMENT_ATTEMPTED", "PAYMENT_AUTHORIZED", "SIGNATURE_VERIFIED", "SIGNATURE_FAILED", "WEBHOOK_DUPLICATE",
    "AMOUNT_MISMATCH", "CURRENCY_MISMATCH", "FINAL_PAYMENT_ELIGIBLE", "PROJECT_PAYMENT_COMPLETED",
}


class SnapshotTermsMigrationTests(PaymentFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        ensure_project_statuses_seeded()  # a TransactionTestCase flush removes the migration-seeded rows
        self.addCleanup(self._migrate_to_latest)

    # ---- moving the schema --------------------------------------------

    @staticmethod
    def _migrate_to_latest():
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    @staticmethod
    def at(targets):
        """Migrates the database to `targets` (either direction) and
        returns the models as they were there."""
        MigrationExecutor(connection).migrate(targets)
        return MigrationExecutor(connection).loader.project_state(targets).apps

    @staticmethod
    def terms():
        """Every snapshot's terms, as the current model reads them."""
        return {
            s.booking_id: (s.agreed_price, s.advance_percent, s.advance_amount, s.final_amount, s.package_id, s.package_name)
            for s in ProjectPriceSnapshot.objects.all()
        }

    # ---- a Part 6 database --------------------------------------------

    def seed_part6_snapshots(self) -> dict:
        """Rolls back to the last Part 6 migration and writes one snapshot
        per price, the way Part 6 did: a price and a currency, nothing
        more. Returns {booking_id: agreed_price}."""
        bookings = [self._accepted_booking() for _ in PRICES]
        Snapshot = self.at(LAST_PART_6).get_model("payments", "ProjectPriceSnapshot")
        seeded = {}
        for booking, price in zip(bookings, PRICES):
            Snapshot.objects.create(booking_id=booking.id, agreed_price=price, currency="INR")
            seeded[booking.id] = price
        return seeded

    def test_the_database_really_is_at_the_part_6_schema_when_the_snapshots_are_written(self):
        """So the rest of this file is not vacuous: at that point the new columns do not exist."""
        self.seed_part6_snapshots()
        columns = {c.name for c in connection.introspection.get_table_description(
            connection.cursor(), "payments_projectpricesnapshot")}
        self.assertTrue({"agreed_price", "currency"} <= columns)
        self.assertFalse({"advance_percent", "advance_amount", "final_amount", "package_id", "package_name"} & columns)

    # ---- 0005: the columns --------------------------------------------

    def test_after_0005_alone_old_rows_have_the_default_split_and_no_amounts_yet(self):
        seeded = self.seed_part6_snapshots()

        Snapshot = self.at(COLUMNS_ADDED).get_model("payments", "ProjectPriceSnapshot")

        self.assertEqual(Snapshot.objects.count(), len(seeded))
        for snapshot in Snapshot.objects.all():
            self.assertEqual(snapshot.agreed_price, seeded[snapshot.booking_id])  # the price is untouched
            self.assertEqual(snapshot.advance_percent, 50)
            self.assertIsNone(snapshot.advance_amount)
            self.assertIsNone(snapshot.final_amount)
            self.assertIsNone(snapshot.package_id)

    def test_0005_adds_the_new_payment_event_types_and_removes_none(self):
        loader = MigrationExecutor(connection).loader

        def event_types(targets):
            model = loader.project_state(targets).apps.get_model("payments", "PaymentEvent")
            return {value for value, _label in model._meta.get_field("event_type").choices}

        self.assertEqual(event_types(COLUMNS_ADDED) - event_types(LAST_PART_6), PART_7_EVENT_TYPES)
        # Every event type a Part 6 row can hold is still a valid one.
        self.assertLessEqual(event_types(LAST_PART_6), event_types(COLUMNS_ADDED))

    # ---- 0006: the backfill -------------------------------------------

    def test_every_existing_snapshot_gets_the_50_50_terms_of_its_own_price(self):
        seeded = self.seed_part6_snapshots()

        self._migrate_to_latest()

        self.assertEqual(ProjectPriceSnapshot.objects.count(), len(PRICES))
        for snapshot in ProjectPriceSnapshot.objects.all():
            price = seeded[snapshot.booking_id]
            self.assertEqual(snapshot.agreed_price, price)  # never touched
            self.assertEqual(snapshot.currency, "INR")
            self.assertEqual(snapshot.advance_percent, 50)
            self.assertEqual((snapshot.advance_amount, snapshot.final_amount), split_advance_and_final(price))
            self.assertEqual(snapshot.advance_amount + snapshot.final_amount, price)

    def test_the_backfill_rounds_the_advance_half_up_and_derives_the_final_by_subtraction(self):
        """Pinned to written-out numbers, not to money.py: a migration must
        keep meaning what it meant when it ran, even if application code
        later changes."""
        seeded = self.seed_part6_snapshots()

        self._migrate_to_latest()

        for snapshot in ProjectPriceSnapshot.objects.all():
            self.assertEqual(
                (snapshot.advance_amount, snapshot.final_amount), EXPECTED_SPLIT[seeded[snapshot.booking_id]]
            )

    def test_each_snapshot_records_the_package_its_booking_points_at(self):
        self.seed_part6_snapshots()

        self._migrate_to_latest()

        for snapshot in ProjectPriceSnapshot.objects.select_related("booking"):
            self.assertEqual(snapshot.package_id, snapshot.booking.package_id)
            self.assertEqual(snapshot.package_name, self.package.name)

    def test_a_snapshot_that_already_has_its_terms_is_left_alone(self):
        """A row written between 0005 and 0006 (a deploy that ran the
        migrations one at a time) with terms of its own — here a 30/70
        split — must not be recomputed as 50/50."""
        booking = self._accepted_booking()
        Snapshot = self.at(COLUMNS_ADDED).get_model("payments", "ProjectPriceSnapshot")
        Snapshot.objects.create(
            booking_id=booking.id, agreed_price=Decimal("1000.00"), currency="INR", advance_percent=30,
            advance_amount=Decimal("300.00"), final_amount=Decimal("700.00"), package_id=None, package_name="Custom",
        )

        Snapshot = self.at(BACKFILLED).get_model("payments", "ProjectPriceSnapshot")

        snapshot = Snapshot.objects.get(booking_id=booking.id)
        self.assertEqual(
            (snapshot.advance_percent, snapshot.advance_amount, snapshot.final_amount, snapshot.package_name),
            (30, Decimal("300.00"), Decimal("700.00"), "Custom"),
        )
        self.assertIsNone(snapshot.package_id)

    def test_migrating_a_database_with_no_snapshots_changes_nothing(self):
        self.at(LAST_PART_6)

        self._migrate_to_latest()

        self.assertEqual(ProjectPriceSnapshot.objects.count(), 0)

    # ---- 0007: the constraints ----------------------------------------

    def test_the_database_refuses_what_the_constraints_forbid_on_migrated_data(self):
        self.seed_part6_snapshots()
        self._migrate_to_latest()
        snapshot = ProjectPriceSnapshot.objects.get(agreed_price=Decimal("1000.00"))

        # Each change breaks exactly one rule, and the database names it.
        forbidden = [
            ("advance_amount", {"advance_amount": None}),
            ("snapshot_parts_positive", {"advance_amount": Decimal("0.00"), "final_amount": snapshot.agreed_price}),
            ("snapshot_parts_positive", {"advance_amount": snapshot.agreed_price, "final_amount": Decimal("0.00")}),
            ("snapshot_split_percent_in_range", {"advance_percent": 0}),
            ("snapshot_split_percent_in_range", {"advance_percent": 100}),
            ("snapshot_parts_add_up", {"final_amount": snapshot.final_amount + Decimal("1.00")}),
            ("snapshot_parts_add_up", {"advance_amount": snapshot.advance_amount - Decimal("0.10")}),
        ]
        for rule, change in forbidden:
            with self.subTest(change=change):
                with self.assertRaises(IntegrityError) as raised, transaction.atomic():
                    # QuerySet.update goes around the model's own save() guard on purpose.
                    ProjectPriceSnapshot.objects.filter(pk=snapshot.pk).update(**change)
                self.assertIn(rule, str(raised.exception))

        # …and nothing above changed the row.
        snapshot.refresh_from_db()
        self.assertEqual((snapshot.advance_amount, snapshot.final_amount), (Decimal("500.00"), Decimal("500.00")))

    # ---- both directions ----------------------------------------------

    def test_reversing_the_chain_keeps_every_agreed_price_and_going_forward_again_restores_the_terms(self):
        seeded = self.seed_part6_snapshots()
        self._migrate_to_latest()
        migrated = self.terms()

        Snapshot = self.at(LAST_PART_6).get_model("payments", "ProjectPriceSnapshot")

        with self.assertRaises(FieldDoesNotExist):
            Snapshot._meta.get_field("advance_amount")
        self.assertEqual({s.booking_id: s.agreed_price for s in Snapshot.objects.all()}, seeded)  # no price lost

        self._migrate_to_latest()

        self.assertEqual(self.terms(), migrated)  # derived again, identically


class NoPendingMigrationsTests(TestCase):
    def test_the_models_and_the_migrations_agree(self):
        """`makemigrations --check`, as a test: a model change that no
        migration records would leave a fresh database different from a
        migrated one."""
        try:
            call_command("makemigrations", "--check", "--dry-run", verbosity=0)
        except SystemExit as exit_:
            self.fail(f"The models have changes no migration records (makemigrations --check exited {exit_.code}).")

    def test_the_payment_event_choices_in_the_models_are_the_ones_the_migrations_end_with(self):
        loader = MigrationExecutor(connection).loader
        latest = loader.graph.leaf_nodes("payments")
        migrated = loader.project_state(latest).apps.get_model("payments", "PaymentEvent")
        self.assertEqual(
            list(migrated._meta.get_field("event_type").choices), list(PaymentEvent._meta.get_field("event_type").choices)
        )
