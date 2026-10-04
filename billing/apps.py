from django.apps import AppConfig
from django.db.models.signals import post_migrate


def sync_permission_groups(sender, **kwargs):
    """Give the Cashier and Manager groups their permissions.

    This has to be a post_migrate hook rather than a data migration: Django
    creates Permission rows from its own post_migrate signal, so a migration that
    runs earlier finds no billing permissions to assign and quietly leaves two
    empty groups behind.
    """
    from django.contrib.auth.models import Group, Permission

    from .permissions import (
        CASHIER_GROUP,
        CASHIER_PERMISSIONS,
        MANAGER_GROUP,
        MANAGER_PERMISSIONS,
    )

    for name, codenames in ((CASHIER_GROUP, CASHIER_PERMISSIONS),
                            (MANAGER_GROUP, MANAGER_PERMISSIONS)):
        group, _created = Group.objects.get_or_create(name=name)
        wanted = Permission.objects.filter(
            content_type__app_label="billing", codename__in=codenames)
        group.permissions.set(wanted)


class BillingConfig(AppConfig):
    """Invoicing, receipts and sales reports.

    ready() wires two things: the M-Pesa receipt hook, which lives here rather
    than in the payments app so the payment integration stays a pure audit log and
    knows nothing about invoices; and the permission groups, which must wait until
    Django has finished creating permissions.
    """

    name = "billing"
    verbose_name = "Billing and invoicing"

    def ready(self):
        # Importing the module is what registers the receivers.
        from . import signals as _signals

        assert _signals is not None  # keep the import obviously intentional
        # Connected without a sender filter: post_migrate is emitted once per app
        # config, and filtering on our own config is easy to get wrong. The
        # receiver is idempotent, so the extra calls cost one query each.
        post_migrate.connect(
            sync_permission_groups, dispatch_uid="billing.permission_groups",
            weak=False)