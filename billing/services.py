"""Invoice operations.

Every state change lives here rather than in a view, so the admin, the views and
the payment hook all obey the same rules: an issued invoice cannot be edited, a
paid one cannot be voided without a reason, and stock is decremented and
restored exactly once.

Money is never recomputed from a stale value: recalculate_totals() derives the
stored total from the lines, and issue() re-derives it after snapshotting.
"""

from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import numbers
from .models import AuditLog, Invoice, InvoiceItem, Product
from .money import ZERO, line_total, money


class BillingError(Exception):
    """Base class so callers can catch every billing refusal at once."""


class InvalidTransition(BillingError):
    """The requested change is not legal from the invoice's current status."""


class InsufficientStock(BillingError):
    """A tracked product does not have enough units to satisfy the invoice."""

    def __init__(self, shortages):
        self.shortages = shortages
        detail = ", ".join(f"{name} (need {need}, have {have})"
                           for name, need, have in shortages)
        super().__init__(f"not enough stock: {detail}")


# Fields whose change is worth an audit entry, and how to render both sides.
PRODUCT_TRACKED_FIELDS = {
    "name": str,
    "sku": str,
    "unit_price": str,
    "is_active": lambda v: "active" if v else "inactive",
    "track_stock": lambda v: "tracked" if v else "not tracked",
    "stock_qty": lambda v: "untracked" if v is None else str(v),
}


# --------------------------------------------------------------------------- audit


def record_audit(action, *, actor=None, obj=None, message="", changes=None):
    """Write an audit entry. Deliberately has no update or delete path."""
    object_type = ""
    object_id = ""
    object_repr = ""
    if obj is not None:
        object_type = obj.__class__.__name__.lower()
        object_id = str(obj.pk or "")
        object_repr = str(obj)[:200]
    return AuditLog.objects.create(
        actor=actor if getattr(actor, "pk", None) else None,
        action=action,
        object_type=object_type,
        object_id=object_id,
        object_repr=object_repr,
        message=message[:255],
        changes=changes or {},
    )


def _product_changes(before, after):
    """{field: {'from': old, 'to': new}} for the fields that matter."""
    changes = {}
    for field, render in PRODUCT_TRACKED_FIELDS.items():
        old, new = before.get(field), after.get(field)
        if old != new:
            changes[field] = {"from": render(old), "to": render(new)}
    return changes


# --------------------------------------------------------------------------- totals


def recalculate_totals(invoice):
    """Rewrite subtotal/total from the current lines. The only writer."""
    items = list(invoice.items.all())
    invoice.subtotal = money(sum((item.line_total for item in items), ZERO))
    # Voucher-style top-ups are not modelled, so subtotal and total are equal by
    # design. They are stored separately so a future discount or tax line has a
    # place to live without changing this code.
    invoice.total = invoice.subtotal
    invoice.save(update_fields=["subtotal", "total", "updated_at"])
    return invoice


# --------------------------------------------------------------------------- lines


def set_lines(invoice, lines, *, actor=None):
    """Replace an invoice's lines. Each line is {product|package, description, qty, unit_price}."""
    if not invoice.is_editable:
        raise InvalidTransition(
            f"{invoice.number} is {invoice.get_status_display()} and can no longer be edited")
    if not lines:
        raise BillingError("an invoice needs at least one line")

    invoice.items.all().delete()
    for line in lines:
        product = line.get("product")
        package = line.get("package")
        unit_price = line.get("unit_price")
        if unit_price is None:
            if product is not None:
                unit_price = product.unit_price
            elif package is not None:
                unit_price = package.price
            else:
                raise BillingError("a line needs a price")
        description = line.get("description")
        if not description:
            description = str(product or package or "Item")
        qty = int(line.get("qty", 1))
        unit_price = Decimal(unit_price)
        # Guarded here as well as on the form and the model. `objects.create`
        # does not run field validators, so without this any non-form caller
        # (a management command, a Celery task, a future importer) could store a
        # negative quantity -- which credits stock on issue -- or a negative
        # price, which produces an invoice that pays out or nets off revenue.
        if qty < 1:
            raise BillingError(f"quantity must be at least 1, got {qty}")
        if unit_price < ZERO:
            raise BillingError(f"unit price cannot be negative, got {unit_price}")
        InvoiceItem.objects.create(
            invoice=invoice,
            product=product,
            package=package,
            description=description[:200],
            qty=qty,
            unit_price=unit_price,
        )
    recalculate_totals(invoice)
    record_audit(AuditLog.Action.INVOICE_CREATE, actor=actor, obj=invoice,
                 message=f"{len(lines)} line(s) set on {invoice.number}")
    return invoice


