import secrets

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from core.models import TimeStampedModel


def generate_public_token():
    """Return the secret a customer must present to read their payment status.

    Payment IDs are sequential, so an unauthenticated status endpoint keyed on
    the ID alone would let anyone walk `1, 2, 3...` and harvest every paid
    voucher code. This token is returned once, at payment time.
    """
    return secrets.token_urlsafe(32)


class Payment(TimeStampedModel):
    """One M-Pesa checkout attempt.

    Rows are written by the payment integration and are therefore treated as an
    audit log: they are never edited or deleted by hand (see PaymentAdmin).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    customer = models.ForeignKey(
        "customers.Customer",
        on_delete=models.PROTECT,
        related_name="payments",
    )
    package = models.ForeignKey(
        "packages.Package",
        on_delete=models.PROTECT,
        related_name="payments",
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="Amount charged in Kenyan shillings (KES).",
    )
    phone = models.CharField(
        max_length=20,
        db_index=True,
        help_text="MSISDN the STK push was sent to, in 2547XXXXXXXX form.",
    )
    checkout_request_id = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text="Our checkout request ID, also returned in the callback.",
    )
    mpesa_receipt = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text="M-Pesa receipt number, unique per successful payment.",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
    )
    raw_callback = models.JSONField(
        null=True,
        blank=True,
        help_text="Verbatim callback payload, kept for reconciliation.",
    )
    failure_reason = models.CharField(max_length=255, blank=True, default="")

    # --- M-Pesa / Daraja fields -----------------------------------------
    merchant_request_id = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        help_text="MerchantRequestID returned when the STK push was accepted.",
    )
    result_code = models.IntegerField(
        null=True,
        blank=True,
        help_text="M-Pesa ResultCode. 0 = success, 1032 = user cancelled.",
    )
    result_desc = models.CharField(max_length=255, null=True, blank=True)
    needs_manual_review = models.BooleanField(
        default=False,
        help_text=(
            "Set when we could not fully verify the payment, e.g. an amount "
            "mismatch or a duplicate receipt. Alert on these."
        ),
    )
    alerted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When an operator was notified about needs_manual_review. Null means "
            "nobody has been told yet, which is what the alert job looks for."
        ),
    )
    resolved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When staff marked this payment as reviewed.",
    )
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_payments",
        help_text="Staff member who resolved the manual review.",
    )
    resolution_note = models.TextField(
        blank=True,
        default="",
        help_text="Why the manual review was resolved. Required when resolving.",
    )
    voucher = models.OneToOneField(
        "vouchers.Voucher",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payment",
        help_text="Voucher issued once this payment succeeded.",
    )
    public_token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_public_token,
        editable=False,
        help_text=(
            "Secret handed to the customer at payment time. The public status "
            "endpoint requires it, so voucher codes cannot be harvested by "
            "guessing payment IDs."
        ),
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # Covers the dashboard revenue queries (status + created_at range).
            models.Index(fields=["status", "-created_at"], name="payment_status_created_idx"),
            models.Index(fields=["-created_at"], name="payment_created_idx"),
            models.Index(fields=["customer", "-created_at"], name="payment_cust_created_idx"),
            # Drives the "needs attention" queue in the admin.
            models.Index(fields=["needs_manual_review"], name="payment_review_idx"),
        ]

    def __str__(self):
        return f"{self.phone} - {self.amount} KES ({self.get_status_display()})"

    @property
    def is_successful(self):
        return self.status == self.Status.SUCCESS