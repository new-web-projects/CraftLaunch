# File Path: backend/apps/payments/tests/test_part7_snapshot.py
"""
Part 7 — the project price snapshot: the agreed financial terms of a
project, frozen when it becomes financially active and never changed after.

Covers when it is created, everything it holds, that nothing outside it can
move it (a catalog price change, a rename, a second request, the admin, a
stray save or delete) and that the database itself refuses a snapshot that
could not be paid.
"""

from decimal import Decimal

from django.contrib import admin as django_admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import RequestFactory, TestCase

from apps.bookings.models import Booking
from apps.configuration.models import PaymentConfiguration
from apps.configuration.services import invalidate
from apps.payments.models import Payment, ProjectPriceSnapshot
from apps.payments.services import PaymentCalculationService

from .part7_support import ADVANCE, FINAL, Part7Mixin


class SnapshotCreationTests(Part7Mixin, TestCase):
    def test_no_snapshot_exists_before_the_project_is_financially_active(self):
        booking = self._accepted_booking()
        # Looking at the project's money freezes nothing.
        PaymentCalculationService.get_project_summary(booking, viewer=self.customer)
        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())

    def test_the_first_order_freezes_all_of_the_agreed_terms(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)

        snapshot = ProjectPriceSnapshot.objects.get(booking=booking)
        self.assertEqual(snapshot.agreed_price, Decimal("1000.00"))
        self.assertEqual(snapshot.currency, "INR")
        self.assertEqual(snapshot.advance_percent, 50)
        self.assertEqual(snapshot.advance_amount, Decimal("500.00"))
        self.assertEqual(snapshot.final_amount, Decimal("500.00"))
        self.assertEqual(snapshot.package_id, self.package.id)
        self.assertEqual(snapshot.package_name, "Pay Package")
        self.assertIsNotNone(snapshot.snapshotted_at)

    def test_the_package_name_is_kept_when_the_package_is_renamed(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)
        self.package.name = "A Completely Different Name"
        self.package.save()
        self.assertEqual(ProjectPriceSnapshot.objects.get(booking=booking).package_name, "Pay Package")

    def test_one_snapshot_per_booking_however_many_orders(self):
        booking = self.booking_ready_for_final()
        self.create_order(booking, FINAL)
        self.assertEqual(ProjectPriceSnapshot.objects.filter(booking=booking).count(), 1)

    def test_a_second_request_returns_the_first_snapshot(self):
        booking = self._accepted_booking()
        first = PaymentCalculationService.get_or_create_snapshot(booking)
        self.package.starting_price = Decimal("9000.00")
        self.package.save()

        second = PaymentCalculationService.get_or_create_snapshot(booking)
        third = PaymentCalculationService.get_or_create_snapshot(self.fresh(booking))

        self.assertEqual({first.pk, second.pk, third.pk}, {first.pk})
        self.assertEqual(ProjectPriceSnapshot.objects.filter(booking=booking).count(), 1)
        self.assertEqual(third.agreed_price, Decimal("1000.00"))

    def test_the_loser_of_a_first_request_race_reads_the_winners_snapshot(self):
        booking = self._accepted_booking()
        with self.assertRaises(ProjectPriceSnapshot.DoesNotExist):
            booking.price_snapshot  # this instance now believes there is none — as a second request would
        winner = PaymentCalculationService.get_or_create_snapshot(self.fresh(booking))

        loser = PaymentCalculationService.get_or_create_snapshot(booking)

        self.assertEqual(loser.pk, winner.pk)
        self.assertEqual(ProjectPriceSnapshot.objects.filter(booking=booking).count(), 1)


