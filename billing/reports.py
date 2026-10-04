"""Sales reporting.

Everything here is database aggregation. There are no per-row Python loops over
invoices or items: a year of counter sales is summarised in a fixed number of
queries regardless of how many documents exist.

Dates are interpreted in the project's timezone (Africa/Nairobi), so "today"
means the Kenyan day, and an invoice issued at 00:00:00 Nairobi time falls in
that date's bucket rather than the previous UTC one.
"""

import csv
import datetime as dt
from decimal import Decimal, InvalidOperation

from django.db.models import (
    Case,
    CharField,
    Count,
    DecimalField,
    IntegerField,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from .models import Invoice, InvoiceItem
from .money import ZERO

# Aggregation needs an output type for Sum on a DecimalField.
MONEY = DecimalField(max_digits=14, decimal_places=2)


def month_bounds(today=None):
    """First and last day of the current month, as dates."""
    today = today or timezone.localdate()
    first = today.replace(day=1)
    if first.month == 12:
        nxt = first.replace(year=first.year + 1, month=1)
    else:
        nxt = first.replace(month=first.month + 1)
    return first, nxt - dt.timedelta(days=1)


def date_window(start, end):
    """Turn two dates into an aware datetime range covering both whole days.

    The end is exclusive and set to midnight after `end`, so the last second of
    the final day is included.
    """
    tz = timezone.get_current_timezone()
    start_at = timezone.make_aware(dt.datetime.combine(start, dt.time.min), tz)
    end_at = timezone.make_aware(
        dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min), tz)
    return start_at, end_at


def _issued_between(start_at, end_at):
    return Invoice.objects.filter(issued_at__gte=start_at, issued_at__lt=end_at)


def _sales_totals(queryset):
    """Revenue from issued+paid invoices, as one aggregate row."""
    return queryset.filter(status__in=[Invoice.Status.ISSUED, Invoice.Status.PAID]).aggregate(
        total=Coalesce(Sum("total", output_field=MONEY), ZERO, output_field=MONEY),
        count=Count("id"),
    )


def sales_report(start, end, *, today=None):
    """The full report for an inclusive date range."""
    start_at, end_at = date_window(start, end)
    issued = _issued_between(start_at, end_at)
    sales = issued.filter(status__in=[Invoice.Status.ISSUED, Invoice.Status.PAID])
    voided = issued.filter(status=Invoice.Status.VOID)
    drafts = Invoice.objects.filter(
        created_at__gte=start_at, created_at__lt=end_at, status=Invoice.Status.DRAFT)

    totals = _sales_totals(issued)
    void_totals = voided.aggregate(
        total=Coalesce(Sum("total", output_field=MONEY), ZERO, output_field=MONEY), count=Count("id"))

    by_day = list(
        sales.annotate(day=TruncDate("issued_at"))
        .values("day")
        .annotate(total=Coalesce(Sum("total", output_field=MONEY), ZERO, output_field=MONEY), count=Count("id"))
        .order_by("day")
    )
    # Days with no sales must still appear, otherwise a gap looks like a
    # formatting accident rather than a quiet day.
    by_day = _fill_days(start, end, by_day)

    by_method = list(
        sales.values("payment_method")
        .annotate(total=Coalesce(Sum("total", output_field=MONEY), ZERO, output_field=MONEY), count=Count("id"))
        .order_by("-total")
    )

    by_source = list(
        sales.annotate(
            source=Case(
                When(source_payment__isnull=False, then=Value("mpesa")),
                default=Value("counter"),
                output_field=CharField(),
            )
        )
        .values("source")
        .annotate(total=Coalesce(Sum("total", output_field=MONEY), ZERO, output_field=MONEY), count=Count("id"))
        .order_by("-total")
    )

    items = InvoiceItem.objects.filter(invoice__in=sales)

    top_products = list(
        items.filter(product__isnull=False)
        .values("product_id", "product__name")
        .annotate(
            qty=Coalesce(Sum("qty"), 0, output_field=IntegerField()),
            total=Coalesce(Sum("line_total", output_field=MONEY), ZERO, output_field=MONEY),
        )
        .order_by("-total")[:10]
    )
    top_packages = list(
        items.filter(package__isnull=False)
        .values("package_id", "package__name")
        .annotate(
            qty=Coalesce(Sum("qty"), 0, output_field=IntegerField()),
            total=Coalesce(Sum("line_total", output_field=MONEY), ZERO, output_field=MONEY),
        )
        .order_by("-total")[:10]
    )
    # Anything sold without a product or package row (free-text lines).
    top_other = list(
        items.filter(product__isnull=True, package__isnull=True)
        .values("description")
        .annotate(
            qty=Coalesce(Sum("qty"), 0, output_field=IntegerField()),
            total=Coalesce(Sum("line_total", output_field=MONEY), ZERO, output_field=MONEY),
        )
        .order_by("-total")[:10]
    )

    return {
        "start": start,
        "end": end,
        "start_at": start_at,
        "end_at": end_at,
        "total": totals["total"],
        "count": totals["count"],
        "void_total": void_totals["total"],
        "void_count": void_totals["count"],
        "draft_count": drafts.count(),
        "by_day": by_day,
        "by_method": by_method,
        "by_source": by_source,
        "top_products": top_products,
        "top_packages": top_packages,
        "top_other": top_other,
        "invoice_count": issued.count(),
    }


