# File Path: backend/apps/payments/tests/test_part7_reconciliation.py
"""
Part 7 — the reconciliation foundation: what is compared, what is flagged,
what an administrator can do about it, and what the scheduled command does.

The rule under all of it: a disagreement is *flagged, never hidden and never
auto-corrected*. A check writes findings to the ledger and marks the payment
for review; it does not touch a status, an amount or a transaction. An admin
closes a review with a written note, which is itself an audited event.
"""

from datetime import timedelta
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone
from unittest.mock import patch

from apps.payments import lifecycle
from apps.payments.models import Payment, PaymentEvent, PaymentTransaction
from apps.payments.services import PaymentCalculationService, ReconciliationService

from .part7_support import ADVANCE, FINAL, Part7Mixin

EV = PaymentEvent.EventType


def codes(result):
    return [finding["code"] for finding in result["findings"]]


class ReconcileFindingsTests(Part7Mixin, TestCase):
    def _paid_advance(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        payment_id = self.checkout(order)
        self.verify(order, payment_id)
        return booking, order, payment_id

    def test_a_payment_both_sides_agree_on_matches_and_is_logged_as_checked(self):
        booking, order, _ = self._paid_advance()
        payment = self.payment_of(booking, ADVANCE)

        result = ReconciliationService.reconcile(payment, actor=self.admin)

        self.assertEqual((result["status"], result["match"], result["findings"]), ("match", True, []))
        self.assertEqual(result["razorpay_order_status"], "paid")
        self.assertFalse(self.payment_of(booking, ADVANCE).needs_review)
        checked = PaymentEvent.objects.get(payment=payment, event_type=EV.RECONCILIATION_OK)
        self.assertEqual(checked.actor_id, self.admin.id)

    def test_a_quiet_check_writes_nothing_when_asked_not_to(self):
        booking, _order, _ = self._paid_advance()
        before = PaymentEvent.objects.count()
        ReconciliationService.reconcile(self.payment_of(booking, ADVANCE), log_match=False)
        self.assertEqual(PaymentEvent.objects.count(), before)

    def test_our_record_says_paid_and_razorpay_does_not(self):
        booking, order, payment_id = self._paid_advance()
        self.gateway.payments[payment_id]["status"] = "failed"
        self.gateway.orders[order.razorpay_order_id]["status"] = "attempted"

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(codes(result), ["internal_paid_razorpay_differs"])
        payment = self.payment_of(booking, ADVANCE)
        self.assertTrue(payment.needs_review)
        self.assertIn("disagrees", payment.review_reason)
        self.assertEqual(payment.status, Payment.Status.CAPTURED, "a check never rewrites the status")
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertTrue(summary["needs_review"])
        self.assertEqual(summary["advance_state"], lifecycle.PAID, "the money was received; it shows as paid")

    def test_razorpay_captured_and_our_record_does_not_say_so(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)  # captured at Razorpay; no webhook, no verification, no refresh reached us

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertEqual(result["status"], "mismatch")
        self.assertIn("razorpay_captured_internal_pending", codes(result))
        self.assertIn("missing_internal_transaction", codes(result))
        payment = self.payment_of(booking, ADVANCE)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED, "the check records; it does not settle")
        self.assertTrue(payment.needs_review)
        self.assertFalse(PaymentTransaction.objects.exists(), "no transaction is made up for it")
        summary = PaymentCalculationService.get_project_summary(self.fresh(booking), viewer=self.customer)
        self.assertEqual(summary["advance_state"], lifecycle.RECONCILIATION_REQUIRED)

    def test_a_captured_payment_of_the_wrong_amount_is_a_finding(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order, amount=40000)

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertIn("amount_mismatch", codes(result))
        detail = next(f["detail"] for f in result["findings"] if f["code"] == "amount_mismatch")
        self.assertIn("40000", detail)
        self.assertIn("50000", detail)

    def test_a_captured_payment_in_the_wrong_currency_is_a_finding(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order, currency="USD")
        self.assertIn("currency_mismatch", codes(ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))))

    def test_two_captured_payments_for_one_order_is_a_duplicate_finding(self):
        booking, order, _ = self._paid_advance()
        self.checkout(order)  # a second capture at Razorpay

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertIn("duplicate_transaction", codes(result))
        self.assertIn("missing_internal_transaction", codes(result), "and the second one is not on our books")

    def test_a_refunded_payment_is_not_a_mismatch(self):
        booking, _order, payment_id = self._paid_advance()
        Payment.objects.filter(booking=booking, phase=ADVANCE).update(status=Payment.Status.REFUNDED)
        self.gateway.payments[payment_id]["status"] = "refunded"  # the order itself stays "paid" at Razorpay

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertEqual(result["status"], "match")

    def test_a_payment_made_on_an_earlier_order_is_not_a_mismatch_with_the_retry_order(self):
        booking = self._accepted_booking()
        first = self.create_order(booking, ADVANCE)
        self.webhook(
            "payment.failed", first, self.checkout(first, status="failed"),
            error_code="BAD_REQUEST_ERROR", error_description="declined",
        )
        self.create_order(booking, ADVANCE)  # the retry; unpaid
        self.webhook("payment.captured", first, self.checkout(first))  # paid from the old window

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertEqual(result["status"], "match")

    def test_an_unreachable_gateway_is_neither_agreement_nor_disagreement(self):
        booking, _order, _ = self._paid_advance()
        self.gateway.outage = True

        result = ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        self.assertEqual(result, {"status": "fetch_failed", "match": None, "findings": []})
        payment = self.payment_of(booking, ADVANCE)
        self.assertFalse(payment.needs_review, "a check that could not run flags nothing")
        self.assertTrue(
            payment.events.filter(event_type=EV.RECONCILIATION_MISMATCH, description__contains="Could not fetch").exists()
        )

    def test_a_payment_with_no_order_has_nothing_to_compare(self):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=500, currency="INR"
        )
        self.assertEqual(ReconciliationService.reconcile(payment), {"status": "no_order", "match": None, "findings": []})

    def test_a_mismatch_never_hides_or_rewrites_history(self):
        booking, order, payment_id = self._paid_advance()
        payment = self.payment_of(booking, ADVANCE)
        ledger_before = list(payment.events.order_by("id").values_list("id", "event_type", "description"))
        transaction_before = list(PaymentTransaction.objects.values_list("id", "status", "razorpay_payment_id"))
        self.gateway.payments[payment_id]["status"] = "failed"
        self.gateway.orders[order.razorpay_order_id]["status"] = "created"

        ReconciliationService.reconcile(payment)

        payment.refresh_from_db()
        ledger_after = list(payment.events.order_by("id").values_list("id", "event_type", "description"))
        self.assertEqual(ledger_after[: len(ledger_before)], ledger_before, "every earlier entry is still there, unchanged")
        self.assertGreater(len(ledger_after), len(ledger_before))
        self.assertEqual(
            list(PaymentTransaction.objects.values_list("id", "status", "razorpay_payment_id")), transaction_before
        )
        self.assertEqual((payment.status, payment.amount), (Payment.Status.CAPTURED, 500))


