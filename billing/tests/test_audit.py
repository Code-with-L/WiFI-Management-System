"""The audit trail: one entry per meaningful action, and nothing can edit it."""

from decimal import Decimal

from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from billing import permissions, services
from billing.models import AuditLog, Product

from .helpers import make_product, make_staff
from .test_invoices import draft_with, issued_invoice


def entries_for(obj):
    return AuditLog.objects.filter(
        object_type=obj.__class__.__name__.lower(), object_id=str(obj.pk))


class InvoiceAuditTests(TestCase):
    def setUp(self):
        self.staff = make_staff(superuser=True)
        self.product = make_product(name="Router", price="8000.00")

    def test_creating_an_invoice_is_recorded(self):
        invoice = draft_with(self.product, actor=self.staff)
        entry = entries_for(invoice).filter(
            action=AuditLog.Action.INVOICE_CREATE).first()
        self.assertIsNotNone(entry)
        self.assertEqual(entry.actor, self.staff)
        self.assertIn(invoice.number, entry.message)

    def test_issuing_is_recorded_with_the_amount(self):
        invoice = issued_invoice(self.product, actor=self.staff)
        entry = entries_for(invoice).filter(
            action=AuditLog.Action.INVOICE_ISSUE).latest("id")
        self.assertEqual(entry.actor, self.staff)
        self.assertIn("8000.00", entry.message)

    def test_paying_is_recorded(self):
        invoice = issued_invoice(self.product, actor=self.staff)
        services.mark_paid(invoice, actor=self.staff)
        self.assertTrue(entries_for(invoice).filter(
            action=AuditLog.Action.INVOICE_PAY).exists())

    def test_voiding_is_recorded_with_the_reason(self):
        invoice = issued_invoice(self.product, actor=self.staff)
        services.void_invoice(invoice, reason="Customer cancelled",
                              actor=self.staff)
        entry = entries_for(invoice).filter(
            action=AuditLog.Action.INVOICE_VOID).latest("id")
        self.assertEqual(entry.actor, self.staff)
        self.assertIn("Customer cancelled", entry.message)
        self.assertEqual(entry.changes["status"], {"from": "issued/paid", "to": "void"})

    def test_deleting_a_draft_is_recorded(self):
        invoice = draft_with(self.product, actor=self.staff)
        services.delete_draft(invoice, actor=self.staff)
        entry = AuditLog.objects.filter(
            action=AuditLog.Action.INVOICE_CREATE,
            message__contains="deleted").latest("id")
        self.assertEqual(entry.actor, self.staff)
        self.assertIn(invoice.number, entry.message)

    def test_the_history_reads_in_order_and_names_the_actor(self):
        invoice = issued_invoice(self.product, actor=self.staff)
        services.mark_paid(invoice, actor=self.staff)
        services.void_invoice(invoice, reason="Refund", actor=self.staff)
        history = list(entries_for(invoice))
        self.assertGreaterEqual(len(history), 4)
        stamps = [entry.created_at for entry in history]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        for entry in history:
            self.assertEqual(entry.actor, self.staff)


class ProductAuditTests(TestCase):
    def setUp(self):
        self.staff = make_staff(superuser=True)

    def test_creating_a_product_is_recorded(self):
        product = make_product(name="Cable", price="500.00")
        entry = entries_for(product).filter(
            action=AuditLog.Action.PRODUCT_CREATE).latest("id")
        self.assertIsNotNone(entry)
        self.assertIn("Cable", entry.message)

    def test_a_price_change_records_both_values(self):
        product = make_product(name="Cable", price="500.00")
        product.unit_price = Decimal("650.00")
        product.save()
        entry = entries_for(product).filter(
            action=AuditLog.Action.PRODUCT_UPDATE).latest("id")
        self.assertEqual(entry.changes["unit_price"], {"from": "500.00", "to": "650.00"})

    def test_a_name_change_is_recorded(self):
        product = make_product(name="Cable", price="500.00")
        product.name = "CAT6 Cable 5m"
        product.save()
        entry = entries_for(product).filter(
            action=AuditLog.Action.PRODUCT_UPDATE).latest("id")
        self.assertEqual(entry.changes["name"],
                         {"from": "Cable", "to": "CAT6 Cable 5m"})

    def test_a_stock_change_is_recorded(self):
        product = make_product(price="500.00", track_stock=True, stock_qty=5)
        product.stock_qty = 3
        product.save()
        entry = entries_for(product).filter(
            action=AuditLog.Action.PRODUCT_UPDATE).latest("id")
        self.assertEqual(entry.changes["stock_qty"], {"from": "5", "to": "3"})

    def test_an_unrelated_save_writes_no_entry(self):
        """A timestamp bump must not look like a business change."""
        product = make_product(price="500.00")
        before = entries_for(product).count()
        product.save()
        self.assertEqual(entries_for(product).count(), before)

    def test_deactivating_is_recorded(self):
        product = make_product(price="500.00")
        services.deactivate_product(product, actor=self.staff)
        entry = entries_for(product).filter(
            action=AuditLog.Action.PRODUCT_DEACTIVATE).latest("id")
        self.assertEqual(entry.changes["is_active"],
                         {"from": "active", "to": "inactive"})
        self.assertEqual(entry.actor, self.staff)

    def test_deactivating_twice_records_once(self):
        product = make_product(price="500.00")
        services.deactivate_product(product, actor=self.staff)
        services.deactivate_product(product, actor=self.staff)
        self.assertEqual(
            entries_for(product).filter(
                action=AuditLog.Action.PRODUCT_DEACTIVATE).count(), 1)


