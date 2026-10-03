from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from django.utils.html import format_html

from .models import Payment


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    """Payments are an audit log: view-only in the admin.

    Rows are created and finalized by the M-Pesa integration rather than by
    hand, so allowing edits here would only let the ledger drift from reality.
    """

    actions = ("resolve_manual_review",)

    list_display = (
        "created_at",
        "phone",
        "customer",
        "package",
        "amount",
        "status_badge",
        "mpesa_receipt",
        "review_flag",
        "voucher_code",
    )
    list_display_links = ("created_at",)
    search_fields = (
        "phone",
        "mpesa_receipt",
        "checkout_request_id",
        "merchant_request_id",
        "customer__phone",
        "voucher__code",
    )
    list_filter = ("status", "needs_manual_review", "package", "created_at")
    date_hierarchy = "created_at"
    list_per_page = 50
    ordering = ("-created_at",)

    fieldsets = (
        (None, {"fields": ("customer", "package", "amount", "phone", "status")}),
        (
            "M-Pesa",
            {
                "fields": (
                    "checkout_request_id",
                    "merchant_request_id",
                    "mpesa_receipt",
                    "result_code",
                    "result_desc",
                    "failure_reason",
                )
            },
        ),
        (
            "Fulfilment",
            {"fields": ("voucher", "needs_manual_review", "public_token")},
        ),
        (
            "Manual review",
            {
                "fields": ("alerted_at", "resolved_at", "resolved_by", "resolution_note"),
                "classes": ("collapse",),
            },
        ),
        ("Raw callback", {"fields": ("raw_callback",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("customer", "package", "voucher", "resolved_by")
        )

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

    @admin.display(description="Review", ordering="needs_manual_review")
    def review_flag(self, obj):
        if obj.needs_manual_review:
            return format_html('<span style="color:#b00;">Needs review</span>')
        return "-"

    @admin.display(description="Voucher", ordering="voucher__code")
    def voucher_code(self, obj):
        return obj.voucher.code if obj.voucher else "-"

    # -- manual review workflow -----------------------------------------
    @admin.action(
        description="Mark selected payments as reviewed (requires a note)",
        permissions=["view"],
    )
    def resolve_manual_review(self, request, queryset):
        """Clear the review flag, recording who did it, when, and why.

        Declared with `permissions=["view"]` because the change permission is
        switched off for this model: payments stay an uneditable ledger, and
        this action is the single, deliberate way to close a review. Amounts and
        receipts are never touched.

        Writes a LogEntry so the admin's own history shows the note as well.
        """
        pending = queryset.filter(needs_manual_review=True)
        skipped = queryset.count() - pending.count()
        if not pending:
            self.message_user(
                request,
                "None of the selected payments are awaiting manual review.",
                level=messages.WARNING,
            )
            return

        note = (request.POST.get("resolution_note") or "").strip()
        if not note:
            # Refusing here rather than writing an empty note keeps the audit
            # trail meaningful.
            self.message_user(
                request,
                "A resolution note is required. Nothing was changed.",
                level=messages.ERROR,
            )
            return

        resolved = 0
        for payment in pending:
            payment.needs_manual_review = False
            payment.resolved_at = timezone.now()
            payment.resolved_by = request.user
            payment.resolution_note = note
            payment.save(update_fields=[
                "needs_manual_review", "resolved_at", "resolved_by",
                "resolution_note", "updated_at",
            ])
            LogEntry.objects.log_action(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(Payment).pk,
                object_id=payment.pk,
                object_repr=str(payment),
                action_flag=CHANGE,
                change_message=f"Manual review resolved: {note}",
            )
            resolved += 1

        message = f"Resolved {resolved} payment(s)."
        if skipped:
            message += f" {skipped} were not awaiting review and were left alone."
        self.message_user(request, message, level=messages.SUCCESS)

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