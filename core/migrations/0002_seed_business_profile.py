"""Seed the BusinessProfile singleton from the environment.

Runs once, on the first `migrate` of an install. After that the row belongs to
the shop owner and is edited in the admin, so re-running `migrate` never
overwrites what somebody has typed -- important, because migrating is a normal
deployment step and silently resetting a shop's name on every deploy would be
exactly the kind of data loss this project tries to avoid.

Reading settings inside a data migration is normally discouraged, but it is the
right tool here: the whole point is to turn the environment into a first-run row,
and the alternative (a management command the operator might forget) would leave
installs with no branding at all.

The values are read through `core.branding.env_defaults()` rather than being
duplicated here, so the env key names live in one place.
"""

from django.db import migrations


def seed_profile(apps, schema_editor):
    BusinessProfile = apps.get_model("core", "BusinessProfile")

    # One install, one row. A backfill must never create a second identity.
    if BusinessProfile.objects.exists():
        return

    # Imported inside the function: a migration must not depend on application
    # code that may change in a later release. env_defaults() is a pure read of
    # settings with no model imports, so this stays safe.
    from core.branding import env_defaults

    BusinessProfile.objects.create(id=1, **env_defaults())


def unseed_profile(apps, schema_editor):
    # Reversing drops the table anyway; explicitly removing the row keeps this
    # symmetrical and makes the intent obvious.
    BusinessProfile = apps.get_model("core", "BusinessProfile")
    BusinessProfile.objects.filter(pk=1).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_profile, unseed_profile),
    ]