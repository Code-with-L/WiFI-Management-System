"""Invoicing for counter sales alongside the automated M-Pesa packages.

Money rules that the rest of the app depends on:

* nothing that has been issued or paid is ever deleted. Drafts are disposable;
  anything else is voided with a reason, which keeps the ledger honest;
* InvoiceItem keeps its own copy of the description and unit price, so editing a
  Product tomorrow cannot rewrite an invoice printed today.
"""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone

from core.models import TimeStampedModel

from .money import ZERO, money


class Product(TimeStampedModel):
    """Something sold over the counter: a router, a cable, printed vouchers.

    Packages are deliberately *not* Products. A package is sold through M-Pesa by
    the payment flow and appears on an auto-generated invoice; a Product is
    anything a cashier rings up by hand. Mixing them would mean a price edit on a
    Product could silently change what a package costs.
    """

    name = models.CharField(max_length=120)
    sku = models.CharField(
        max_length=60,
        blank=True,
        default="",
        help_text="Optional stock code. Not unique, so the same code may be reused.",
    )
    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="Price in Kenyan shillings (KES).",
    )
    is_active = models.BooleanField(
        default=True,
        help_text=(
            "Inactive products are hidden from the invoice form. Products that "
            "appear on an invoice are never deleted, only deactivated."
        ),
    )
    track_stock = models.BooleanField(
        default=False,
        help_text="Count stock and refuse to sell more than is on hand.",
    )
    stock_qty = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Units on hand. Only meaningful when stock is tracked.",
    )

    class Meta:
        ordering = ["name"]
        indexes = [
            models.Index(fields=["is_active"], name="billing_product_active_idx"),
        ]

    def __str__(self):
        return self.name

    @property
    def in_stock(self) -> int | None:
        """Units available, or None when stock is not tracked."""
        return self.stock_qty if self.track_stock else None

    @property
    def can_supply(self, quantity: int) -> bool:
        if not self.track_stock:
            return True
        return (self.stock_qty or 0) >= quantity


class BillCounter(models.Model):
    """One row per year, locked to hand out invoice numbers."""

    key = models.CharField(max_length=32, unique=True)
    value = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name_plural = "bill counters"

    def __str__(self):
        return f"{self.key}={self.value}"


