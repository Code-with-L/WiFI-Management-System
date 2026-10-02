from django.contrib import admin
from django.utils.html import format_html

from .models import Payment


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    """Payments are an audit log: view-only in the admin.

    M-Pesa callbacks are not implemented yet; once they land, rows will be
    created/updated by the integration rather than by hand, so allowing edits
    here would only let the ledger drift from reality.
    """

    list_display = (
        "created_at",
        "phone",
        "customer",
        "package",
        "amount",
        "status_badge",
        "mpesa_receipt",
    )
    list_display_links = ("created_at",)
    search_fields = ("phone", "mpesa_receipt", "checkout_request_id", "customer__phone")
    list_filter = ("status", "package", "created_at")
    date_hierarchy = "created_at"
    list_per_page = 50
    ordering = ("-created_at",)

    fieldsets = (
        (None, {"fields": ("customer", "package", "amount", "phone")}),
        ("M-Pesa", {"fields": ("status", "checkout_request_id", "mpesa_receipt", "failure_reason")}),
        ("Raw callback", {"fields": ("raw_callback",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("customer", "package")

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        colours = {
            Payment.Status.SUCCESS: "#187a1f",
            Payment.Status.PENDING: "#b8860b",
            Payment.Status.FAILED: "#b00",
            Payment.Status.CANCELLED: "#777",
        }
        return format_html(
            '<span style="color:{};">{}</span>',
            colours.get(obj.status, "inherit"),
            obj.get_status_display(),
        )

    # -- read-only enforcement -----------------------------------------
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        # Every field is read-only, so the change form renders as a plain record.
        return [field.name for field in self.model._meta.fields]