def _snapshot(items):
    """Freeze each line's own description and price, filling in any blanks.

    Issue does *not* re-read the product's price over a price that is already on
    the line. The customer was quoted the number on screen, so silently changing
    it at the moment of issue would be the worst possible time to do it. A line
    left blank (a free-text line, or one created by an import) picks up the
    product's current values here.

    What this guarantees is the property that matters: once issued, nothing about
    the product can change the invoice.
    """
    for item in items:
        source = item.package or item.product
        if not item.description and source is not None:
            item.description = str(source)
        # unit_price is NOT NULL, so there is never a blank price to fill: a line
        # either carries the price that was entered or the product's default.
        item.line_total = line_total(item.qty, item.unit_price)
        item.save(update_fields=["description", "unit_price", "line_total", "updated_at"])


# --------------------------------------------------------------------------- stock


def _stock_deltas(invoice):
    """Total quantity to move, per tracked product.

    Aggregated because an invoice may legitimately list the same product on more
    than one line. Summing per line was wrong in two ways: each row got its own
    Python copy of `stock_qty`, so two lines for one product both wrote the same
    decremented value and only one unit ever came off the shelf; and the check
    below tested the quantity line-by-line, so five single-unit lines passed
    against a stock of five.
    """
    deltas = {}
    rows = invoice.items.filter(product__isnull=False, product__track_stock=True)
    for product_id, qty in rows.values_list("product_id", "qty"):
        deltas[product_id] = deltas.get(product_id, 0) + qty
    return deltas


def _check_stock(invoice):
    deltas = _stock_deltas(invoice)
    if not deltas:
        return
    products = Product.objects.filter(pk__in=deltas).values_list("pk", "name", "stock_qty")
    levels = {}
    for product_id, name, stock_qty in products:
        levels[product_id] = (name, stock_qty or 0)
    shortages = [
        (levels.get(product_id, ("?", 0))[0], qty, levels.get(product_id, ("?", 0))[1])
        for product_id, qty in deltas.items()
        if levels.get(product_id, ("?", 0))[1] < qty
    ]
    if shortages:
        raise InsufficientStock(shortages)


def _apply_stock(invoice, *, actor=None):
    """Decrement tracked stock. Returns True if anything moved.

    Each product is moved with a single conditional UPDATE
    (`... WHERE stock_qty >= qty`) rather than a read-modify-write. Two reasons:
    the old version lost updates when two cashiers issued at the same moment
    (both read the same level, both wrote level-minus-one), and the guard in the
    WHERE clause means the database itself refuses to oversell even if two
    transactions somehow reach this point together.
    """
    deltas = _stock_deltas(invoice)
    if not deltas:
        return False

    for product_id, qty in deltas.items():
        updated = (
            Product.objects
            .filter(pk=product_id, stock_qty__gte=qty)
            .update(stock_qty=F("stock_qty") - qty, updated_at=timezone.now())
        )
        if not updated:
            # Someone else took the last unit between the check and here.
            product = Product.objects.get(pk=product_id)
            raise InsufficientStock([(product.name, qty, product.stock_qty or 0)])
        after = Product.objects.get(pk=product_id)
        record_audit(
            AuditLog.Action.STOCK_ADJUST, actor=actor, obj=after,
            message=f"{qty} issued on {invoice.number}",
            changes={"stock_qty": {"from": str((after.stock_qty or 0) + qty),
                                   "to": str(after.stock_qty)}})
    return True


def _restore_stock(invoice, *, actor=None):
    """Give the units back. Safe to call twice: stock_applied guards it."""
    if not invoice.stock_applied:
        return False

    deltas = _stock_deltas(invoice)
    for product_id, qty in deltas.items():
        Product.objects.filter(pk=product_id).update(
            stock_qty=F("stock_qty") + qty, updated_at=timezone.now())
        after = Product.objects.get(pk=product_id)
        record_audit(
            AuditLog.Action.STOCK_ADJUST, actor=actor, obj=after,
            message=f"{qty} restored by voiding {invoice.number}",
            changes={"stock_qty": {"from": str((after.stock_qty or 0) - qty),
                                   "to": str(after.stock_qty)}})
    invoice.stock_applied = False
    invoice.save(update_fields=["stock_applied", "updated_at"])
    return True


