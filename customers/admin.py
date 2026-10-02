from django.contrib import admin, messages
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.utils.html import format_html

from payments.models import Payment

from .models import Customer


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = (
        "phone",
        "is_blocked",
        "status_badge",
        "vouchers_count",
        "sessions_count",
        "successful_payments_count",
        "lifetime_value",
        "created_at",
    )
    list_display_links = ("phone",)
    search_fields = ("phone", "notes")
    list_filter = ("is_blocked",)
    list_per_page = 50
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    readonly_fields = ("created_at", "updated_at")
    actions = ("block_customers", "unblock_customers")

    def get_queryset(self, request):
        # Counts use distinct=True so they stay correct even though the three
        # joins multiply each other's rows. The revenue SUM has to run as a
        # subquery for the same reason.
        return (
            super()
            .get_queryset(request)
            .annotate(
                vouchers_count=Count("vouchers", distinct=True),
                sessions_count=Count("sessions", distinct=True),
                successful_payments_count=Count(
                    "payments",
                    filter=Q(payments__status=Payment.Status.SUCCESS),
                    distinct=True,
                ),
                lifetime_value=Subquery(
                    Payment.objects.filter(
                        customer=OuterRef("pk"),
                        status=Payment.Status.SUCCESS,
                    )
                    .values("customer")
                    .annotate(total=Sum("amount"))
                    .values("total")
                ),
            )
        )

    @admin.display(description="Status", ordering="is_blocked")
    def status_badge(self, obj):
        if obj.is_blocked:
            return format_html('<span style="color:#b00;">Blocked</span>')
        return format_html('<span style="color:#187a1f;">Active</span>')

    # The three counts come from annotations added in get_queryset(); the methods
    # exist so Django's admin checks accept them as list_display columns.
    @admin.display(description="Vouchers", ordering="vouchers_count")
    def vouchers_count(self, obj):
        return obj.vouchers_count

    @admin.display(description="Sessions", ordering="sessions_count")
    def sessions_count(self, obj):
        return obj.sessions_count

    @admin.display(description="Paid payments", ordering="successful_payments_count")
    def successful_payments_count(self, obj):
        return obj.successful_payments_count

    @admin.display(description="Lifetime value (KES)", ordering="lifetime_value")
    def lifetime_value(self, obj):
        return f"{obj.lifetime_value:,.2f}" if obj.lifetime_value else "0.00"

    @admin.action(description="Block selected customers")
    def block_customers(self, request, queryset):
        updated = queryset.filter(is_blocked=False).update(is_blocked=True)
        self.message_user(request, f"{updated} customer(s) blocked.", messages.WARNING)

    @admin.action(description="Unblock selected customers")
    def unblock_customers(self, request, queryset):
        updated = queryset.filter(is_blocked=True).update(is_blocked=False)
        self.message_user(request, f"{updated} customer(s) unblocked.", messages.SUCCESS)