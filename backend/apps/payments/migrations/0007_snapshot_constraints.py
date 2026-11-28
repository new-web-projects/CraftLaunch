# File Path: backend/apps/payments/migrations/0007_snapshot_constraints.py
"""
Part 7, step 3 of 3: now that every snapshot carries its terms, make the
two amounts mandatory and let the database enforce what the service
already guarantees — both halves are real payments, the split percentage
is sensible, and advance + final equals the agreed price (to within half
a paisa; see the model for why a tolerance).
"""

from decimal import Decimal

import django.db.models.expressions
import django.db.models.functions.math
import django.db.models.lookups
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0006_backfill_snapshot_terms"),
    ]

    operations = [
        migrations.AlterField(
            model_name="projectpricesnapshot",
            name="advance_amount",
            field=models.DecimalField(decimal_places=2, max_digits=10),
        ),
        migrations.AlterField(
            model_name="projectpricesnapshot",
            name="final_amount",
            field=models.DecimalField(decimal_places=2, max_digits=10),
        ),
        migrations.AddConstraint(
            model_name="projectpricesnapshot",
            constraint=models.CheckConstraint(
                condition=models.Q(("advance_amount__gt", 0), ("final_amount__gt", 0)),
                name="snapshot_parts_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="projectpricesnapshot",
            constraint=models.CheckConstraint(
                condition=models.Q(("advance_percent__gte", 1), ("advance_percent__lte", 99)),
                name="snapshot_split_percent_in_range",
            ),
        ),
        migrations.AddConstraint(
            model_name="projectpricesnapshot",
            constraint=models.CheckConstraint(
                condition=django.db.models.lookups.LessThan(
                    django.db.models.functions.math.Abs(
                        django.db.models.expressions.CombinedExpression(
                            django.db.models.expressions.CombinedExpression(
                                models.F("agreed_price"), "-", models.F("advance_amount")
                            ),
                            "-",
                            models.F("final_amount"),
                        )
                    ),
                    models.Value(Decimal("0.005"), output_field=models.DecimalField(decimal_places=3, max_digits=10)),
                ),
                name="snapshot_parts_add_up",
            ),
        ),
    ]