def _record_price_overrides(invoice, items, *, actor=None):
    """Log any line charged at something other than its list price.

    A cashier may hand a discount or a goodwill price, and nothing else in the
    ledger records that it happened: once issued, the line only shows what was
    charged, so the invoice cannot be told apart from one sold at full price.

    This exists because issuing deliberately keeps the price typed on the line
    rather than re-reading the product (see _snapshot), which is what makes a
    per-sale price possible in the first place.
    """
    for item in items:
        if item.package_id and item.package:
            list_price = item.package.price
        elif item.product_id and item.product:
            list_price = item.product.unit_price
        else:
            # A free-text line has no list price to compare against.
            continue
        if item.unit_price == list_price:
            continue
        record_audit(
            AuditLog.Action.INVOICE_PRICE_OVERRIDE, actor=actor, obj=invoice,
            message=(f"{invoice.number}: {item.description} charged "
                     f"{item.unit_price} instead of list price {list_price} "
                     f"(x{item.qty})")[:255],
            changes={
                "line": str(item.pk),
                "description": item.description,
                "quantity": item.qty,
                "unit_price": {"from": str(list_price), "to": str(item.unit_price)},
                "difference_per_unit": str(item.unit_price - list_price),
                "line_total_difference": str(
                    (item.unit_price - list_price) * item.qty),
            },
        )
    return invoice


# --------------------------------------------------------------------------- lifecycle


@transaction.atomic
def create_invoice(*, actor=None, customer=None, customer_name="", customer_phone="",
                   payment_method=Invoice.PaymentMethod.CASH, mpesa_receipt="",
                   notes="", lines=None, now=None, number=None):
    """Create a draft with its number already allocated."""
    now = now or timezone.now()
    if number is None:
        number = numbers.allocate(now)
    invoice = Invoice.objects.create(
        number=number,
        customer=customer,
        customer_name=customer_name or (str(customer) if customer else ""),
        customer_phone=customer_phone or (customer.phone if customer else ""),
        status=Invoice.Status.DRAFT,
        payment_method=payment_method,
        mpesa_receipt=mpesa_receipt or "",
        notes=notes,
        created_by=actor if getattr(actor, "pk", None) else None,
    )
    record_audit(AuditLog.Action.INVOICE_CREATE, actor=actor, obj=invoice,
                 message=f"{number} created")
    if lines is not None:
        # An explicit empty list is a mistake worth reporting; omitting `lines`
        # creates an empty draft, which issuing will then refuse.
        set_lines(invoice, lines, actor=actor)
    return invoice


@transaction.atomic
def issue_invoice(invoice, *, actor=None, now=None):
    """Freeze a draft: snapshot the lines, decrement stock, stamp issued_at."""
    now = now or timezone.now()

    # Lock first, then validate. Checking the caller's copy first would let a
    # double-clicked button (or two cashiers) both pass the check and issue the
    # same invoice twice, decrementing stock twice.
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if not invoice.is_editable:
        raise InvalidTransition(f"{invoice.number} is {invoice.get_status_display()}")
    if not invoice.items.exists():
        raise BillingError(f"{invoice.number} has no lines to issue")

    items = list(invoice.items.select_related("product", "package").all())
    _snapshot(items)
    _record_price_overrides(invoice, items, actor=actor)
    # Stock is checked after the snapshot so the check sees the final quantities.
    _check_stock(invoice)
    _apply_stock(invoice, actor=actor)

    invoice.status = Invoice.Status.ISSUED
    invoice.issued_at = now
    invoice.stock_applied = invoice.items.filter(
        product__isnull=False, product__track_stock=True).exists()
    invoice.save(update_fields=["status", "issued_at", "stock_applied", "updated_at"])
    recalculate_totals(invoice)
    record_audit(AuditLog.Action.INVOICE_ISSUE, actor=actor, obj=invoice,
                 message=f"{invoice.number} issued for KES {invoice.total}")
    return invoice


@transaction.atomic
def mark_paid(invoice, *, actor=None, now=None, payment_method=None, mpesa_receipt=None):
    """Settle an issued invoice."""
    # Lock first, then validate, exactly as issue_invoice and void_invoice do.
    # Reading the caller's copy let a manager's void and a cashier's "mark paid"
    # race: the void restored the stock and committed, then this UPDATE stamped
    # status=paid on the same row, leaving a refunded invoice reporting as paid
    # revenue and printing as a receipt.
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status != Invoice.Status.ISSUED:
        raise InvalidTransition(
            f"{invoice.number} is {invoice.get_status_display()}; only an issued "
            "invoice can be marked paid")
    now = now or timezone.now()
    if payment_method is not None:
        invoice.payment_method = payment_method
    if mpesa_receipt is not None:
        invoice.mpesa_receipt = mpesa_receipt
    invoice.status = Invoice.Status.PAID
    invoice.paid_at = now
    invoice.save(update_fields=["status", "paid_at", "payment_method", "mpesa_receipt",
                               "updated_at"])
    record_audit(AuditLog.Action.INVOICE_PAY, actor=actor, obj=invoice,
                 message=f"{invoice.number} paid KES {invoice.total}")
    return invoice