class SnapshotIsAuthoritativeTests(Part7Mixin, TestCase):
    def test_a_later_catalog_price_change_moves_nothing(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)

        self.package.starting_price = Decimal("5000.00")
        self.package.save()

        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertTrue(summary["has_snapshot"])
        self.assertEqual(summary["total_amount"], Decimal("1000.00"))
        self.assertEqual(summary["advance_amount"], Decimal("500.00"))
        self.assertEqual(summary["final_amount"], Decimal("500.00"))

    def test_the_final_payment_is_worked_out_from_the_frozen_price_not_the_catalog(self):
        booking = self.booking_ready_for_final()
        self.package.starting_price = Decimal("5000.00")
        self.package.save()

        order = self.create_order(booking, FINAL)

        self.assertEqual(order.amount, Decimal("500.00"))

    def test_before_the_terms_are_frozen_the_summary_previews_the_current_price(self):
        booking = self._accepted_booking()
        preview = PaymentCalculationService.get_project_summary(booking, viewer=self.customer)
        self.assertFalse(preview["has_snapshot"])
        self.assertEqual(preview["total_amount"], Decimal("1000.00"))

        self.package.starting_price = Decimal("2000.00")
        self.package.save()
        repriced = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertFalse(repriced["has_snapshot"])
        self.assertEqual(
            (repriced["total_amount"], repriced["advance_amount"], repriced["final_amount"]),
            (Decimal("2000.00"), Decimal("1000.00"), Decimal("1000.00")),
        )

        # The first order freezes what it was previewed as — and from then on it is fixed.
        order = self.create_order(booking, ADVANCE)
        self.assertEqual(order.amount, Decimal("1000.00"))
        self.package.starting_price = Decimal("3000.00")
        self.package.save()
        frozen = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual(frozen["total_amount"], Decimal("2000.00"))

    def test_the_snapshots_own_split_is_what_the_orders_follow(self):
        """The platform default is 50/50, but a project's terms are its
        snapshot's: a snapshot cut at another split drives both orders."""
        booking = self._accepted_booking()
        ProjectPriceSnapshot.objects.create(booking=booking, agreed_price=Decimal("1000.00"), advance_percent=30)

        advance_order = self.create_order(booking, ADVANCE)
        self.assertEqual(advance_order.amount, Decimal("300.00"))
        self.verify(advance_order, self.checkout(advance_order))
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual((summary["advance_percent"], summary["final_percent"]), (30, 70))
        self.assertEqual(summary["percent_paid"], 30)

        booking = self.make_ready(self.start_work(self.fresh(booking)))
        self.assertEqual(self.create_order(booking, FINAL).amount, Decimal("700.00"))

    def test_the_snapshot_currency_is_frozen_with_the_rest(self):
        config = PaymentConfiguration.load()
        config.default_currency = "USD"
        config.save()
        invalidate(PaymentConfiguration)
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.assertEqual(order.currency, "USD")
        self.assertEqual(self.gateway.orders[order.razorpay_order_id]["currency"], "USD")

        config.default_currency = "EUR"
        config.save()
        invalidate(PaymentConfiguration)

        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual(summary["currency"], "USD")


class SnapshotImmutabilityTests(Part7Mixin, TestCase):
    def _snapshot(self):
        booking = self._accepted_booking()
        return PaymentCalculationService.get_or_create_snapshot(booking)

    def test_a_snapshot_cannot_be_modified(self):
        snapshot = self._snapshot()
        snapshot.agreed_price = Decimal("1.00")
        with self.assertRaises(RuntimeError):
            snapshot.save()
        with self.assertRaises(RuntimeError):
            snapshot.save(update_fields=["agreed_price"])
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.agreed_price, Decimal("1000.00"))

    def test_a_snapshot_cannot_be_deleted(self):
        snapshot = self._snapshot()
        with self.assertRaises(RuntimeError):
            snapshot.delete()
        self.assertTrue(ProjectPriceSnapshot.objects.filter(pk=snapshot.pk).exists())

    def test_the_admin_can_neither_change_nor_delete_nor_add_one(self):
        snapshot = self._snapshot()
        model_admin = django_admin.site._registry[ProjectPriceSnapshot]
        request = RequestFactory().get("/")
        request.user = self.admin
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, snapshot))
        self.assertFalse(model_admin.has_delete_permission(request, snapshot))
        for field in ("agreed_price", "advance_amount", "final_amount", "advance_percent", "currency", "package_name"):
            self.assertIn(field, model_admin.readonly_fields)

    def test_a_project_with_a_snapshot_cannot_be_hard_deleted(self):
        snapshot = self._snapshot()
        with self.assertRaises(ProtectedError), transaction.atomic():
            Booking.all_objects.filter(pk=snapshot.booking_id).delete()
        self.assertTrue(ProjectPriceSnapshot.objects.filter(pk=snapshot.pk).exists())