class AuditAdminTests(TestCase):
    """Read-only: there is no add, change or delete path, in admin or in code."""

    def setUp(self):
        self.manager = make_staff(groups=[permissions.MANAGER_GROUP])
        self.client.force_login(self.manager)
        self.product = make_product(price="100.00")
        self.entry = entries_for(self.product).latest("id")

    def test_the_manager_can_read_the_audit_log(self):
        response = self.client.get(reverse("admin:billing_auditlog_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Product created")

    def test_an_entry_cannot_be_added_by_hand(self):
        response = self.client.get(reverse("admin:billing_auditlog_add"))
        self.assertIn(response.status_code, (403, 302))

    def test_an_entry_cannot_be_edited(self):
        """Renders read-only (200) because a manager holds view_auditlog.

        What matters is that a POST changes nothing.
        """
        url = reverse("admin:billing_auditlog_change", args=[self.entry.pk])
        self.client.get(url)
        self.client.post(url, {"action": "Something else", "message": "rewritten"},
                         follow=True)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.action, AuditLog.Action.PRODUCT_CREATE)
        self.assertNotEqual(self.entry.message, "rewritten")

    def test_an_entry_cannot_be_deleted(self):
        url = reverse("admin:billing_auditlog_delete", args=[self.entry.pk])
        self.client.post(url, {"post": "yes"}, follow=True)
        self.assertTrue(AuditLog.objects.filter(pk=self.entry.pk).exists())

    def test_a_cashier_cannot_read_the_audit_log(self):
        self.client.logout()
        self.client.force_login(make_staff(groups=[permissions.CASHIER_GROUP]))
        response = self.client.get(reverse("admin:billing_auditlog_changelist"))
        self.assertEqual(response.status_code, 403)

    def test_the_model_exposes_no_update_or_delete_helper(self):
        """Belt and braces: nothing in the app should be able to rewrite history."""
        source = (
            __import__("pathlib").Path("billing/models.py").read_text(encoding="utf-8")
        )
        for forbidden in ("def update(", "def delete("):
            self.assertNotIn(forbidden, source.split("class AuditLog", 1)[1],
                             "AuditLog must not offer a mutation method")


class ProductAdminTests(TestCase):
    def setUp(self):
        self.manager = make_staff(groups=[permissions.MANAGER_GROUP])
        self.client.force_login(self.manager)
        self.product = make_product(name="Router", price="8000.00")

    def test_a_manager_can_create_and_search_products(self):
        changelist = self.client.get(reverse("admin:billing_product_changelist"))
        self.assertEqual(changelist.status_code, 200)
        found = self.client.get(
            reverse("admin:billing_product_changelist"), {"q": "Router"})
        self.assertContains(found, "Router")

    def test_a_product_on_an_invoice_cannot_be_deleted(self):
        issued_invoice(self.product)
        url = reverse("admin:billing_product_delete", args=[self.product.pk])
        self.client.post(url, {"post": "yes"}, follow=True)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_an_unused_product_can_be_deleted(self):
        spare = make_product(name="Spare cable", price="100.00")
        url = reverse("admin:billing_product_delete", args=[spare.pk])
        self.client.post(url, {"post": "yes"}, follow=True)
        self.assertFalse(Product.objects.filter(pk=spare.pk).exists())

    def test_the_deactivate_action_does_not_delete(self):
        self.client.post(
            reverse("admin:billing_product_changelist"),
            {"action": "deactivate_selected", "_selected_action": [str(self.product.pk)]},
            follow=True)
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())


class GroupSetupTests(TestCase):
    def test_both_groups_exist_after_migrate(self):
        for name in (permissions.CASHIER_GROUP, permissions.MANAGER_GROUP):
            self.assertTrue(Group.objects.filter(name=name).exists(), name)

    def test_the_post_migrate_hook_is_idempotent(self):
        from billing.apps import sync_permission_groups

        sync_permission_groups(sender=None)
        sync_permission_groups(sender=None)
        cashier = Group.objects.get(name=permissions.CASHIER_GROUP)
        self.assertEqual(
            cashier.permissions.count(), len(permissions.CASHIER_PERMISSIONS))