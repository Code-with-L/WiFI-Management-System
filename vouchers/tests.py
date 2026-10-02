from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from packages.models import Package

from .models import Voucher, generate_voucher_code
from .services import generate_unique_codes, generate_vouchers


def make_package(**overrides):
    defaults = {
        "name": "Test Package",
        "price": Decimal("100.00"),
        "duration_minutes": 60,
        "speed_down_kbps": 2000,
        "speed_up_kbps": 1000,
    }
    defaults.update(overrides)
    return Package.objects.create(**defaults)


class GenerateVoucherCodeTests(SimpleTestCase):
    """Codes are bearer tokens, so they must be long and hard to misread."""

    def test_length_is_eight(self):
        self.assertEqual(len(generate_voucher_code()), 8)

    def test_uses_only_the_unambiguous_alphabet(self):
        forbidden = set("01OILZB")  # the glyph pairs we deliberately drop
        for _ in range(500):
            code = generate_voucher_code()
            self.assertFalse(set(code) & forbidden, f"{code} contains a forbidden character")
            self.assertEqual(code, code.upper())

    def test_codes_are_random(self):
        codes = {generate_voucher_code() for _ in range(200)}
        # 24^8 possibilities: 200 draws colliding into <200 values is implausible.
        self.assertGreater(len(codes), 190)


class VoucherModelTests(TestCase):
    def setUp(self):
        self.package = make_package()

    def test_code_is_generated_and_unique(self):
        vouchers = [Voucher.objects.create(package=self.package) for _ in range(20)]
        codes = {voucher.code for voucher in vouchers}
        self.assertEqual(len(codes), 20)
        for voucher in vouchers:
            self.assertEqual(len(voucher.code), 8)

    def test_str_is_the_code(self):
        voucher = Voucher.objects.create(package=self.package)
        self.assertEqual(str(voucher), voucher.code)

    def test_defaults(self):
        voucher = Voucher.objects.create(package=self.package)
        self.assertEqual(voucher.status, Voucher.Status.UNUSED)
        self.assertIsNone(voucher.customer)
        self.assertIsNone(voucher.activated_at)
        self.assertIsNone(voucher.expires_at)
        self.assertTrue(voucher.is_usable)

    def test_code_is_uppercased_on_save(self):
        voucher = Voucher.objects.create(package=self.package, code="abc3defg")
        voucher.refresh_from_db()
        self.assertEqual(voucher.code, "ABC3DEFG")

    def test_is_expired(self):
        voucher = Voucher.objects.create(package=self.package)
        self.assertFalse(voucher.is_expired)

        voucher.expires_at = timezone.now() - timedelta(minutes=1)
        voucher.save()
        self.assertTrue(voucher.is_expired)
        self.assertFalse(voucher.is_usable)

    def test_revoke(self):
        voucher = Voucher.objects.create(package=self.package)
        voucher.revoke()
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, Voucher.Status.REVOKED)
        self.assertFalse(voucher.is_usable)


class BulkGenerationTests(TestCase):
    def setUp(self):
        self.package = make_package()

    def test_generate_unique_codes_avoids_existing_codes(self):
        existing = {generate_voucher_code() for _ in range(5)}
        for code in existing:
            Voucher.objects.create(code=code, package=self.package)

        codes = generate_unique_codes(50)
        self.assertEqual(len(codes), 50)
        self.assertEqual(len(set(codes)), 50)
        self.assertFalse(set(codes) & existing)

    def test_generate_vouchers_persists_a_tagged_batch(self):
        codes = generate_vouchers(self.package, quantity=25)

        self.assertEqual(len(codes), 25)
        vouchers = list(Voucher.objects.all())
        self.assertEqual(len(vouchers), 25)

        batch_ids = {voucher.batch_id for voucher in vouchers}
        self.assertEqual(len(batch_ids), 1)
        self.assertEqual(Voucher.objects.filter(batch_id=batch_ids.pop()).count(), 25)
        for voucher in vouchers:
            self.assertEqual(voucher.status, Voucher.Status.UNUSED)
            self.assertEqual(voucher.package, self.package)
            self.assertIsNone(voucher.expires_at)

    def test_generate_vouchers_can_set_absolute_expiry(self):
        generate_vouchers(self.package, quantity=3, valid_for_days=7)
        for voucher in Voucher.objects.all():
            self.assertIsNotNone(voucher.expires_at)
            self.assertGreater(voucher.expires_at, timezone.now())

    def test_quantity_must_be_positive(self):
        with self.assertRaises(ValueError):
            generate_vouchers(self.package, quantity=0)


class VoucherAdminTests(TestCase):
    def setUp(self):
        User.objects.create_superuser(username="boss", password="pw", email="boss@example.com")
        self.client.login(username="boss", password="pw")
        self.package = make_package()

    def test_bulk_generation_page_renders(self):
        response = self.client.get(reverse("admin:vouchers_voucher_generate"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Generate vouchers in bulk")

    def test_bulk_generation_creates_vouchers(self):
        url = reverse("admin:vouchers_voucher_generate")
        response = self.client.post(
            url, {"package": self.package.pk, "quantity": "10", "valid_for_days": "0"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Voucher.objects.count(), 10)
        self.assertEqual(Voucher.objects.values("batch_id").distinct().count(), 1)

    def test_bulk_generation_rejects_bad_quantity(self):
        url = reverse("admin:vouchers_voucher_generate")
        response = self.client.post(
            url, {"package": self.package.pk, "quantity": "0", "valid_for_days": "0"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Voucher.objects.count(), 0)

    def test_inactive_packages_cannot_be_chosen(self):
        self.package.is_active = False
        self.package.save()
        url = reverse("admin:vouchers_voucher_generate")
        response = self.client.post(
            url, {"package": self.package.pk, "quantity": "5", "valid_for_days": "0"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Voucher.objects.count(), 0)

    def test_revoke_action(self):
        vouchers = [Voucher.objects.create(package=self.package) for _ in range(3)]
        url = reverse("admin:vouchers_voucher_changelist")
        response = self.client.post(
            url,
            {"action": "revoke_vouchers", "_selected_action": [v.pk for v in vouchers]},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Voucher.objects.filter(status=Voucher.Status.REVOKED).count(), 3)

    def test_bulk_action_redirects_to_the_generation_page(self):
        voucher = Voucher.objects.create(package=self.package)
        url = reverse("admin:vouchers_voucher_changelist")
        response = self.client.post(
            url,
            {"action": "generate_vouchers_bulk", "_selected_action": [voucher.pk]},
        )
        self.assertRedirects(response, reverse("admin:vouchers_voucher_generate"))