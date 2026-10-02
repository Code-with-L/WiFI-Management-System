from django.core.exceptions import ValidationError
from django.db import models

from core.models import TimeStampedModel
from core.validators import normalize_kenyan_phone, validate_kenyan_phone


class Customer(TimeStampedModel):
    """A subscriber identified by their M-Pesa phone number.

    `phone` is always stored in normalized `2547XXXXXXXX` form. Django field
    validators only *reject* bad values, they do not rewrite them, so the
    normalization lives in `clean()` (which `full_clean()` and ModelForms call,
    keeping uniqueness checks on normalized values) and is repeated in
    `save()` for code paths that skip validation.
    """

    phone = models.CharField(
        max_length=20,
        unique=True,
        validators=[validate_kenyan_phone],
        help_text="Kenyan mobile number, stored as 2547XXXXXXXX.",
    )
    is_blocked = models.BooleanField(
        default=False,
        help_text="Blocked customers cannot buy or activate vouchers.",
    )
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # `phone` needs no extra index: it is already unique.
            models.Index(fields=["is_blocked"], name="customer_blocked_idx"),
            models.Index(fields=["-created_at"], name="customer_created_idx"),
        ]

    def __str__(self):
        return self.phone

    def clean(self):
        super().clean()
        try:
            self.phone = normalize_kenyan_phone(self.phone)
        except ValidationError:
            # Already reported as a field error by clean_fields().
            pass

    def save(self, *args, **kwargs):
        # Always normalize, even when full_clean()/validators were skipped.
        self.phone = normalize_kenyan_phone(self.phone)
        super().save(*args, **kwargs)