class Invoice(TimeStampedModel):
    """A bill for goods or services.

    Lifecycle: draft -> issued -> paid. `void` is reachable from issued or paid
    and is final. Only drafts can be deleted.

    `subtotal` and `total` are stored rather than computed on read so reports can
    aggregate them in the database; services.recalculate_totals() is the single
    place that writes them, and Invoice.computed_total() recomputes independently
    so a test can prove the stored value matches the lines.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ISSUED = "issued", "Issued"
        PAID = "paid", "Paid"
        VOID = "void", "Void"

    class PaymentMethod(models.TextChoices):
        CASH = "cash", "Cash"
        MPESA = "mpesa", "M-Pesa"
        OTHER = "other", "Other"

    number = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        help_text="Sequential, e.g. INV-2026-000123. Assigned when the invoice is created.",
    )

    customer = models.ForeignKey(
        "customers.Customer",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="invoices",
        help_text="Optional. Counter walk-ins have no customer record.",
    )
    customer_name = models.CharField(
        max_length=120, blank=True, default="",
        help_text="Snapshot of who the invoice is for, free text.")
    customer_phone = models.CharField(
        max_length=20, blank=True, default="",
        help_text="Contact number, free text. Not normalized: this may be a landline.")

    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    payment_method = models.CharField(
        max_length=10, choices=PaymentMethod.choices, default=PaymentMethod.CASH)

    mpesa_receipt = models.CharField(
        max_length=64, blank=True, default="",
        help_text="M-Pesa confirmation code, when the sale was paid by M-Pesa.")

    notes = models.TextField(blank=True, default="")

    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="invoices_created",
        help_text="Who raised it. Null for invoices created by the payment flow.")
    issued_at = models.DateTimeField(null=True, blank=True, db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    void_reason = models.TextField(blank=True, default="")
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="invoices_voided")
    voided_at = models.DateTimeField(null=True, blank=True)

    source_payment = models.OneToOneField(
        "payments.Payment", null=True, blank=True,
        on_delete=models.PROTECT, related_name="invoice",
        help_text="The M-Pesa payment this invoice bills. One invoice per payment.")

    stock_applied = models.BooleanField(
        default=False,
        help_text="True once issuing has decremented stock. Cleared when voiding restores it.")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "-created_at"], name="billing_inv_status_idx"),
            models.Index(fields=["-issued_at"], name="billing_inv_issued_idx"),
            # Reports group by this without touching the rows.
            models.Index(fields=["payment_method"], name="billing_inv_method_idx"),
        ]

    def __str__(self):
        return self.number

    @property
    def is_editable(self) -> bool:
        return self.status == self.Status.DRAFT

    @property
    def can_be_voided(self) -> bool:
        return self.status in {self.Status.ISSUED, self.Status.PAID}

    @property
    def is_sale(self) -> bool:
        """Counted as revenue: issued or paid, i.e. not a draft and not void."""
        return self.status in {self.Status.ISSUED, self.Status.PAID}

    def computed_total(self) -> Decimal:
        """Recompute from the lines, independently of the stored total."""
        return money(sum((item.line_total for item in self.items.all()), ZERO))

    @property
    def source(self) -> str:
        """'mpesa' for an auto-generated package receipt, else 'counter'."""
        return "mpesa" if self.source_payment_id else "counter"


class InvoiceItem(TimeStampedModel):
    """One line on an invoice.

    `description` and `unit_price` are snapshots taken from the product (or the
    package) when the invoice is issued. They are never read from the product
    again, so a later price change cannot alter an issued document.
    """

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        Product, null=True, blank=True, on_delete=models.PROTECT, related_name="invoice_items",
        help_text="Null for free-text lines and for M-Pesa package receipts.")
    package = models.ForeignKey(
        "packages.Package", null=True, blank=True, on_delete=models.PROTECT,
        related_name="invoice_items",
        help_text="Set for the M-Pesa package line. Null for counter sales.")
    description = models.CharField(
        max_length=200,
        help_text="Snapshot of what was sold, as printed.")
    qty = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        # A negative price is never legitimate: it produced an invoice that
        # either totalled below zero and netted off reported revenue, or paid
        # money back. Enforced here, on the form, in set_lines() and by a
        # database CHECK constraint.
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    line_total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(unit_price__gte=Decimal("0.00")),
                name="billing_item_unit_price_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(line_total__gte=Decimal("0.00")),
                name="billing_item_line_total_non_negative",
            ),
        ]
        indexes = [
            models.Index(fields=["invoice"], name="billing_item_invoice_idx"),
            models.Index(fields=["product"], name="billing_item_product_idx"),
        ]

    def __str__(self):
        return f"{self.qty} x {self.description}"

    def save(self, *args, **kwargs):
        from .money import line_total

        # Always derive the total from qty x price so the stored value cannot
        # drift from the two fields it is supposed to multiply.
        self.line_total = line_total(self.qty, self.unit_price)
        super().save(*args, **kwargs)


class PrintLog(TimeStampedModel):
    """Every time an invoice or receipt is printed.

    A duplicate is a reprint of an already-settled document, which is the event
    an auditor cares about: it is how a receipt gets presented twice.
    """

    class Layout(models.TextChoices):
        A4 = "a4", "A4 invoice"
        THERMAL = "thermal", "80mm receipt"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="prints")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="invoice_prints")
    printed_at = models.DateTimeField(default=timezone.now, db_index=True)
    layout = models.CharField(max_length=10, choices=Layout.choices, default=Layout.A4)
    is_duplicate = models.BooleanField(
        default=False,
        help_text="True when this was a reprint of an issued or paid document.")

    class Meta:
        ordering = ["-printed_at"]
        verbose_name_plural = "print logs"
        indexes = [
            models.Index(fields=["invoice", "-printed_at"], name="billing_print_inv_idx"),
        ]

    def __str__(self):
        kind = "duplicate" if self.is_duplicate else "original"
        return f"{self.invoice_id} {kind} {self.layout}"


class AuditLog(models.Model):
    """Who did what, and what changed. Never edited, never deleted."""

    class Action(models.TextChoices):
        INVOICE_CREATE = "invoice_create", "Invoice created"
        INVOICE_ISSUE = "invoice_issue", "Invoice issued"
        INVOICE_PRICE_OVERRIDE = "invoice_price_override", "Invoice line price overridden"
        INVOICE_PAY = "invoice_pay", "Invoice marked paid"
        INVOICE_VOID = "invoice_void", "Invoice voided"
        INVOICE_REPRINT = "invoice_reprint", "Invoice reprinted"
        PRODUCT_CREATE = "product_create", "Product created"
        PRODUCT_UPDATE = "product_update", "Product updated"
        PRODUCT_DEACTIVATE = "product_deactivate", "Product deactivated"
        STOCK_ADJUST = "stock_adjust", "Stock adjusted"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="billing_audit_entries")
    action = models.CharField(max_length=32, choices=Action.choices, db_index=True)
    object_type = models.CharField(
        max_length=32, blank=True, default="",
        help_text="Model name of what was acted on, e.g. 'invoice'.")
    object_id = models.CharField(max_length=32, blank=True, default="")
    object_repr = models.CharField(max_length=200, blank=True, default="")
    message = models.CharField(max_length=255, blank=True, default="")
    changes = models.JSONField(
        default=dict, blank=True,
        help_text="Field changes as {field: {'from': old, 'to': new}}.")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name_plural = "audit logs"
        indexes = [
            models.Index(fields=["object_type", "object_id"], name="billing_audit_obj_idx"),
        ]

    def __str__(self):
        return f"{self.get_action_display()} {self.object_repr}".strip()