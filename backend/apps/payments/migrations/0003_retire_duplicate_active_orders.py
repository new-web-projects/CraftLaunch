# File Path: backend/apps/payments/migrations/0003_retire_duplicate_active_orders.py
"""
Data step before the one-active-order constraint (0004).

PaymentOrderService.create_order already retires every earlier live
order when it creates a new one, so a database that has only ever been
written through the service has at most one live (CREATED / ATTEMPTED)
order per Payment and this migration changes nothing. It exists for the
case where that wasn't true — rows from before the retire-on-retry fix,
or written by hand — because the unique constraint can't be created
while duplicates exist.

For each Payment with several live orders, the newest (by created_at,
then id) stays live — it is the one the customer was last sent to — and
the rest are marked CANCELLED, exactly what create_order would have
done. A cancelled order can still be paid from a checkout window left
open and is still found by its Razorpay id, so no payment is lost
track of; only our own "which order is current" bookkeeping changes.

Not reversible in a meaningful way (which orders were live isn't
recorded), so reversing is a no-op.
"""

from django.db import migrations
from django.db.models import Count

LIVE = ("CREATED", "ATTEMPTED")


def retire_duplicate_active_orders(apps, schema_editor):
    PaymentOrder = apps.get_model("payments", "PaymentOrder")

    crowded = (
        PaymentOrder.objects.filter(status__in=LIVE)
        .values("payment_id")
        .annotate(live=Count("id"))
        .filter(live__gt=1)
        .values_list("payment_id", flat=True)
    )
    for payment_id in list(crowded):
        live_orders = list(
            PaymentOrder.objects.filter(payment_id=payment_id, status__in=LIVE).order_by("-created_at", "-id")
        )
        keep, *superseded = live_orders
        PaymentOrder.objects.filter(pk__in=[o.pk for o in superseded]).update(status="CANCELLED")


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0002_payment_manual_review_and_event_types"),
    ]

    operations = [
        migrations.RunPython(retire_duplicate_active_orders, migrations.RunPython.noop),
    ]