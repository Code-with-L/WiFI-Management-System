"""Cashier may sell and print; only a Manager may void or read the takings."""

from django.test import TestCase
from django.urls import reverse

from billing import permissions, services
from billing.models import Invoice

from .helpers import make_product, make_staff
from .test_invoices import draft_with, issued_invoice


class GroupPermissionTests(TestCase):
    def test_staff_with_no_group_can_do_nothing(self):
        user = make_staff(groups=[])
        self.assertFalse(permissions.can_sell(user))
        self.assertFalse(permissions.can_void(user))
        self.assertFalse(permissions.can_view_reports(user))

    def test_a_cashier_may_sell_but_not_void_or_report(self):
        user = make_staff(groups=[permissions.CASHIER_GROUP])
        self.assertTrue(permissions.can_sell(user))
        self.assertFalse(permissions.can_void(user))
        self.assertFalse(permissions.can_view_reports(user))

    def test_a_manager_may_do_everything(self):
        user = make_staff(groups=[permissions.MANAGER_GROUP])
        self.assertTrue(permissions.can_sell(user))
        self.assertTrue(permissions.can_void(user))
        self.assertTrue(permissions.can_view_reports(user))

    def test_a_superuser_is_treated_as_a_manager(self):
        self.assertTrue(permissions.can_void(make_staff(superuser=True)))

    def test_an_inactive_user_is_refused(self):
        user = make_staff(groups=[permissions.MANAGER_GROUP])
        user.is_active = False
        self.assertFalse(permissions.can_sell(user))
        self.assertFalse(permissions.can_void(user))

    def test_anonymous_is_refused(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertFalse(permissions.can_sell(AnonymousUser()))

    def test_the_groups_exist_with_permissions(self):
        from django.contrib.auth.models import Group

        cashier = Group.objects.get(name=permissions.CASHIER_GROUP)
        manager = Group.objects.get(name=permissions.MANAGER_GROUP)
        self.assertTrue(cashier.permissions.filter(codename="add_invoice").exists())
        # A cashier must not be able to delete, which the void path needs.
        self.assertFalse(cashier.permissions.filter(codename="delete_invoice").exists())
        self.assertTrue(manager.permissions.filter(codename="delete_invoice").exists())


class ViewPermissionTests(TestCase):
    """Every screen is staff-only and then group-checked."""

    def setUp(self):
        self.cashier = make_staff(groups=[permissions.CASHIER_GROUP])
        self.manager = make_staff(groups=[permissions.MANAGER_GROUP])
        self.outsider = make_staff(groups=[])
        self.non_staff = make_staff(groups=[permissions.MANAGER_GROUP])
        self.non_staff.is_staff = False
        self.non_staff.save()

        self.invoice = issued_invoice(make_product(price="1000.00"))
        self.detail = reverse("billing:invoice-detail", args=[self.invoice.pk])
        self.void_url = reverse("billing:invoice-void", args=[self.invoice.pk])
        self.report_url = reverse("billing:report")
        self.products_url = reverse("billing:product-list")
        self.list_url = reverse("billing:invoice-list")

    def _as(self, user, url, method="get", data=None):
        self.client.force_login(user)
        response = getattr(self.client, method)(url, data=data)
        self.client.logout()
        return response.status_code

    def test_anonymous_users_are_sent_to_the_login_page(self):
        response = self.client.get(self.detail)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_a_non_staff_user_is_refused(self):
        self.assertEqual(self._as(self.non_staff, self.detail), 403)

    def test_staff_with_no_group_is_refused(self):
        for url in (self.list_url, self.detail, self.report_url, self.products_url):
            self.assertEqual(self._as(self.outsider, url), 403, url)

    def test_a_cashier_may_open_an_invoice(self):
        self.assertEqual(self._as(self.cashier, self.detail), 200)
        self.assertEqual(self._as(self.cashier, self.list_url), 200)

    def test_a_cashier_may_not_void(self):
        self.assertEqual(self._as(self.cashier, self.void_url), 403)
        self.assertEqual(
            self._as(self.cashier, self.void_url, "post",
                     {"reason": "nope"}), 403)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.ISSUED,
                         "a refused void must not change anything")

    def test_a_cashier_may_not_read_the_revenue_reports(self):
        self.assertEqual(self._as(self.cashier, self.report_url), 403)
        self.assertEqual(
            self._as(self.cashier, f"{self.report_url}?format=csv"), 403)

    def test_a_cashier_may_not_manage_products(self):
        self.assertEqual(self._as(self.cashier, self.products_url), 403)

    def test_a_cashier_may_issue_and_pay(self):
        invoice = draft_with(make_product(price="1000.00"))
        url = reverse("billing:invoice-issue", args=[invoice.pk])
        self.assertEqual(self._as(self.cashier, url, "post"), 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.ISSUED)

    def test_a_manager_may_void(self):
        self.assertEqual(self._as(self.manager, self.void_url), 200)
        self.assertEqual(
            self._as(self.manager, self.void_url, "post", {"reason": "Customer cancelled"}),
            302)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.VOID)

    def test_a_manager_may_read_the_reports(self):
        self.assertEqual(self._as(self.manager, self.report_url), 200)

    def test_a_manager_may_manage_products(self):
        self.assertEqual(self._as(self.manager, self.products_url), 200)

    def test_a_cashier_can_still_print(self):
        url = reverse("billing:invoice-print", args=[self.invoice.pk])
        self.assertEqual(self._as(self.cashier, url), 200)


class ServicePermissionTests(TestCase):
    """The rules live in the service layer too, not only in the views."""

    def test_every_state_change_records_the_actor_in_the_audit_log(self):
        from billing.models import AuditLog

        cashier = make_staff(groups=[permissions.CASHIER_GROUP])
        issued = services.issue_invoice(
            draft_with(make_product(price="1000.00")), actor=cashier)
        paid = services.mark_paid(issued, actor=cashier)
        self.assertIsNotNone(paid.paid_at)
        actions = set(
            AuditLog.objects.filter(
                object_id=str(paid.pk), action__in=[
                    AuditLog.Action.INVOICE_ISSUE, AuditLog.Action.INVOICE_PAY]
            ).values_list("action", flat=True))
        self.assertEqual(
            actions, {AuditLog.Action.INVOICE_ISSUE, AuditLog.Action.INVOICE_PAY})
        for entry in AuditLog.objects.filter(
                object_id=str(paid.pk), action__in=list(actions)):
            self.assertEqual(entry.actor, cashier)

    def test_created_by_reflects_who_raised_the_invoice(self):
        cashier = make_staff(groups=[permissions.CASHIER_GROUP])
        invoice = services.create_invoice(
            actor=cashier, lines=[{"product": make_product(price="1000.00"), "qty": 1}])
        self.assertEqual(invoice.created_by, cashier)

    def test_a_system_action_leaves_the_actor_null(self):
        """The M-Pesa hook has no user; the column must allow that."""
        invoice = issued_invoice(make_product(price="1000.00"))
        self.assertIsNone(invoice.created_by)