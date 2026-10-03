"""Helpers so admin bulk actions that use QuerySet.update() still reach RADIUS.

    from radius.admin_utils import radius_sync_after, resync_selected_vouchers

    @admin.action(description="Revoke selected vouchers")
    @radius_sync_after
    def revoke(modeladmin, request, queryset):
        queryset.update(status="revoked")        # no signals fire here...

    class VoucherAdmin(admin.ModelAdmin):
        actions = [revoke, resync_selected_vouchers]   # ...but radius_sync_after covers it
"""
from functools import wraps

from django.contrib import admin, messages
from django.db import transaction

from . import services


def radius_sync_after(action):
    @wraps(action)
    def wrapper(modeladmin, request, queryset):
        pks = list(queryset.values_list("pk", flat=True))
        result = action(modeladmin, request, queryset)
        transaction.on_commit(lambda: services.resync_voucher_pks(pks))
        return result

    return wrapper


@admin.action(description="Re-sync selected vouchers to RADIUS")
def resync_selected_vouchers(modeladmin, request, queryset):
    result = services.resync_voucher_pks(list(queryset.values_list("pk", flat=True)))
    modeladmin.message_user(
        request, f"RADIUS sync: {len(result.eligible)} active, {len(result.removed)} removed.",
        messages.SUCCESS)
