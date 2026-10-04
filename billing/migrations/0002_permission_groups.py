"""Create the Cashier and Manager groups.

Cashiers ring up, issue and print. Managers additionally void and read the
revenue reports.

This migration creates the groups only. Their *permissions* are assigned by the
post_migrate hook in billing.apps, because Django creates Permission rows from
its own post_migrate signal: a data migration runs before those rows exist, so
assigning permissions here would silently leave both groups empty.
"""

from django.db import migrations

CASHIER = "Cashier"
MANAGER = "Manager"


def create_groups(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    for name in (CASHIER, MANAGER):
        Group.objects.get_or_create(name=name)


def drop_groups(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Group.objects.filter(name__in=[CASHIER, MANAGER]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        # Keeps the billing migration graph linear. The groups do not need
        # billing's tables; their permissions are assigned post_migrate.
        ("billing", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(create_groups, drop_groups),
    ]