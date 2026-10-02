from django.core.validators import MinValueValidator
from django.db import models

from core.models import TimeStampedModel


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

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # Covers the dashboard revenue queries (status + created_at range).
            models.Index(fields=["status", "-created_at"], name="payment_status_created_idx"),
            models.Index(fields=["-created_at"], name="payment_created_idx"),
            models.Index(fields=["customer", "-created_at"], name="payment_cust_created_idx"),
        ]

    def __str__(self):
        return f"{self.phone} - {self.amount} KES ({self.get_status_display()})"

    @property
    def is_successful(self):
        return self.status == self.Status.SUCCESS