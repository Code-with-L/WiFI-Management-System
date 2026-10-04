"""Who may do what.

Two groups, created by a data migration:

* **Cashier** - rings up and prints counter sales, and issues invoices.
* **Manager** - everything, including voiding and the revenue reports.

Superusers always pass. A user with neither group can see the admin but not any
billing screen: `is_staff` alone is not enough, because "can see the admin" and
"can see the takings" are different permissions.
"""

from functools import wraps

from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse

CASHIER_GROUP = "Cashier"
MANAGER_GROUP = "Manager"

# Group -> what it grants. Bare codenames, which is what
# Permission.objects.filter(codename=...) matches on. Kept as data so the
# post_migrate hook and the tests agree on one list.
CASHIER_PERMISSIONS = (
    "add_invoice",
    "change_invoice",
    "view_invoice",
    "view_product",
)
MANAGER_PERMISSIONS = CASHIER_PERMISSIONS + (
    "delete_invoice",  # drafts only; the guard is in services.delete_draft
    "add_product",
    "change_product",
    # A product with no invoice lines may be removed; one that has been sold
    # cannot, and ProductAdmin refuses. See that class.
    "delete_product",
    "view_auditlog",
    "view_printlog",
)


def _in_group(user, name: str) -> bool:
    if not user.is_authenticated or not user.is_active:
        return False
    return user.groups.filter(name=name).exists()


def is_manager(user) -> bool:
    return bool(user.is_superuser or _in_group(user, MANAGER_GROUP))


def is_cashier(user) -> bool:
    return bool(is_manager(user) or _in_group(user, CASHIER_GROUP))


def can_sell(user) -> bool:
    """Create, edit, issue and print invoices."""
    return is_cashier(user)


def can_void(user) -> bool:
    """Voiding is a manager-only action: it cancels a document already given out."""
    return is_manager(user)


def can_view_reports(user) -> bool:
    """Revenue reports show the whole business, so cashiers are kept out."""
    return is_manager(user)


def can_manage_products(user) -> bool:
    return is_manager(user)


def require(check, message="You do not have permission to do that."):
    """View decorator: redirect staff-without-the-right to the admin index.

    Anonymous users are sent to the login page, matching the dashboard's own
    behaviour, so the billing screens are never a way around the admin login.
    """

    def decorator(view):
        @wraps(view)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect(f"{reverse('admin:login')}?next={request.path}")
            if not request.user.is_active or not request.user.is_staff:
                raise PermissionDenied(message)
            if not check(request.user):
                raise PermissionDenied(message)
            return view(request, *args, **kwargs)

        return _wrapped

    return decorator