@transaction.atomic
def void_invoice(invoice, *, reason, actor=None, now=None):
    """Cancel an issued or paid invoice and put the stock back.

    A reason is mandatory and recorded with who and when. This is the only way a
    document that has left the counter disappears from the ledger.
    """
    reason = (reason or "").strip()
    if not reason:
        raise BillingError("a void reason is required")
    now = now or timezone.now()

    # As in issue_invoice: lock, then validate, so a repeated submit cannot void
    # twice and hand the same stock back twice.
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if not invoice.can_be_voided:
        raise InvalidTransition(
            f"{invoice.number} is {invoice.get_status_display()}; only an issued or "
            "paid invoice can be voided")
    _restore_stock(invoice, actor=actor)
    invoice.status = Invoice.Status.VOID
    invoice.void_reason = reason
    invoice.voided_by = actor if getattr(actor, "pk", None) else None
    invoice.voided_at = now
    invoice.save(update_fields=["status", "void_reason", "voided_by", "voided_at",
                               "updated_at"])
    record_audit(AuditLog.Action.INVOICE_VOID, actor=actor, obj=invoice,
                 message=f"{invoice.number} voided: {reason}"[:255],
                 changes={"status": {"from": "issued/paid", "to": "void"}})
    return invoice


@transaction.atomic
def delete_draft(invoice, *, actor=None):
    """Hard delete, drafts only. Anything else must be voided."""
    if not invoice.is_editable:
        raise InvalidTransition(
            f"{invoice.number} is {invoice.get_status_display()}; void it instead of "
            "deleting it, so the ledger keeps a record")
    number = invoice.number
    pk = invoice.pk
    invoice.delete()
    record_audit(AuditLog.Action.INVOICE_CREATE, actor=actor, obj=None,
                 message=f"draft {number} deleted",
                 changes={"id": {"from": str(pk), "to": ""}})
    return True


# --------------------------------------------------------------------- M-Pesa hook


@transaction.atomic
def invoice_for_payment(payment, *, actor=None, now=None):
    """Paid receipt for a successful M-Pesa payment. Idempotent per payment."""
    from payments.models import Payment

    if payment.status != Payment.Status.SUCCESS:
        return None, False
    existing = Invoice.objects.filter(source_payment=payment).first()
    if existing is not None:
        return existing, False

    invoice = create_invoice(
        actor=actor,
        customer=payment.customer,
        customer_name=str(payment.customer) if payment.customer_id else "",
        customer_phone=payment.phone,
        payment_method=Invoice.PaymentMethod.MPESA,
        mpesa_receipt=payment.mpesa_receipt or "",
        notes=f"M-Pesa payment #{payment.pk}",
        now=now,
    )
    # The package price is snapshotted from the package, so a later package price
    # change cannot alter the receipt.
    set_lines(invoice, [{
        "package": payment.package,
        "description": payment.package.name,
        "qty": 1,
        "unit_price": payment.amount,
    }], actor=actor)
    # Issued then paid, rather than created straight as paid: `mark_paid` only
    # accepts an issued invoice, and going through issue() records issued_at as
    # well as paid_at so the receipt has the same shape as a counter one. The
    # package line carries no Product, so no stock is touched.
    invoice = issue_invoice(invoice, actor=actor, now=now)
    invoice = mark_paid(invoice, actor=actor, now=now)
    invoice.source_payment = payment
    invoice.save(update_fields=["source_payment", "updated_at"])
    return invoice, True


def deactivate_product(product, *, actor=None):
    """Soft delete. The row survives because invoices point at it."""
    if not product.is_active:
        return product
    product.is_active = False
    product.save(update_fields=["is_active", "updated_at"])
    record_audit(
        AuditLog.Action.PRODUCT_DEACTIVATE, actor=actor, obj=product,
        message=f"{product.name} deactivated",
        changes={"is_active": {"from": "active", "to": "inactive"}})
    return product


def adjust_stock(product, *, new_qty, actor=None, reason=""):
    """Set an absolute stock level, recording the difference."""
    if not product.track_stock:
        raise BillingError(f"{product.name} does not track stock")
    before = product.stock_qty
    product.stock_qty = int(new_qty)
    product.save(update_fields=["stock_qty", "updated_at"])
    record_audit(
        AuditLog.Action.STOCK_ADJUST, actor=actor, obj=product,
        message=reason or "stock adjusted",
        changes={"stock_qty": {"from": str(before), "to": str(product.stock_qty)}})
    return product


__all__ = [
    "BillingError", "InvalidTransition", "InsufficientStock",
    "record_audit", "recalculate_totals", "set_lines",
    "create_invoice", "issue_invoice", "mark_paid", "void_invoice", "delete_draft",
    "invoice_for_payment", "deactivate_product", "adjust_stock",
    "PRODUCT_TRACKED_FIELDS", "_product_changes",
]