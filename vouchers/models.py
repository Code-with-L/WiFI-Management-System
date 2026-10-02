import secrets

from django.db import models
from django.utils import timezone

from core.models import TimeStampedModel

# Ambiguous glyph pairs are excluded so codes can be read aloud or retyped from
# a printed slip without confusion:
#   0/O, 1/I/L, 2/Z, 5/S, 8/B
VOUCHER_CODE_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
VOUCHER_CODE_LENGTH = 8


def generate_voucher_code(length=VOUCHER_CODE_LENGTH, alphabet=VOUCHER_CODE_ALPHABET):
    """Return a random, human-friendly voucher code.

    Uses `secrets` (cryptographically secure) since voucher codes are bearer
    tokens: whoever holds the code gets the bandwidth.
    """
    return "".join(secrets.choice(alphabet) for _ in range(length))


class Voucher(TimeStampedModel):
    """A prepaid access code handed to a customer after payment."""

    class Status(models.TextChoices):
        UNUSED = "unused", "Unused"
        ACTIVE = "active", "Active"
        EXPIRED = "expired", "Expired"
        REVOKED = "revoked", "Revoked"

    code = models.CharField(
        max_length=16,
        unique=True,
        default=generate_voucher_code,
        help_text="Generated automatically; no ambiguous characters.",
    )
    package = models.ForeignKey(
        "packages.Package",
        on_delete=models.PROTECT,
        related_name="vouchers",
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.UNUSED)
    customer = models.ForeignKey(
        "customers.Customer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="vouchers",
        help_text="Set when the voucher is activated by a customer.",
    )
    activated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the code was first redeemed.",
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Hard expiry, usually package duration added at activation.",
    )
    batch_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Groups vouchers created together by a bulk generation run.",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name_plural = "vouchers"
        indexes = [
            # `code` needs no extra index: it is already unique.
            models.Index(fields=["status"], name="voucher_status_idx"),
            models.Index(fields=["package", "status"], name="voucher_pkg_status_idx"),
            models.Index(fields=["-created_at"], name="voucher_created_idx"),
        ]

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    # -- helpers ---------------------------------------------------------
    @property
    def is_expired(self):
        """True when the hard expiry timestamp has passed."""
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def is_usable(self):
        """True when this voucher can still be activated."""
        return self.status == self.Status.UNUSED and not self.is_expired

    def revoke(self, save=True):
        """Mark the voucher as revoked (staff action)."""
        self.status = self.Status.REVOKED
        if save:
            self.save(update_fields=["status", "updated_at"])