class SnapshotTermsDerivationTests(Part7Mixin, TestCase):
    def test_a_snapshot_created_from_a_price_alone_gets_consistent_terms(self):
        booking = self._accepted_booking()
        snapshot = ProjectPriceSnapshot.objects.create(booking=booking, agreed_price=Decimal("999.99"))
        self.assertEqual(snapshot.advance_amount, Decimal("500.00"))  # 499.995 rounds half-up
        self.assertEqual(snapshot.final_amount, Decimal("499.99"))
        self.assertEqual(snapshot.advance_amount + snapshot.final_amount, snapshot.agreed_price)

    def test_an_odd_price_is_frozen_exactly_and_paid_exactly(self):
        self.package.starting_price = Decimal("999.99")
        self.package.save()
        booking = self._accepted_booking()
        advance_order = self.create_order(booking, ADVANCE)
        self.assertEqual((advance_order.amount, advance_order.amount_paise), (Decimal("500.00"), 50000))
        self.verify(advance_order, self.checkout(advance_order))

        booking = self.make_ready(self.start_work(self.fresh(booking)))
        final_order = self.create_order(booking, FINAL)

        self.assertEqual((final_order.amount, final_order.amount_paise), (Decimal("499.99"), 49999))
        self.assertEqual(advance_order.amount + final_order.amount, Decimal("999.99"))


class SnapshotConstraintTests(Part7Mixin, TestCase):
    """The database refuses a snapshot that could not be paid or that does
    not add up — the backstop behind the service's own checks."""

    def _refused(self, **fields):
        booking = self._accepted_booking()
        values = dict(
            booking=booking, agreed_price=Decimal("1000.00"), advance_percent=50,
            advance_amount=Decimal("500.00"), final_amount=Decimal("500.00"),
        )
        values.update(fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProjectPriceSnapshot.objects.create(**values)
        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())

    def test_a_zero_price_is_refused(self):
        self._refused(agreed_price=Decimal("0.00"), advance_amount=Decimal("0.01"), final_amount=Decimal("0.00"))

    def test_parts_that_do_not_add_up_to_the_price_are_refused(self):
        self._refused(advance_amount=Decimal("700.00"), final_amount=Decimal("500.00"))
        self._refused(advance_amount=Decimal("500.00"), final_amount=Decimal("499.00"))

    def test_a_zero_advance_or_zero_final_is_refused(self):
        self._refused(advance_amount=Decimal("0.00"), final_amount=Decimal("1000.00"))
        self._refused(advance_amount=Decimal("1000.00"), final_amount=Decimal("0.00"))

    def test_a_split_outside_one_to_ninety_nine_percent_is_refused(self):
        self._refused(advance_percent=0)
        self._refused(advance_percent=100)

    def test_a_valid_snapshot_is_accepted(self):
        booking = self._accepted_booking()
        snapshot = ProjectPriceSnapshot.objects.create(
            booking=booking, agreed_price=Decimal("1000.00"), advance_percent=50,
            advance_amount=Decimal("500.00"), final_amount=Decimal("500.00"),
        )
        self.assertEqual(snapshot.advance_amount + snapshot.final_amount, snapshot.agreed_price)


class UnpayablePriceTests(Part7Mixin, TestCase):
    def test_a_price_that_cannot_be_paid_online_is_never_frozen(self):
        """The snapshot is immutable, so freezing a price whose halves are
        below Razorpay's minimum would leave the booking unpayable even after
        the catalog price is corrected."""
        self.package.starting_price = Decimal("1.50")  # halves of 0.75: under the ₹1.00 minimum
        self.package.save()
        booking = self._accepted_booking()

        with self.assertRaises(ValidationError) as ctx:
            self.create_order(booking, ADVANCE)
        self.assertIn("minimum", str(ctx.exception))
        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())
        self.assertFalse(Payment.objects.filter(booking=booking).exists())
        self.assertEqual(self.gateway.orders, {})

        self.package.starting_price = Decimal("2.00")
        self.package.save()
        order = self.create_order(booking, ADVANCE)
        self.assertEqual(order.amount, Decimal("1.00"))
        self.assertEqual(ProjectPriceSnapshot.objects.get(booking=booking).agreed_price, Decimal("2.00"))

    def test_an_unsupported_currency_fails_closed(self):
        config = PaymentConfiguration.load()
        config.default_currency = "XYZ"
        config.save()
        invalidate(PaymentConfiguration)
        booking = self._accepted_booking()

        with self.assertRaises(ValidationError):
            self.create_order(booking, ADVANCE)

        self.assertFalse(ProjectPriceSnapshot.objects.filter(booking=booking).exists())
        self.assertEqual(self.gateway.orders, {})
