# File Path: backend/apps/configuration/migrations/0004_single_pricing_currency.py
"""
One currency setting instead of two.

SiteConfiguration.currency ("General Settings → Currency") and
PaymentConfiguration.default_currency ("Payment Settings → Default
currency") could disagree, and only the second one was ever read: it is
what a project's price snapshot is created with and so what Razorpay is
asked to charge. The first drove nothing, but it let an admin believe
the site was priced in one currency while customers were billed in
another. It is removed; the payment currency is now the single source
of truth (services.get_pricing_currency), and it is restricted to the
currencies whose minor unit is 1/100 (models.SUPPORTED_CURRENCIES) so a
typo or a zero-decimal currency can no longer mis-scale a charge.

Existing rows: the surviving column is tidied (trimmed, upper-cased —
"inr " was accepted by the old free-text field and would have been
rejected by Razorpay) before the choices are attached. A value that
still isn't a supported currency afterwards is left exactly as it is
rather than silently swapped for another currency; the payment code
refuses to create new price snapshots from it until an admin picks a
supported one.

Reversing re-adds SiteConfiguration.currency with its old default
("INR"); the value an admin had typed there is not recoverable, which is
acceptable because nothing ever read it.
"""

from django.db import migrations, models


def normalise_default_currency(apps, schema_editor):
    PaymentConfiguration = apps.get_model("configuration", "PaymentConfiguration")
    for config in PaymentConfiguration.objects.all():
        cleaned = (config.default_currency or "").strip().upper()
        if cleaned and cleaned != config.default_currency:
            config.default_currency = cleaned
            config.save(update_fields=["default_currency"])


class Migration(migrations.Migration):

    dependencies = [
        ("configuration", "0003_seed_razorpay_from_env"),
    ]

    operations = [
        migrations.RunPython(normalise_default_currency, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="siteconfiguration",
            name="currency",
        ),
        migrations.AlterField(
            model_name="paymentconfiguration",
            name="default_currency",
            field=models.CharField(
                choices=[
                    ("INR", "INR"),
                    ("USD", "USD"),
                    ("EUR", "EUR"),
                    ("GBP", "GBP"),
                    ("AUD", "AUD"),
                    ("CAD", "CAD"),
                ],
                default="INR",
                max_length=3,
            ),
        ),
    ]