from django.core.exceptions import ValidationError
from django.db import models

from . import branding


class TimeStampedModel(models.Model):
    """Abstract base adding `created_at` / `updated_at` to every model.

    Neither field is indexed here: each concrete model declares indexes that
    match the way it is actually queried (usually alongside another column),
    which keeps the index count down.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class BusinessProfile(TimeStampedModel):
    """Who this installation belongs to: name, colours, contact details.

    A singleton. One install serves one business, so there is exactly one of
    these rows and no `business_id` anywhere else in the schema. That is what
    makes moving an install between hosts a plain database dump instead of a
    per-row rewrite that could silently drop data.

    The singleton is enforced by pinning the primary key rather than by a
    `Singleton` base class or a `unique=True` on a constant column: pinning the pk
    means `get_or_create(pk=1)` cannot race into two rows, and any code that tries
    to create a second one gets a primary-key conflict rather than silently
    producing a second identity.

    Everything here is safe to show to the public. There is no secret in this
    model, which is why it can sit behind a cached read on every page.
    """

    SINGLETON_PK = 1

    business_name = models.CharField(
        max_length=120,
        help_text="Shown in the portal header, on invoices and in the admin title.",
    )
    logo = models.ImageField(
        upload_to="branding/",
        blank=True,
        null=True,
        validators=[branding.validate_logo_size, branding.check_svg_is_inert],
        help_text="PNG, JPG, GIF, WebP or SVG. Shown on invoices and the admin header.",
    )
    primary_colour = models.CharField(
        max_length=7,
        default=branding.DEFAULT_COLOUR,
        validators=[branding.validate_hex_colour],
        help_text="Brand colour as a hex code, e.g. #146b3a. Used for buttons and links.",
    )
    support_phone = models.CharField(
        max_length=32,
        blank=True,
        validators=[branding.validate_support_phone],
        help_text="Printed on invoices and shown to customers who need help.",
    )
    address = models.TextField(
        blank=True,
        help_text="Printed on invoices. One line per line.",
    )
    kra_pin = models.CharField(
        max_length=32,
        blank=True,
        validators=[branding.validate_kra_pin],
        help_text="Optional. Quoted on tax invoices.",
    )
    currency_label = models.CharField(
        max_length=8,
        default=branding.DEFAULT_CURRENCY,
        help_text="Shown next to amounts, e.g. KES or Ksh.",
    )
    welcome_en = models.TextField(
        blank=True,
        help_text="Shown on the portal home page, in English.",
    )
    welcome_sw = models.TextField(
        blank=True,
        help_text="Shown on the portal home page, in Kiswahili.",
    )
    invoice_footer = models.CharField(
        max_length=255,
        blank=True,
        help_text="Small print at the foot of every invoice and receipt.",
    )
    portal_domain = models.CharField(
        max_length=255,
        blank=True,
        help_text=(
            "Public hostname of this install, e.g. wifi.example.co.ke. Used to "
            "build the Buy button on the router's hotspot login page."
        ),
    )

    class Meta:
        verbose_name = "business profile"
        verbose_name_plural = "business profile"

    def __str__(self):
        return self.business_name or "Business profile"

    def save(self, *args, **kwargs):
        # Force the singleton pk. `update_fields` is not honoured here on purpose:
        # a caller that pins the pk and lists fields has a bug, and quietly
        # dropping columns would be worse than the IntegrityError.
        if self.pk is None:
            self.pk = self.SINGLETON_PK
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        """Refuse to delete the profile.

        There is no "no profile" state worth supporting: templates and
        `billing.conf` would fall back to the environment defaults, which is
        indistinguishable from an uninstalled brand and would look like the
        branding vanished on its own. Clear the fields instead.
        """
        raise ValidationError(
            "The business profile cannot be deleted. Clear the fields you do not "
            "want instead, or set them from the environment."
        )

    def clean(self):
        super().clean()
        if self.logo:
            name = (getattr(self.logo, "name", "") or "").lower()
            extension = name[name.rfind("."):]
            if extension and extension not in branding.LOGO_EXTENSIONS:
                allowed = ", ".join(sorted(ext.lstrip(".") for ext in branding.LOGO_EXTENSIONS))
                raise ValidationError(
                    {"logo": f"Unsupported logo format '{extension}'. Use one of: {allowed}."}
                )

    @classmethod
    def load(cls):
        """The profile row, creating it from the environment if it is absent.

        Used by the setup wizard, the management commands and the tests. Reads
        through `branding.get_profile()` so the cache is honoured.
        """
        profile = branding.get_profile()
        if profile is not None:
            return profile
        return cls.objects.create(**branding.env_defaults())
