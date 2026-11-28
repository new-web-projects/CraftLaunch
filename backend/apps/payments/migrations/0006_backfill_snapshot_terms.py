# File Path: backend/apps/payments/migrations/0006_backfill_snapshot_terms.py
"""
Part 7, step 2 of 3: give every snapshot written before Part 7 the same
frozen terms a new one gets — the advance/final split of its own agreed
price at the original 50/50, and the package its booking points at.

The split is computed here, inline, rather than imported from
apps.payments.money: a migration must keep working exactly as written
even if application code later changes. Same rule as money.py's
split_advance_and_final — round the advance half-up to the paisa, derive
the final by subtraction — so a backfilled row is indistinguishable from
one created today. The agreed price itself is never touched.

Not reversible in any useful sense (the columns are dropped by 0005's
reverse), so the reverse is a no-op.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.db import migrations

_CENT = Decimal("0.01")


def backfill_terms(apps, schema_editor):
    Snapshot = apps.get_model("payments", "ProjectPriceSnapshot")
    for snapshot in Snapshot.objects.filter(advance_amount__isnull=True).select_related("booking__package"):
        price = Decimal(snapshot.agreed_price)
        advance = (price * Decimal(snapshot.advance_percent) / Decimal("100")).quantize(_CENT, rounding=ROUND_HALF_UP)
        final = (price - advance).quantize(_CENT, rounding=ROUND_HALF_UP)
        package = snapshot.booking.package
        Snapshot.objects.filter(pk=snapshot.pk).update(
            advance_amount=advance,
            final_amount=final,
            package_id=package.pk if package else None,
            package_name=(package.name if package else "")[:200],
        )


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0005_snapshot_terms_and_ledger_events"),
    ]

    operations = [
        migrations.RunPython(backfill_terms, migrations.RunPython.noop),
    ]
