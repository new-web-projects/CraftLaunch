# File Path: backend/apps/payments/migrations/0004_one_active_order_per_payment.py
"""
At most one live (CREATED / ATTEMPTED) PaymentOrder per Payment, as a
partial unique constraint — the database-level backstop for "prevent
duplicate active orders". 0003 has already retired any pre-existing
duplicates, so this can be created on a populated table.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0003_retire_duplicate_active_orders"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="paymentorder",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ["CREATED", "ATTEMPTED"])),
                fields=("payment",),
                name="unique_active_order_per_payment",
            ),
        ),
    ]