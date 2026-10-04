"""Admin registrations.

The admin is the back office for products and a convenient view onto invoices,
but the *editing* of an invoice goes through the billing views: they are the only
place that enforces draft-only editing, stock checks and void rules. So InvoiceAdmin
is deliberately read-only too, with links out to the real screens.
"""

from django.contrib import admin, messages
from django.urls import reverse
from django.utils.html import format_html

from . import services
from .models import AuditLog, BillCounter, Invoice, InvoiceItem, PrintLog, Product
from .permissions import can_void


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "sku", "unit_price", "is_active", "track_stock", "stock_qty")
    list_filter = ("is_active", "track_stock")
    search_fields = ("name", "sku")
    ordering = ("name",)
    readonly_fields = ("created_at", "updated_at")

    fieldsets = (
        (None, {"fields": ("name", "sku", "unit_price")}),
        ("Stock", {"fields": ("is_active", "track_stock", "stock_qty")}),
        ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
    )

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.invoice_items.exists():
            # A product on an issued invoice is never deleted: the invoice keeps
            # its snapshot and a stable reference. Deactivate it instead.
            return False
        return super().has_delete_permission(request, obj)

    actions = ("deactivate_selected",)

    @admin.action(description="Deactivate selected products (never deletes)")
    def deactivate_selected(self, request, queryset):
        changed = 0
        for product in queryset:
            if product.is_active:
                services.deactivate_product(product, actor=request.user)
                changed += 1
        self.message_user(
            request, f"{changed} product(s) deactivated.",
            level=messages.SUCCESS if changed else messages.WARNING)


class InvoiceItemInline(admin.TabularInline):
    model = InvoiceItem
    extra = 0
    # Lines are snapshotted; they are managed from the billing screens.
    can_delete = False
    readonly_fields = ("description", "qty", "unit_price", "line_total", "product", "package")
    fields = readonly_fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "number", "status_badge", "total", "payment_method", "source",
        "customer_name", "issued_at", "paid_at",
    )
    list_filter = ("status", "payment_method", "source_payment")
    search_fields = ("number", "customer_name", "customer_phone", "mpesa_receipt")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    inlines = (InvoiceItemInline,)
    readonly_fields = (
        "number", "subtotal", "total", "created_by", "issued_at", "paid_at",
        "void_reason", "voided_by", "voided_at", "stock_applied",
        "source_payment", "created_at", "updated_at", "open_in_billing",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "customer", "created_by", "voided_by", "source_payment")

    @admin.display(description="In billing")
    def open_in_billing(self, obj):
        url = reverse("billing:invoice-detail", args=[obj.pk])
        return format_html('<a href="{}">Open</a>', url)

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        colours = {
            Invoice.Status.DRAFT: "#777",
            Invoice.Status.ISSUED: "#b8860b",
            Invoice.Status.PAID: "#187a1f",
            Invoice.Status.VOID: "#b00",
        }
        return format_html(
            '<span style="color:{};">{}</span>',
            colours.get(obj.status, "#000"), obj.get_status_display())

    @admin.display(description="Source")
    def source(self, obj):
        return "M-Pesa" if obj.source_payment_id else "Counter"

    def has_add_permission(self, request):
        # Invoices start life in the billing screens, which allocate the number.
        return False

    def has_change_permission(self, request, obj=None):
        # Read-only: editing goes through billing.views so the draft-only rule and
        # the stock checks cannot be bypassed from the admin.
        return False

    def has_delete_permission(self, request, obj=None):
        # Drafts may go; anything else must be voided. Enforced here too so the
        # admin cannot delete a paid invoice.
        if obj is None:
            return False
        return obj.is_editable and super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not can_void(request.user):
            actions.pop("void_selected", None)
        return actions

    actions = ("void_selected",)

    @admin.action(description="Void selected invoices (reason required)")
    def void_selected(self, request, queryset):
        reason = (request.POST.get("void_reason") or "").strip()
        if not reason:
            self.message_user(request, "A reason is required. Nothing was voided.",
                              level=messages.ERROR)
            return
        changed = failed = 0
        for invoice in queryset:
            try:
                services.void_invoice(invoice, reason=reason, actor=request.user)
                changed += 1
            except services.BillingError:
                failed += 1
        self.message_user(
            request, f"{changed} invoice(s) voided, {failed} skipped.",
            level=messages.SUCCESS if not failed else messages.WARNING)


@admin.register(PrintLog)
class PrintLogAdmin(admin.ModelAdmin):
    list_display = ("invoice", "user", "printed_at", "layout", "is_duplicate")
    list_filter = ("is_duplicate", "layout")
    search_fields = ("invoice__number", "user__username")
    date_hierarchy = "printed_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        # A print log is evidence; removing it would erase the audit trail.
        return False


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """Read-only. There is no code path that updates or deletes an entry."""

    list_display = ("created_at", "action", "actor", "object_type", "object_repr", "message")
    list_filter = ("action", "object_type")
    search_fields = ("object_repr", "message", "actor__username")
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BillCounter)
class BillCounterAdmin(admin.ModelAdmin):
    """Visible so an operator can see the sequence; editable only to repair it."""

    list_display = ("key", "value")
    readonly_fields = ("key", "value")