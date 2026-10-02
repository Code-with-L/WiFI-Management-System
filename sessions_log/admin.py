from django.contrib import admin

from .models import SessionLog


@admin.register(SessionLog)
class SessionLogAdmin(admin.ModelAdmin):
    list_display = (
        "started_at",
        "customer",
        "mac_address",
        "ip_address",
        "voucher",
        "duration_display",
        "data_used_mb",
        "state",
        "terminated_reason",
    )
    list_display_links = ("started_at",)
    search_fields = ("mac_address", "ip_address", "customer__phone", "voucher__code")
    list_filter = ("terminated_reason", "started_at")
    date_hierarchy = "started_at"
    list_per_page = 50
    ordering = ("-started_at",)
    readonly_fields = ("created_at", "updated_at")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("customer", "voucher")

    @admin.display(description="State", ordering="ended_at")
    def state(self, obj):
        return "open" if obj.is_open else "closed"

    @admin.display(description="Duration")
    def duration_display(self, obj):
        seconds = obj.duration_seconds
        hours, remainder = divmod(seconds, 3600)
        minutes = remainder // 60
        return f"{hours}h {minutes}m" if hours else f"{minutes}m"