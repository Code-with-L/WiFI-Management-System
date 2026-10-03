import django.db.models.deletion
from django.db import migrations, models

import payments.models

TOKEN_HELP_TEXT = (
    "Secret handed to the customer at payment time. The public status "
    "endpoint requires it, so voucher codes cannot be harvested by "
    "guessing payment IDs."
)


def populate_public_tokens(apps, schema_editor):
    """Give every pre-existing payment its own status token.

    A callable field default is not applied to rows that already exist, so
    adding the column and populating it have to be separate steps. Without this
    every old row would share the same value and trip the unique constraint.
    """
    Payment = apps.get_model("payments", "Payment")
    for payment in Payment.objects.filter(public_token__isnull=True).iterator():
        payment.public_token = payments.models.generate_public_token()
        payment.save(update_fields=["public_token"])


def clear_public_tokens(apps, schema_editor):
    """Reversal is a no-op: dropping the column removes the tokens anyway."""


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0001_initial"),
        ("vouchers", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="merchant_request_id",
            field=models.CharField(
                blank=True,
                help_text="MerchantRequestID returned when the STK push was accepted.",
                max_length=50,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="payment",
            name="result_code",
            field=models.IntegerField(
                blank=True,
                help_text="M-Pesa ResultCode. 0 = success, 1032 = user cancelled.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="payment",
            name="result_desc",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AddField(
            model_name="payment",
            name="needs_manual_review",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Set when we could not fully verify the payment, e.g. an amount "
                    "mismatch or a duplicate receipt. Alert on these."
                ),
            ),
        ),
        migrations.AddField(
            model_name="payment",
            name="voucher",
            field=models.OneToOneField(
                blank=True,
                help_text="Voucher issued once this payment succeeded.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="payment",
                to="vouchers.voucher",
            ),
        ),
        # Step 1: add the column as nullable so existing rows are untouched.
        migrations.AddField(
            model_name="payment",
            name="public_token",
            field=models.CharField(
                editable=False, max_length=64, null=True, unique=True
            ),
        ),
        # Step 2: backfill it.
        migrations.RunPython(populate_public_tokens, clear_public_tokens),
        # Step 3: tighten it to the final definition.
        migrations.AlterField(
            model_name="payment",
            name="public_token",
            field=models.CharField(
                default=payments.models.generate_public_token,
                editable=False,
                help_text=TOKEN_HELP_TEXT,
                max_length=64,
                unique=True,
            ),
        ),
        migrations.AddIndex(
            model_name="payment",
            index=models.Index(
                fields=["needs_manual_review"], name="payment_review_idx"
            ),
        ),
    ]