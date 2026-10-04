import uuid

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import path, reverse
from django.utils.html import format_html

from .forms import BulkVoucherForm
from .models import Voucher
from .services import VoucherCodeGenerationError, generate_vouchers


@admin.register(Voucher)
class VoucherAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "package",
        "status_badge",
        "customer",
        "activated_at",
        "expires_at",
        "batch_short",
        "created_at",
    )
    list_display_links = ("code",)
    search_fields = ("code", "batch_id", "customer__phone")
    list_filter = ("status", "package", "created_at")
    date_hierarchy = "created_at"
    list_per_page = 50
    ordering = ("-created_at",)
    readonly_fields = ("code", "batch_id", "created_at", "updated_at")
    actions = ("generate_vouchers_bulk", "revoke_vouchers")
    # Adds the "Generate vouchers in bulk" button to the changelist toolbar.
    change_list_template = "vouchers/change_list.html"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("package", "customer")

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        colours = {
            Voucher.Status.UNUSED: "#777",
            Voucher.Status.ACTIVE: "#187a1f",
            Voucher.Status.EXPIRED: "#b8860b",
            Voucher.Status.REVOKED: "#b00",
        }
        # An unused voucher whose expiry has passed reads as expired on screen.
        # Persisting that transition is left to a scheduled job, so the stored
        # status is untouched here.
        status, label = obj.status, obj.get_status_display()
        if status == Voucher.Status.UNUSED and obj.is_expired:
            status, label = Voucher.Status.EXPIRED, Voucher.Status.EXPIRED.label
        return format_html(
            '<span style="color:{};">{}</span>',
            colours.get(status, "inherit"),
            label,
        )

    @admin.display(description="Batch", ordering="batch_id")
    def batch_short(self, obj):
        return str(obj.batch_id)[:8] if obj.batch_id else "-"

    # -- admin actions --------------------------------------------------
    @admin.action(description="Generate vouchers in bulk (choose package + quantity)")
    def generate_vouchers_bulk(self, request, queryset):
        """Entry point of the bulk generation flow.

        Generation needs a package and a quantity, which cannot be collected from
        the changelist, so this redirects to a dedicated form page.
        """
        return HttpResponseRedirect(reverse("admin:vouchers_voucher_generate"))

    @admin.action(description="Revoke selected vouchers")
    def revoke_vouchers(self, request, queryset):
        revoked = 0
        for voucher in queryset.exclude(status=Voucher.Status.REVOKED):
            voucher.revoke()
            revoked += 1
        self.message_user(
            request,
            f"{revoked} voucher(s) revoked.",
            messages.SUCCESS if revoked else messages.WARNING,
        )

    # -- bulk generation page -------------------------------------------
    def get_urls(self):
        # Registered before the default patterns so this URL wins.
        return [
            path(
                "generate/",
                self.admin_site.admin_view(self.generate_view),
                name="vouchers_voucher_generate",
            ),
        ] + super().get_urls()

    def generate_view(self, request):
        """Form page that creates a batch of vouchers.

        `admin_site.admin_view()` only checks that the user is active staff, so
        on its own this page let *any* staff member -- including a Cashier --
        mint up to 5000 redeemable codes per request. Redeeming one is free
        (`portal.services.redeem_voucher` activates an UNUSED code), so that is
        unmetered bandwidth sold for nothing. The sibling `revoke_selected`
        action is gated by Django's default `change` permission check; this
        custom URL bypassed that entirely, so it needs an explicit one.
        """
        if not request.user.has_perm("vouchers.add_voucher"):
            raise PermissionDenied(
                "Creating vouchers requires the add voucher permission."
            )
        if request.method == "POST":
            form = BulkVoucherForm(request.POST)
            if form.is_valid():
                package = form.cleaned_data["package"]
                quantity = form.cleaned_data["quantity"]
                valid_for_days = form.cleaned_data["valid_for_days"]
                batch_id = uuid.uuid4()

                try:
                    generate_vouchers(
                        package=package,
                        quantity=quantity,
                        valid_for_days=valid_for_days,
                        batch_id=batch_id,
                    )
                except VoucherCodeGenerationError as exc:
                    self.message_user(request, str(exc), messages.ERROR)
                else:
                    self.message_user(
                        request,
                        f"Generated {quantity} voucher(s) for {package}. "
                        f"Batch ID: {batch_id}",
                        messages.SUCCESS,
                    )
                    return HttpResponseRedirect(
                        reverse("admin:vouchers_voucher_changelist")
                        + f"?batch_id__exact={batch_id}"
                    )
        else:
            form = BulkVoucherForm()

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "form": form,
            "title": "Generate vouchers in bulk",
        }
        return render(request, "vouchers/generate_form.html", context)