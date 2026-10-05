"""Billing screens.

Every view is staff-only and then permission-checked: a Cashier may ring up, issue
and print, but not void and not open the revenue reports.
"""

from datetime import date as dt_date

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import conf, reports, services
from .forms import InvoiceForm, InvoiceItemFormSet, MarkPaidForm, VoidForm
from .models import AuditLog, Invoice, PrintLog, Product
from .permissions import (
    can_manage_products,
    can_sell,
    can_view_reports,
    can_void,
    require,
)


@require(can_sell)
def invoice_list(request):
    """All invoices, newest first, filterable by status."""
    invoices = Invoice.objects.select_related("customer", "created_by", "voided_by")
    status = request.GET.get("status", "")
    if status:
        invoices = invoices.filter(status=status)
    query = request.GET.get("q", "").strip()
    if query:
        invoices = invoices.filter(number__icontains=query)
    context = {
        "invoices": invoices[:200],
        "statuses": Invoice.Status.choices,
        "selected_status": status,
        "query": query,
        "can_void": can_void(request.user),
    }
    return render(request, "billing/invoice_list.html", context)


@require(can_sell)
@require_http_methods(["GET", "POST"])
def invoice_create(request):
    """Start a draft. Saving the formset is what creates the lines."""
    if request.method == "POST":
        form = InvoiceForm(request.POST)
        formset = InvoiceItemFormSet(request.POST)
        if form.is_valid() and formset.is_valid():
            invoice = services.create_invoice(
                actor=request.user,
                customer=form.cleaned_data.get("customer"),
                customer_name=form.cleaned_data.get("customer_name", ""),
                customer_phone=form.cleaned_data.get("customer_phone", ""),
                payment_method=form.cleaned_data.get(
                    "payment_method", Invoice.PaymentMethod.CASH),
                mpesa_receipt=form.cleaned_data.get("mpesa_receipt", ""),
                notes=form.cleaned_data.get("notes", ""),
            )
            lines = _lines_from_formset(formset)
            if not lines:
                services.delete_draft(invoice, actor=request.user)
                formset._non_form_errors.append("Add at least one line.")
            else:
                services.set_lines(invoice, lines, actor=request.user)
                messages.success(request, f"Draft {invoice.number} created.")
                return redirect("billing:invoice-detail", pk=invoice.pk)
    else:
        form = InvoiceForm(initial={"payment_method": Invoice.PaymentMethod.CASH})
        formset = InvoiceItemFormSet()
    return render(request, "billing/invoice_form.html", {
        "form": form,
        "formset": formset,
        "invoice": None,
        "products": Product.objects.filter(is_active=True),
    })


@require(can_sell)
@require_http_methods(["GET", "POST"])
def invoice_edit(request, pk):
    """Change a draft. Issued and paid invoices are refused here and in services."""
    invoice = get_object_or_404(Invoice.objects.select_related("customer"), pk=pk)
    if not invoice.is_editable:
        messages.error(
            request,
            f"{invoice.number} is {invoice.get_status_display()} and can no longer be edited.")
        return redirect("billing:invoice-detail", pk=invoice.pk)

    if request.method == "POST":
        form = InvoiceForm(request.POST, instance=invoice)
        formset = InvoiceItemFormSet(request.POST)
        if form.is_valid() and formset.is_valid():
            form.save()
            lines = _lines_from_formset(formset)
            if not lines:
                formset._non_form_errors.append("Keep at least one line.")
            else:
                services.set_lines(invoice, lines, actor=request.user)
                messages.success(request, f"{invoice.number} updated.")
                return redirect("billing:invoice-detail", pk=invoice.pk)
    else:
        form = InvoiceForm(instance=invoice)
        # Not bound to the invoice: set_lines() replaces every line on save.
        formset = InvoiceItemFormSet()
    return render(request, "billing/invoice_form.html", {
        "form": form,
        "formset": formset,
        "invoice": invoice,
        "products": Product.objects.filter(is_active=True),
    })


def _lines_from_formset(formset):
    """Turn cleaned formset rows into the dicts services.set_lines expects."""
    lines = []
    for form in formset.forms:
        if not form.cleaned_data or form.cleaned_data.get("DELETE"):
            continue
        data = form.cleaned_data
        if not data.get("product") and not data.get("description"):
            continue
        lines.append({
            "product": data.get("product"),
            "package": None,
            "description": data.get("description") or "",
            "qty": data.get("qty") or 1,
            "unit_price": data.get("unit_price") or (
                data["product"].unit_price if data.get("product") else None),
        })
    return lines


@require(can_sell)
def invoice_detail(request, pk):
    invoice = get_object_or_404(
        Invoice.objects.select_related("customer", "created_by", "voided_by",
                                       "source_payment"),
        pk=pk)
    return render(request, "billing/invoice_detail.html", {
        "invoice": invoice,
        "items": invoice.items.select_related("product", "package").all(),
        "prints": invoice.prints.select_related("user")[:20],
        "audit": AuditLog.objects.filter(
            object_type="invoice", object_id=str(invoice.pk))[:20],
        "can_void": can_void(request.user),
    })


