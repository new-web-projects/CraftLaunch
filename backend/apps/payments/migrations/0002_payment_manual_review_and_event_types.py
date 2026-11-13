# File Path: backend/apps/payments/migrations/0002_payment_manual_review_and_event_types.py
"""
Schema half of the Part 6 re-audit's payment hardening:

* Payment.needs_review / review_reason — the manual-review marker the
  reconciliation foundation sets when the books and Razorpay disagree
  (see models.Payment.needs_review).
* Two new PaymentEvent types: REFUND_FAILED (Razorpay's refund.failed
  webhook) and REVIEW_RESOLVED (an admin closing out a flagged payment).
* "Amount is positive" CHECK constraints on Payment, PaymentOrder and
  ProjectPriceSnapshot — the database backstop behind the service-level
  amount validation. Existing rows can't violate them: Razorpay refuses
  a zero-amount order, so no such row was ever creatable through the
  payment flow.

The one-active-order unique constraint is deliberately NOT here: adding
it needs a data clean-up first, and mixing a data update with a schema
change in one PostgreSQL migration can fail with "cannot ALTER TABLE
because it has pending trigger events". It follows in 0003 (data) and
0004 (constraint).
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="needs_review",
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name="payment",
            name="review_reason",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AlterField(
            model_name="paymentevent",
            name="event_type",
            field=models.CharField(
                choices=[
                    ("ORDER_CREATED", "Payment order created"),
                    ("VERIFICATION_ATTEMPTED", "Payment verification attempted"),
                    ("VERIFIED", "Payment verified"),
                    ("VERIFICATION_FAILED", "Payment verification failed"),
                    ("CAPTURED", "Payment captured"),
                    ("FAILED", "Payment failed"),
                    ("WEBHOOK_RECEIVED", "Webhook received"),
                    ("WEBHOOK_VERIFICATION_FAILED", "Webhook verification failed"),
                    ("REFUND_INITIATED", "Refund initiated"),
                    ("REFUND_PROCESSED", "Refund processed"),
                    ("REFUND_FAILED", "Refund failed"),
                    ("RECONCILIATION_MISMATCH", "Reconciliation mismatch"),
                    ("RECONCILIATION_OK", "Reconciliation confirmed"),
                    ("REVIEW_RESOLVED", "Manual review completed"),
                ],
                max_length=30,
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(condition=models.Q(("amount__gt", 0)), name="payment_amount_positive"),
        ),
        migrations.AddConstraint(
            model_name="paymentorder",
            constraint=models.CheckConstraint(
                condition=models.Q(("amount__gt", 0), ("amount_paise__gt", 0)),
                name="payment_order_amount_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="projectpricesnapshot",
            constraint=models.CheckConstraint(
                condition=models.Q(("agreed_price__gt", 0)), name="snapshot_price_positive"
            ),
        ),
    ]