def _fill_days(start, end, rows):
    """Insert zero rows for dates with no sales."""
    found = {row["day"]: row for row in rows}
    filled = []
    day = start
    while day <= end:
        filled.append(found.get(day, {"day": day, "total": 0, "count": 0}))
        day += dt.timedelta(days=1)
    return filled


def _csv_safe(value):
    """Neutralise a cell a spreadsheet would otherwise treat as a formula.

    Excel, LibreOffice and Google Sheets all evaluate a cell that begins with
    =, +, - or @. The `Other lines` and `Top products` sections carry
    cashier-typed product names and free-text descriptions, so a low-privilege
    cashier could plant a payload that fires when a *manager* opens the export.

    Prefixing with an apostrophe is the standard remedy: it is what the
    spreadsheet reads as "treat as text" and it does not alter the character
    itself, so a legitimate negative number like -50.00 still reads correctly.
    Leading whitespace and tabs are stripped first because spreadsheets ignore
    them when deciding whether a cell is a formula.

    Returns the value unchanged unless it actually needed neutralising, so
    numbers and None keep their type for the caller.
    """
    if value is None:
        return value
    if not isinstance(value, str):
        # Ints and Decimals never start with a formula character.
        return value
    stripped = value.lstrip(" \t\r\n")
    if stripped[:1] not in {"=", "+", "-", "@"}:
        return value
    # A leading '-' on something that is just a number ("-50.00") is read as
    # that number, not as a formula, so leave it alone. Only prefix when the
    # cell is not plainly numeric.
    try:
        Decimal(stripped)
    except (InvalidOperation, ValueError, TypeError):
        return "'" + value
    return value


def _safe_row(row):
    return [_csv_safe(cell) for cell in row]


def report_csv(report):
    """CSV of the same figures, as a list of rows for csv.writer."""
    rows = [["Section", "Key", "Value", "Count"]]
    rows.append(["Summary", "Total sales", str(report["total"]), report["count"]])
    rows.append(["Summary", "Voided", str(report["void_total"]), report["void_count"]])
    rows.append(["Summary", "Invoices in range", "", report["invoice_count"]])
    rows.append(["Summary", "Drafts in range", "", report["draft_count"]])
    for row in report["by_day"]:
        rows.append(["By day", row["day"].isoformat(), str(row["total"]), row["count"]])
    for row in report["by_method"]:
        rows.append(["By payment method", row["payment_method"], str(row["total"]), row["count"]])
    for row in report["by_source"]:
        rows.append(["By source", row["source"], str(row["total"]), row["count"]])
    for row in report["top_products"]:
        rows.append(["Top products", row["product__name"], str(row["total"]), row["qty"]])
    for row in report["top_packages"]:
        rows.append(["Top packages", row["package__name"], str(row["total"]), row["qty"]])
    for row in report["top_other"]:
        rows.append(["Other lines", row["description"], str(row["total"]), row["qty"]])
    # Every cell, not just the description column: a product or package name is
    # just as editable.
    return [_safe_row(row) for row in rows]


def write_csv(response, report):
    """Stream the report as a CSV attachment."""
    response["Content-Type"] = "text/csv"
    response["Content-Disposition"] = (
        f'attachment; filename="sales-{report["start"]}-to-{report["end"]}.csv"')
    writer = csv.writer(response)
    for row in report_csv(report):
        writer.writerow(row)
    return response