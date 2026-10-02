from django.db import models
from django.utils import timezone

from core.models import TimeStampedModel
from core.validators import validate_mac_address


class SessionLog(TimeStampedModel):
    """One device's authenticated session on the hotspot.

    The record is opened when a voucher is accepted and closed when the session
    ends (logout, expiry, or administrative termination).
    """

    class Reason(models.TextChoices):
        ACTIVE = "", "Active"
        LOGOUT = "logout", "Client logout"
        EXPIRED = "expired", "Voucher/session expired"
        ADMIN = "admin", "Terminated by staff"
        LOGGED_OUT_NO_TRAFFIC = "no_traffic", "Logged out, no traffic"
        OTHER = "other", "Other"

    customer = models.ForeignKey(
        "customers.Customer",
        on_delete=models.PROTECT,
        related_name="sessions",
    )
    voucher = models.ForeignKey(
        "vouchers.Voucher",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sessions",
    )
    mac_address = models.CharField(
        max_length=17,
        validators=[validate_mac_address],
        db_index=True,
        help_text="Client MAC, e.g. AA:BB:CC:DD:EE:FF.",
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    data_used_mb = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
        help_text="Data consumed during the session, in megabytes.",
    )
    terminated_reason = models.CharField(
        max_length=20,
        choices=Reason.choices,
        blank=True,
        default="",
    )

    class Meta:
        ordering = ["-started_at"]
        verbose_name_plural = "session logs"
        indexes = [
            models.Index(fields=["-started_at"], name="session_started_idx"),
            models.Index(fields=["customer", "-started_at"], name="session_cust_start_idx"),
            models.Index(fields=["mac_address", "-started_at"], name="session_mac_start_idx"),
        ]

    def __str__(self):
        return f"{self.customer} @ {self.mac_address} ({self.started_at:%Y-%m-%d %H:%M})"

    @property
    def is_open(self):
        """True while the session has not been closed yet."""
        return self.ended_at is None

    @property
    def duration_seconds(self):
        """Session length in seconds (live for open sessions)."""
        end = self.ended_at or timezone.now()
        return int((end - self.started_at).total_seconds())