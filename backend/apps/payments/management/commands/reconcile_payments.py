# File Path: backend/apps/payments/management/commands/reconcile_payments.py
"""
Checks payments that may have gone out of step with Razorpay — an
order the customer paid whose webhook never arrived, a checkout that
succeeded while the browser lost the connection — by running the same
ReconciliationService an admin can run for one payment from the admin
panel, over every payment that has been waiting a while.

Meant for a scheduler (cron, a platform's scheduled job), e.g. every 15
minutes:

    python manage.py reconcile_payments

It only *records*: a payment whose state disagrees with Razorpay gets a
RECONCILIATION_MISMATCH event and the manual-review marker
(Payment.needs_review), and an admin decides what to do. It never
changes a status or an amount. Payments already marked for review are
skipped (their mismatch is already waiting for a human), and a clean
check logs nothing per payment, so a frequent schedule doesn't flood the
audit trail with "all fine" rows — one ledger entry per *run* records that
the check happened (it is what the admin panel shows as "last checked").

Before it checks anything it also finishes what a crash can leave
half-done: a delivered project whose final payment is settled and whose
balance is nil but that never reached COMPLETED. That step needs no
gateway and goes through the same ProjectCompletionService as every other
trigger, so it can run any number of times.
"""

from collections import Counter
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.payments.models import Payment, PaymentEvent
from apps.payments.services import PaymentEventService, PaymentFinalizationService, ReconciliationService

# Statuses where money may have moved without this app hearing about it:
# an attempt still open, or one recorded as failed that Razorpay may have
# since completed.
CHECKED_STATUSES = (
    Payment.Status.ORDER_CREATED,
    Payment.Status.PENDING,
    Payment.Status.AUTHORIZED,
    Payment.Status.FAILED,
    Payment.Status.VERIFICATION_FAILED,
)


class Command(BaseCommand):
    help = "Check in-flight payments against Razorpay and mark any that disagree for manual review."

    def add_arguments(self, parser):
        parser.add_argument(
            "--older-than-minutes", type=int, default=30,
            help="Only payments untouched for this long (a customer mid-checkout isn't a mismatch). Default 30.",
        )
        parser.add_argument(
            "--newer-than-days", type=int, default=7,
            help="Ignore payments older than this — whatever is going to arrive has. Default 7.",
        )
        parser.add_argument("--limit", type=int, default=100, help="Most payments to check in one run. Default 100.")

    def _finish_completions(self) -> int:
        """Completes delivered, fully paid projects that the payment-time
        trigger never got to. Returns how many were completed."""
        completed = 0
        stuck = Payment.objects.filter(
            phase=Payment.Phase.FINAL_PAYMENT,
            status__in=Payment.SETTLED_STATUSES,
            booking__status__code="delivered",
        ).select_related("booking")
        for payment in stuck:
            PaymentFinalizationService.after_payment_change(payment.id)
            payment.booking.refresh_from_db()
            if payment.booking.status.code == "completed":
                completed += 1
        return completed

    def handle(self, *args, **options):
        now = timezone.now()
        completed = self._finish_completions()
        candidates = list(
            Payment.objects.filter(
                status__in=CHECKED_STATUSES,
                needs_review=False,
                updated_at__lt=now - timedelta(minutes=options["older_than_minutes"]),
                updated_at__gte=now - timedelta(days=options["newer_than_days"]),
            )
            .order_by("updated_at")[: options["limit"]]
        )

        counts = {"match": 0, "mismatch": 0, "fetch_failed": 0, "no_order": 0}
        findings: Counter = Counter()
        for payment in candidates:
            try:
                result = ReconciliationService.reconcile(payment, log_match=False)
            except ValidationError as exc:
                # The gateway is switched off or unconfigured: every
                # remaining payment would fail the same way.
                raise CommandError(f"Cannot reconcile: {'; '.join(exc.messages)}")
            counts[result["status"]] += 1
            findings.update(finding["code"] for finding in result.get("findings", []))
            if result["status"] == "mismatch":
                self.stdout.write(self.style.WARNING(f"Payment {payment.id}: marked for manual review."))

        self.stdout.write(
            f"Checked {len(candidates)} payment(s): {counts['match']} in agreement, {counts['mismatch']} marked for "
            f"review, {counts['fetch_failed']} could not be checked, {counts['no_order']} with no order."
        )
        if findings:
            self.stdout.write("Findings: " + ", ".join(f"{code} x{n}" for code, n in sorted(findings.items())) + ".")
        if completed:
            self.stdout.write(f"Completed {completed} delivered, fully paid project(s) that were waiting.")

        # One entry per run, not per payment: it says the check happened
        # (the admin panel's "last checked"), and what it found.
        PaymentEventService.log(
            event_type=PaymentEvent.EventType.RECONCILIATION_OK,
            description=(
                f"Scheduled reconciliation checked {len(candidates)} payment(s): {counts['mismatch']} marked for review."
            ),
            metadata={"checked": len(candidates), "counts": counts, "findings": dict(findings), "completed": completed},
        )