class ResolveReviewTests(Part7Mixin, TestCase):
    def _flagged(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.verify(order, self.checkout(order))
        self.webhook("payment.captured", order, self.checkout(order))  # a second capture: flagged
        return booking, self.payment_of(booking, ADVANCE)

    def test_a_written_note_is_required(self):
        _booking, payment = self._flagged()
        for note in ("", "   ", None):
            with self.subTest(note=note), self.assertRaises(ValidationError) as ctx:
                ReconciliationService.resolve_review(payment, admin=self.admin, note=note)
            self.assertIn("note", str(ctx.exception))
        self.assertTrue(self.payment_of(_booking, ADVANCE).needs_review)

    def test_a_payment_that_is_not_flagged_cannot_be_signed_off(self):
        booking = self._accepted_booking()
        self.pay_advance(booking)
        with self.assertRaises(ValidationError) as ctx:
            ReconciliationService.resolve_review(self.payment_of(booking, ADVANCE), admin=self.admin, note="ok")
        self.assertIn("not marked for review", str(ctx.exception))

    def test_a_sign_off_is_audited_and_changes_nothing_financial(self):
        booking, payment = self._flagged()
        before = (payment.status, payment.amount, payment.captured_at)

        resolved = ReconciliationService.resolve_review(
            payment, admin=self.admin, note="Second charge refunded from the Razorpay dashboard."
        )

        self.assertFalse(resolved.needs_review)
        self.assertEqual(resolved.review_reason, "")
        self.assertEqual((resolved.status, resolved.amount, resolved.captured_at), before)
        signed_off = PaymentEvent.objects.get(payment=payment, event_type=EV.REVIEW_RESOLVED)
        self.assertEqual(signed_off.actor_id, self.admin.id)
        self.assertEqual(signed_off.metadata, {"note": "Second charge refunded from the Razorpay dashboard."})
        self.assertIn("Manual review completed", signed_off.description)

    def test_a_payment_cannot_be_signed_off_twice(self):
        booking, payment = self._flagged()
        ReconciliationService.resolve_review(payment, admin=self.admin, note="Looked at it.")
        with self.assertRaises(ValidationError):
            ReconciliationService.resolve_review(self.payment_of(booking, ADVANCE), admin=self.admin, note="Again.")
        self.assertEqual(self.count_events(payment, EV.REVIEW_RESOLVED), 1)


class OverviewTests(Part7Mixin, TestCase):
    def test_an_empty_system_has_nothing_to_review(self):
        overview = ReconciliationService.overview()
        self.assertEqual(
            {key: overview[key] for key in overview if key != "recent_findings"},
            {
                "needs_review": 0, "needs_review_settled": 0, "needs_review_unsettled": 0, "needs_review_advance": 0,
                "needs_review_final": 0, "verification_failed": 0, "last_checked_at": None,
            },
        )
        self.assertEqual(overview["recent_findings"], [])

    def test_the_counts_are_split_by_whether_money_was_received_and_by_phase(self):
        # A: a settled advance with a duplicate capture (flagged, money received).
        a = self._accepted_booking()
        a_order = self.create_order(a, ADVANCE)
        self.verify(a_order, self.checkout(a_order))
        self.webhook("payment.captured", a_order, self.checkout(a_order))
        # B: a final payment of the wrong amount (flagged, nothing received, verification failed).
        b = self.booking_delivered_final_due()
        b_order = self.create_order(b, FINAL)
        with self.assertRaises(ValidationError):
            self.verify(b_order, self.checkout(b_order, amount=100))
        # C: an advance with a forged signature (verification failed, not flagged).
        c = self._accepted_booking()
        c_order = self.create_order(c, ADVANCE)
        self.gateway.signature_valid = False
        with self.assertRaises(ValidationError):
            self.verify(c_order, self.checkout(c_order))
        self.gateway.signature_valid = True

        overview = ReconciliationService.overview()

        self.assertEqual(overview["needs_review"], 2)
        self.assertEqual(overview["needs_review_settled"], 1)
        self.assertEqual(overview["needs_review_unsettled"], 1)
        self.assertEqual(overview["needs_review_advance"], 1)
        self.assertEqual(overview["needs_review_final"], 1)
        self.assertEqual(overview["verification_failed"], 2)

    def test_last_checked_is_when_a_check_last_ran(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.verify(order, self.checkout(order))
        self.assertIsNone(ReconciliationService.overview()["last_checked_at"])

        ReconciliationService.reconcile(self.payment_of(booking, ADVANCE))

        checked = PaymentEvent.objects.filter(event_type=EV.RECONCILIATION_OK).latest("created_at")
        self.assertEqual(ReconciliationService.overview()["last_checked_at"], checked.created_at)

    def test_recent_findings_are_the_ten_newest_first(self):
        booking = self._accepted_booking()
        payment = Payment.objects.create(
            booking=booking, customer=self.customer, phase=ADVANCE, amount=500, currency="INR"
        )
        for number in range(12):
            PaymentEvent.objects.create(
                payment=payment, event_type=EV.RECONCILIATION_MISMATCH, description=f"finding {number}"
            )

        recent = ReconciliationService.overview()["recent_findings"]

        self.assertEqual(len(recent), 10)
        self.assertEqual([e.description for e in recent], [f"finding {n}" for n in range(11, 1, -1)])


class ReconcileCommandTests(Part7Mixin, TestCase):
    def _run(self, *args):
        out = StringIO()
        call_command("reconcile_payments", "--older-than-minutes=0", *args, stdout=out)
        return out.getvalue()

    def _age(self, payment):
        Payment.objects.filter(pk=payment.pk).update(updated_at=timezone.now() - timedelta(hours=2))

    def test_it_flags_a_capture_the_app_never_heard_about_and_changes_no_status(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)
        self._age(self.payment_of(booking, ADVANCE))

        output = self._run()

        self.assertIn("1 marked for review", output)
        self.assertIn("razorpay_captured_internal_pending x1", output)
        payment = self.payment_of(booking, ADVANCE)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.status, Payment.Status.ORDER_CREATED, "recorded, never corrected")
        self.assertEqual(payment.amount, 500)

    def test_it_writes_one_ledger_entry_per_run_and_none_per_clean_payment(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)  # nothing has happened at Razorpay: in agreement
        self._age(self.payment_of(booking, ADVANCE))
        before = PaymentEvent.objects.count()

        output = self._run()

        self.assertIn("1 in agreement", output)
        self.assertEqual(PaymentEvent.objects.count(), before + 1)
        run = PaymentEvent.objects.latest("id")
        self.assertEqual(run.event_type, EV.RECONCILIATION_OK)
        self.assertIsNone(run.payment_id)
        self.assertEqual(run.metadata["checked"], 1)
        self.assertEqual(run.metadata["counts"]["match"], 1)

    def test_a_payment_someone_is_still_paying_is_left_alone(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)  # just now
        out = StringIO()
        call_command("reconcile_payments", stdout=out)  # the default: untouched for 30 minutes
        self.assertIn("Checked 0 payment(s)", out.getvalue())
        self.gateway.client.order.fetch.assert_not_called()

    def test_a_payment_already_waiting_for_review_is_not_checked_again(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order, amount=1)
        self.refresh(booking)  # flags the wrong-amount payment
        self._age(self.payment_of(booking, ADVANCE))
        self.gateway.client.order.fetch.reset_mock()

        self.assertIn("Checked 0 payment(s)", self._run())
        self.gateway.client.order.fetch.assert_not_called()

    def test_it_finishes_a_project_whose_payment_settled_before_the_process_died(self):
        booking = self.booking_delivered_final_due()
        order = self.create_order(booking, FINAL)
        with patch("apps.payments.services.PaymentFinalizationService.after_payment_change"):
            self.verify(order, self.checkout(order))
        self.assertEqual(self.fresh(booking).status.code, "delivered")

        output = self._run()

        self.assertIn("Completed 1 delivered, fully paid project(s) that were waiting.", output)
        self.assertEqual(self.fresh(booking).status.code, "completed")
        self.assertEqual(PaymentEvent.objects.latest("id").metadata["completed"], 1)
        self.assertNotIn("Completed 1 delivered", self._run(), "a second run has nothing left to finish")

    def test_it_is_safe_to_run_over_and_over(self):
        booking = self._accepted_booking()
        order = self.create_order(booking, ADVANCE)
        self.checkout(order)
        self._age(self.payment_of(booking, ADVANCE))
        self._run()
        snapshot = list(Payment.objects.values_list("id", "status", "amount", "needs_review"))

        for _ in range(3):
            self._run()

        self.assertEqual(list(Payment.objects.values_list("id", "status", "amount", "needs_review")), snapshot)

    def test_with_the_gateway_switched_off_it_stops_with_a_clear_error(self):
        booking = self._accepted_booking()
        self.create_order(booking, ADVANCE)
        self._age(self.payment_of(booking, ADVANCE))
        with self.gateway_switched_off(), self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("Cannot reconcile", str(ctx.exception))