@require(can_sell)
@require_POST
def invoice_issue(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        services.issue_invoice(invoice, actor=request.user)
    except services.BillingError as exc:
        messages.error(request, str(exc))
        return redirect("billing:invoice-detail", pk=invoice.pk)
    messages.success(request, f"{invoice.number} issued.")
    return redirect("billing:invoice-detail", pk=invoice.pk)


@require(can_sell)
@require_http_methods(["GET", "POST"])
def invoice_pay(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if request.method == "POST":
        form = MarkPaidForm(request.POST)
        if form.is_valid():
            try:
                services.mark_paid(
                    invoice, actor=request.user,
                    payment_method=form.cleaned_data["payment_method"],
                    mpesa_receipt=form.cleaned_data.get("mpesa_receipt", ""),
                )
            except services.BillingError as exc:
                messages.error(request, str(exc))
                return redirect("billing:invoice-detail", pk=invoice.pk)
            messages.success(request, f"{invoice.number} marked paid.")
            return redirect("billing:invoice-detail", pk=invoice.pk)
    else:
        form = MarkPaidForm(initial={
            "payment_method": invoice.payment_method,
            "mpesa_receipt": invoice.mpesa_receipt,
        })
    return render(request, "billing/invoice_pay.html", {"invoice": invoice, "form": form})


@require(can_void)
@require_http_methods(["GET", "POST"])
def invoice_void(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if request.method == "POST":
        form = VoidForm(request.POST)
        if form.is_valid():
            try:
                services.void_invoice(
                    invoice, reason=form.cleaned_data["reason"], actor=request.user)
            except services.BillingError as exc:
                messages.error(request, str(exc))
                return redirect("billing:invoice-detail", pk=invoice.pk)
            messages.success(request, f"{invoice.number} voided.")
            return redirect("billing:invoice-detail", pk=invoice.pk)
    else:
        form = VoidForm()
    return render(request, "billing/invoice_void.html", {
        "invoice": invoice, "form": form})


@require(can_sell)
@require_POST
def invoice_delete(request, pk):
    """Hard delete. Drafts only; anything else must be voided."""
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        services.delete_draft(invoice, actor=request.user)
    except services.BillingError as exc:
        messages.error(request, str(exc))
        return redirect("billing:invoice-detail", pk=invoice.pk)
    messages.success(request, f"Draft {invoice.number} deleted.")
    return redirect("billing:invoice-list")


@require(can_sell)
@require_GET
def invoice_print(request, pk):
    """Printable invoice or receipt, A4 or 80mm thermal.

    A reprint of an issued or paid document is watermarked DUPLICATE and recorded,
    because that is the copy someone might present twice.
    """
    invoice = get_object_or_404(
        Invoice.objects.select_related("customer", "created_by", "voided_by"), pk=pk)

    layout = request.GET.get("layout", PrintLog.Layout.A4)
    if layout not in PrintLog.Layout.values:
        layout = PrintLog.Layout.A4
    is_duplicate = bool(request.GET.get("duplicate")) or invoice.status == Invoice.Status.VOID

    PrintLog.objects.create(
        invoice=invoice, user=request.user,
        layout=layout, is_duplicate=is_duplicate)
    services.record_audit(
        AuditLog.Action.INVOICE_REPRINT if is_duplicate else AuditLog.Action.INVOICE_CREATE,
        actor=request.user, obj=invoice,
        message=f"{invoice.number} printed as {layout}"
                + (" (duplicate)" if is_duplicate else ""))

    return render(request, "billing/invoice_print.html", {
        "invoice": invoice,
        "items": invoice.items.select_related("product", "package").all(),
        "layout": layout,
        "is_duplicate": is_duplicate,
        # Deliberately NOT a `business` key: the global context processor already
        # provides `business` as the BusinessProfile, and a dict of the same name
        # here would silently shadow it. The two derived values the print layout
        # needs get their own names.
        "business_lines": conf.as_lines(),
        "business_footer": conf.footer_note(),
        "currency_label": conf.currency_label(),
        "business_logo_url": conf.logo_url(),
        "printed_at": timezone.now(),
    })


@require(can_manage_products)
def product_list(request):
    products = Product.objects.all()
    query = request.GET.get("q", "").strip()
    if query:
        products = products.filter(name__icontains=query)
    return render(request, "billing/product_list.html", {
        "products": products,
        "query": query,
    })


@require(can_view_reports)
def report(request):
    """Sales summary for a date range, defaulting to this month."""
    start, end = _parse_range(request.GET)
    data = reports.sales_report(start, end)
    if request.GET.get("format") == "csv":
        response = HttpResponse()
        reports.write_csv(response, data)
        return response
    # Friendly labels. These loops are over the at-most-few grouped rows, not over
    # the invoices themselves, so the "no per-row loops" rule still holds.
    method_labels = dict(Invoice.PaymentMethod.choices)
    source_labels = {"mpesa": "M-Pesa packages", "counter": "Counter sales"}
    data["method_rows"] = [
        {"label": method_labels.get(row["payment_method"], row["payment_method"]),
         "total": row["total"], "count": row["count"]}
        for row in data["by_method"]
    ]
    data["source_rows"] = [
        {"label": source_labels.get(row["source"], row["source"]),
         "total": row["total"], "count": row["count"]}
        for row in data["by_source"]
    ]
    return render(request, "billing/report.html", data)


def _parse_range(params):
    """Read ?start and ?end, falling back to this month.

    A missing or unparseable date must not produce a 500: a cashier with a typo in
    the date box gets this month rather than an error page. `date.fromisoformat`
    raises ValueError on junk; the bare `date(...)` constructor raises TypeError,
    so both are caught.
    """
    today = timezone.localdate()
    fallback_start, fallback_end = reports.month_bounds(today)

    def parse(raw, fallback):
        if not raw:
            return fallback
        try:
            return dt_date.fromisoformat(raw)
        except (TypeError, ValueError):
            return fallback

    start = parse(params.get("start"), fallback_start)
    end = parse(params.get("end"), fallback_end)
    if start > end:
        start, end = end, start
    return start, end