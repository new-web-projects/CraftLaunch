# File Path: backend/apps/payments/migrations/0005_snapshot_terms_and_ledger_events.py
"""
Part 7, step 1 of 3 for the price snapshot: add the frozen terms
(advance percent, advance and final amounts, the package it came from)
as nullable columns so the table can be altered while it holds rows.
0006 fills them in for every existing snapshot; 0007 makes the amounts
mandatory and adds the constraints that tie them together.

Also widens PaymentEvent.event_type's choices with the rest of the
payment-event ledger vocabulary. Choices are validation-only — no
column changes — so this does not touch existing rows.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0001_initial"),
        ("payments", "0004_one_active_order_per_payment"),
    ]

    operations = [
        migrations.AddField(
            model_name="projectpricesnapshot",
            name="advance_percent",
            field=models.PositiveSmallIntegerField(default=50),
        ),
        migrations.AddField(
            model_name="projectpricesnapshot",
            name="advance_amount",
            field=models.DecimalField(decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="projectpricesnapshot",
            name="final_amount",
            field=models.DecimalField(decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="projectpricesnapshot",
            name="package",
            field=models.ForeignKey(
                blank=True,
                help_text="The package the price was taken from, when it was taken.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="catalog.package",
            ),
        ),
        migrations.AddField(
            model_name="projectpricesnapshot",
            name="package_name",
            field=models.CharField(blank=True, default="", max_length=200),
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
                    ("PAYMENT_ATTEMPTED", "Payment attempted"),
                    ("PAYMENT_AUTHORIZED", "Payment authorized"),
                    ("SIGNATURE_VERIFIED", "Payment signature verified"),
                    ("SIGNATURE_FAILED", "Payment signature failed"),
                    ("WEBHOOK_DUPLICATE", "Duplicate webhook ignored"),
                    ("AMOUNT_MISMATCH", "Amount mismatch"),
                    ("CURRENCY_MISMATCH", "Currency mismatch"),
                    ("FINAL_PAYMENT_ELIGIBLE", "Final payment became eligible"),
                    ("PROJECT_PAYMENT_COMPLETED", "Project payments completed"),
                ],
                max_length=30,
            ),
        ),
    ]
