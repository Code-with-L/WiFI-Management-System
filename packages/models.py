from django.core.validators import MinValueValidator
from django.db import models

from core.models import TimeStampedModel


class Package(TimeStampedModel):
    """A sellable access plan (time + optionally data capped)."""

    name = models.CharField(max_length=100, unique=True)
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="Price in Kenyan shillings (KES).",
    )
    duration_minutes = models.PositiveIntegerField(
        help_text="How long the package stays valid once activated.",
    )
    data_limit_mb = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Data cap in megabytes. Leave empty for unlimited data.",
    )
    speed_down_kbps = models.PositiveIntegerField(help_text="Downlink speed in kbps.")
    speed_up_kbps = models.PositiveIntegerField(help_text="Uplink speed in kbps.")
    max_devices = models.PositiveIntegerField(
        default=1,
        help_text="Number of devices allowed to share one voucher.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive packages are hidden from customers and cannot be sold.",
    )

    class Meta:
        ordering = ["price"]
        indexes = [
            # `name` needs no extra index: it is already unique.
            models.Index(fields=["is_active"], name="package_is_active_idx"),
        ]

    def __str__(self):
        return self.name

    @property
    def data_limit_display(self):
        """Human readable data cap, e.g. 'Unlimited' or '2048 MB'."""
        if self.data_limit_mb is None:
            return "Unlimited"
        return f"{self.data_limit_mb} MB"

    @property
    def duration_display(self):
        """Human readable duration, e.g. '1 hour' or '7 days'."""
        minutes = self.duration_minutes
        if minutes % (60 * 24) == 0:
            days = minutes // (60 * 24)
            return f"{days} day{'s' if days != 1 else ''}"
        if minutes % 60 == 0:
            hours = minutes // 60
            return f"{hours} hour{'s' if hours != 1 else ''}"
        return f"{minutes} min"