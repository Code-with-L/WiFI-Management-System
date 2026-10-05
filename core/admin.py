"""Admin registration for the cross-cutting models."""

from django.contrib import admin, messages

from core import branding
from core.models import BusinessProfile


@admin.register(BusinessProfile)
class BusinessProfileAdmin(admin.ModelAdmin):
    """The single branding row, editable by a Manager only.

    Why not a Django model permission: the business name and colour appear on
    every customer-facing page and every printed document, so changing them is a
    Manager decision in the same way voiding an invoice is. It is deliberately
    stricter than the `change_businessprofile` permission, which nobody is
    granted by `sync_permission_groups` anyway.
    """

    fieldsets = (
        ("Identity", {"fields": ("business_name", "logo", "primary_colour")}),
        ("Contact", {"fields": ("support_phone", "address", "kra_pin")}),
        ("Money", {"fields": ("currency_label", "invoice_footer")}),
        ("Portal", {"fields": ("portal_domain",)}),
        ("Welcome text", {"fields": ("welcome_en", "welcome_sw")}),
    )

    def has_add_permission(self, request):
        # One row, pinned to pk=1. Adding a second one is impossible by design,
        # so the button is hidden rather than left to fail.
        return False

    def has_delete_permission(self, request, obj=None):
        # BusinessProfile.delete() raises as well; this keeps the UI honest.
        return False

    def has_change_permission(self, request, obj=None):
        if not (request.user.is_active and request.user.is_staff):
            return False
        # Imported here rather than at module scope: billing.models imports
        # core.models, so a top-level import would be circular.
        from billing.permissions import is_manager

        return is_manager(request.user)

    def has_view_permission(self, request, obj=None):
        # Anyone who can open the admin may *look*, but not change. A cashier
        # seeing the support number is useful; a cashier renaming the business is
        # not.
        return bool(request.user.is_active and request.user.is_staff)

    def changelist_view(self, request, extra_context=None):
        # There is only ever one row, so the changelist is a redirect to it.
        from django.shortcuts import redirect

        return redirect("admin:core_businessprofile_change", 1)

    def response_change(self, request, obj):
        self.message_user(
            request,
            "Branding updated. Customer-facing pages and printed invoices update "
            "immediately; the admin title updates on the next page load.",
            messages.SUCCESS,
        )
        return super().response_change(request, obj)

    def save_model(self, request, obj, form, change):
        # Re-pin the pk in case the form posted a different one, and make sure the
        # cache is dropped even if a caller bypasses the signal chain.
        obj.pk = BusinessProfile.SINGLETON_PK
        super().save_model(request, obj, form, change)
        branding.invalidate_cache()
