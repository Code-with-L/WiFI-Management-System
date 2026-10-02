from django.contrib import admin
from django.utils.html import format_html

from .models import Package


@admin.register(Package)
class PackageAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "price",
        "duration_display",
        "data_limit_display",
        "speed_display",
        "max_devices",
        "is_active",
        "created_at",
    )
    list_display_links = ("name",)
    search_fields = ("name",)
    list_filter = ("is_active",)
    list_editable = ("price", "is_active")
    list_per_page = 50
    date_hierarchy = "created_at"
    ordering = ("price",)
    readonly_fields = ("created_at", "updated_at")
    fieldsets = (
        (None, {"fields": ("name", "price", "is_active")}),
        ("Allowance", {"fields": ("duration_minutes", "data_limit_mb", "max_devices")}),
        ("Speed", {"fields": ("speed_down_kbps", "speed_up_kbps")}),
        ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
    )

    @admin.display(description="Speed down/up")
    def speed_display(self, obj):
        return format_html(
            "{} / {} kbps",
            f"{obj.speed_down_kbps:,}",
            f"{obj.speed_up_kbps:,}",
        )