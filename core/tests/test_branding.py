"""Tests for the per-install BusinessProfile.

Three properties matter most and each has its own section:

* **singleton** - one install, one row, enforced by a pinned primary key so a
  race cannot produce two identities.
* **precedence** - the row wins over the environment, and the environment wins
  over the built-in default, so a fresh install is never blank.
* **escaping** - branding is stored user input that reaches the portal, printed
  invoices and the admin, so nothing may be marked safe.

Also covered: the cache and its invalidation, the validators, and the
Manager-only admin rule.
"""

import tempfile
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db import IntegrityError
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from billing import conf
from core import branding
from core.models import BusinessProfile

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def png_upload(name="logo.png", size_pad=0):
    """A real 1x1 PNG, optionally padded so the size validator has something to measure."""
    return SimpleUploadedFile(
        name,
        PNG_1X1 + (b"\x00" * size_pad),
        content_type="image/png",
    )


def make_profile(**overrides):
    """Create or update the singleton, whichever is needed.

    Most tests cannot simply `create()`: `core.migrations.0002_seed_business_profile`
    runs during test database creation, so a row already exists and a second
    `create()` collides with the pinned primary key. That collision is the
    singleton working as designed, not a test problem, so the helper updates in
    place instead. Pass `_remove=True` to drop the row entirely, for the tests
    that need to exercise the "no profile yet" path.
    """
    cache.clear()
    if overrides.pop("_remove", False):
        BusinessProfile.objects.all().delete()
        cache.clear()
        return None
    defaults = {"business_name": "Acme Wifi"}
    defaults.update(overrides)
    profile = BusinessProfile.objects.filter(pk=BusinessProfile.SINGLETON_PK).first()
    if profile is None:
        profile = BusinessProfile.objects.create(**defaults)
    else:
        for field, value in defaults.items():
            setattr(profile, field, value)
        profile.save()
    cache.clear()
    return profile


class BusinessProfileSingletonTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_saving_without_a_pk_pins_it_to_one(self):
        profile = make_profile(business_name="Acme Wifi")
        self.assertEqual(profile.pk, BusinessProfile.SINGLETON_PK)

    def test_a_second_row_is_impossible(self):
        make_profile(business_name="First")
        with self.assertRaises(IntegrityError):
            # A raw create with the pinned pk, because make_profile() would
            # update in place. The duplicate primary key *is* the guard: two
            # identities in one install is not a state this model can reach.
            BusinessProfile.objects.create(
                pk=BusinessProfile.SINGLETON_PK, business_name="Second"
            )

    def test_str_is_the_business_name(self):
        profile = make_profile(business_name="Nakuru Hotspot")
        self.assertEqual(str(profile), "Nakuru Hotspot")

    def test_deleting_is_refused(self):
        """There is no useful "no profile" state: it would look like the brand vanished."""
        profile = make_profile(business_name="Acme")
        with self.assertRaises(ValidationError):
            profile.delete()

    def test_load_creates_the_row_when_absent(self):
        with override_settings(BILLING_BUSINESS_NAME="From The Environment"):
            make_profile(_remove=True)
            cache.clear()
            profile = BusinessProfile.load()
        self.assertEqual(profile.business_name, "From The Environment")

    def test_load_returns_the_existing_row_rather_than_replacing_it(self):
        existing = make_profile(business_name="Chosen In The Admin")
        with override_settings(BILLING_BUSINESS_NAME="From The Environment"):
            cache.clear()
            self.assertEqual(BusinessProfile.load().pk, existing.pk)
        self.assertEqual(BusinessProfile.objects.count(), 1)


class BusinessProfileValidatorTests(TestCase):
    def test_hex_colour_accepts_both_lengths(self):
        for value in ("#fff", "#146b3a", "#ABCDEF", "#0af"):
            with self.subTest(value=value):
                self.assertIsNone(branding.validate_hex_colour(value))

    def test_hex_colour_rejects_anything_else(self):
        for value in ("146b3a", "#12345", "red", "#146b3;", "rgb(1,2,3)", ""):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    branding.validate_hex_colour(value)

    def test_a_colour_reaching_a_template_cannot_inject_css(self):
        """Two layers stop a colour becoming CSS.

        The column is `varchar(7)`, so a long injection string cannot even be
        stored, and the field validator rejects anything that is not a hex
        triple. Both are asserted, because either alone would be a weaker
        guarantee than it looks.
        """
        from django.db import DataError, transaction

        hostile = "#fff;} body{display:none"
        # Layer 1: the database column refuses it outright. Wrapped in atomic
        # because a DataError leaves the test's transaction unusable otherwise.
        with self.assertRaises(DataError):
            with transaction.atomic():
                BusinessProfile.objects.filter(pk=1).update(primary_colour=hostile)

        # Layer 2: a short-but-invalid value passes the column and is caught by
        # full_clean(), which is what the admin form runs.
        profile = BusinessProfile.objects.get(pk=1)
        profile.primary_colour = "red;"
        with self.assertRaises(ValidationError):
            profile.full_clean()

    def test_logo_size_limit_is_enforced(self):
        small = png_upload(size_pad=10)
        small.size = 10
        branding.validate_logo_size(limit_bytes=1000)(small)

        big = png_upload(size_pad=5000)
        big.size = 5000
        with self.assertRaises(ValidationError) as caught:
            branding.validate_logo_size(limit_bytes=1000)(big)
        self.assertIn("smaller", str(caught.exception))

    def test_logo_size_message_is_human_readable(self):
        upload = png_upload()
        upload.size = 5 * 1024 * 1024
        with self.assertRaises(ValidationError) as caught:
            branding.validate_logo_size(limit_bytes=512 * 1024)(upload)
        self.assertIn("512 KB", str(caught.exception))

    def test_logo_size_limit_reads_settings(self):
        upload = png_upload()
        upload.size = 1000
        with override_settings(BRANDING_LOGO_MAX_BYTES=500):
            with self.assertRaises(ValidationError):
                branding.validate_logo_size()(upload)

    def test_an_svg_containing_script_is_refused(self):
        payload = SimpleUploadedFile(
            "logo.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            content_type="image/svg+xml",
        )
        with self.assertRaises(ValidationError) as caught:
            branding.check_svg_is_inert(payload)
        self.assertIn("script", str(caught.exception).lower())

    def test_an_svg_with_an_event_handler_is_refused(self):
        payload = SimpleUploadedFile(
            "logo.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect onload="x()"/></svg>',
            content_type="image/svg+xml",
        )
        with self.assertRaises(ValidationError):
            branding.check_svg_is_inert(payload)

    def test_a_plain_svg_is_allowed(self):
        payload = SimpleUploadedFile(
            "logo.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10"/></svg>',
            content_type="image/svg+xml",
        )
        branding.check_svg_is_inert(payload)  # must not raise

    def test_the_svg_check_leaves_the_file_pointer_alone(self):
        payload = SimpleUploadedFile("logo.svg", b"<svg></svg>", content_type="image/svg+xml")
        branding.check_svg_is_inert(payload)
        self.assertEqual(payload.tell(), 0)

    def test_a_png_is_not_sniffed_as_svg(self):
        branding.check_svg_is_inert(png_upload())

    def test_support_phone_and_kra_pin_validation(self):
        self.assertIsNone(branding.validate_support_phone("+254 712 345 678"))
        self.assertIsNone(branding.validate_support_phone("0712345678"))
        with self.assertRaises(ValidationError):
            branding.validate_support_phone("call us")
        self.assertIsNone(branding.validate_kra_pin("P051234567X"))
        with self.assertRaises(ValidationError):
            branding.validate_kra_pin("no")


class BusinessProfilePrecedenceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        make_profile(_remove=True)
        cache.clear()

    def test_the_profile_row_overrides_settings(self):
        make_profile(business_name="Chosen In The Admin")
        with override_settings(BILLING_BUSINESS_NAME="From The Environment"):
            self.assertEqual(branding.business_name(), "Chosen In The Admin")

    def test_settings_are_used_when_there_is_no_row(self):
        with override_settings(BILLING_BUSINESS_NAME="From The Environment"):
            self.assertEqual(branding.business_name(), "From The Environment")

    def test_the_built_in_default_is_the_last_resort(self):
        with override_settings(BILLING_BUSINESS_NAME=""):
            self.assertEqual(branding.business_name(), "Wi-Fi Hotspot")

    def test_a_blank_profile_field_falls_through_to_the_environment(self):
        make_profile(business_name="Acme", support_phone="")
        with override_settings(BILLING_PHONE="0700 000 000"):
            self.assertEqual(branding.profile_value("support_phone", ""), "0700 000 000")

    def test_the_colour_always_looks_like_a_colour(self):
        """An env value is not validated by the field, so guard it here."""
        with override_settings(BRANDING_PRIMARY_COLOUR="javascript:alert(1)"):
            self.assertEqual(branding.primary_colour(), branding.DEFAULT_COLOUR)

    def test_env_defaults_cover_every_branding_field(self):
        defaults = branding.env_defaults()
        for field in (
            "business_name", "primary_colour", "support_phone", "address",
            "kra_pin", "currency_label", "welcome_en", "welcome_sw",
            "invoice_footer", "portal_domain",
        ):
            self.assertIn(field, defaults)

    def test_billing_conf_reads_through_to_the_profile(self):
        make_profile(
            business_name="Nakuru Hotspot",
            support_phone="+254 711 111 111",
            address=" Kenyatta Street",
            kra_pin="P099999999X",
            invoice_footer="Pay before 10pm.",
            currency_label="Ksh",
        )
        self.assertEqual(conf.business_name(), "Nakuru Hotspot")
        self.assertEqual(conf.phone(), "+254 711 111 111")
        self.assertEqual(conf.address(), " Kenyatta Street")
        self.assertEqual(conf.kra_pin(), "P099999999X")
        self.assertEqual(conf.footer_note(), "Pay before 10pm.")
        self.assertEqual(conf.currency_label(), "Ksh")

    def test_alert_prefix_identifies_the_shop(self):
        make_profile(business_name="Acme Wifi")
        self.assertEqual(conf.alert_prefix(), "[Acme Wifi]")


class BusinessProfileCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        make_profile(_remove=True)

    def test_the_profile_is_cached(self):
        make_profile(business_name="Acme")
        cache.clear()
        first = branding.get_profile()
        # Prove the row is not being re-read: a direct DB change is not visible
        # until the cache is dropped.
        BusinessProfile.objects.filter(pk=first.pk).update(business_name="Changed")
        self.assertEqual(branding.get_profile().business_name, "Acme")
        branding.invalidate_cache()
        self.assertEqual(branding.get_profile().business_name, "Changed")

    def test_saving_invalidates_the_cache(self):
        make_profile(business_name="Acme")
        self.assertEqual(branding.get_profile().business_name, "Acme")
        profile = BusinessProfile.objects.get()
        profile.business_name = "Renamed"
        profile.save()
        self.assertEqual(
            branding.get_profile().business_name, "Renamed",
            "a save must be visible immediately, not after the cache TTL",
        )

    def test_deleting_invalidates_the_cache(self):
        profile = make_profile(business_name="Acme")
        branding.get_profile()
        BusinessProfile.objects.filter(pk=profile.pk).delete()
        self.assertIsNone(branding.get_profile())

    def test_a_miss_is_cached_briefly_and_returns_none(self):
        self.assertIsNone(branding.get_profile())
        self.assertIsNone(branding.get_profile())

    def test_a_database_error_falls_back_rather_than_raising(self):
        """Branding must never take a payment page down."""
        from django.db import Error as DatabaseError

        profile = make_profile(business_name="Acme")
        cache.clear()
        original = BusinessProfile.objects.first

        def explode(*args, **kwargs):
            raise DatabaseError("connection refused")

        BusinessProfile.objects.first = explode
        try:
            self.assertIsNone(branding.get_profile())
        finally:
            BusinessProfile.objects.first = original
        self.assertIsNotNone(profile.pk)


class BusinessProfileAdminTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        for name in ("Cashier", "Manager"):
            Group.objects.get_or_create(name=name)
        self.changelist = reverse("admin:core_businessprofile_changelist")
        self.change_url = reverse("admin:core_businessprofile_change", args=[1])

    def test_a_manager_may_change_the_branding(self):
        manager = User.objects.create_user(
            username="mgr", password="pw-12345678", is_staff=True
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        self.client.force_login(manager)
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)

    def test_a_cashier_sees_the_branding_read_only(self):
        """Read-only, not 403.

        A cashier knowing the support phone number is useful; a cashier renaming
        the shop is not. Django's admin already does the right thing here: with
        `has_change_permission` False and `has_view_permission` True it renders
        the object without any save control. What matters is that a POST cannot
        change anything, so that is what is asserted.
        """
        make_profile(business_name="Acme Wifi")
        cashier = User.objects.create_user(
            username="cash", password="pw-12345678", is_staff=True
        )
        cashier.groups.add(Group.objects.get(name="Cashier"))
        self.client.force_login(cashier)

        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="_save"')

        # And the important half: a direct POST changes nothing.
        self.client.post(self.change_url, {
            "business_name": "Hijacked By Cashier",
            "primary_colour": "#000000",
            "currency_label": "KES",
        })
        self.assertEqual(
            BusinessProfile.objects.get(pk=1).business_name, "Acme Wifi",
            "a cashier POST must not be able to change the branding",
        )

    def test_a_manager_can_save_a_change(self):
        make_profile(business_name="Acme Wifi")
        manager = User.objects.create_user(
            username="mgr2", password="pw-12345678", is_staff=True
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        self.client.force_login(manager)

        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="_save"')

        self.client.post(self.change_url, {
            "business_name": "Renamed By Manager",
            "primary_colour": "#112233",
            "support_phone": "",
            "address": "",
            "kra_pin": "",
            "currency_label": "KES",
            "welcome_en": "",
            "welcome_sw": "",
            "invoice_footer": "",
            "portal_domain": "",
        })
        self.assertEqual(
            BusinessProfile.objects.get(pk=1).business_name, "Renamed By Manager"
        )

    def test_a_staff_user_with_no_group_gets_a_read_only_page(self):
        make_profile(business_name="Acme Wifi")
        staff = User.objects.create_user(
            username="nobody", password="pw-12345678", is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="_save"')

    def test_a_cashier_may_view_it(self):
        """A cashier can read the branding, just not change it.

        Uses the change URL rather than the admin's separate `_view` route:
        `has_view_permission` is overridden here, and Django only registers the
        `_view` route when that returns true for its sentinel request, so the
        route legitimately does not exist. The change URL renders read-only,
        which is the behaviour under test anyway.
        """
        make_profile(business_name="Acme Wifi")
        cashier = User.objects.create_user(
            username="cash2", password="pw-12345678", is_staff=True
        )
        cashier.groups.add(Group.objects.get(name="Cashier"))
        self.client.force_login(cashier)
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Acme Wifi")
        self.assertNotContains(response, 'name="_save"')

    def test_a_superuser_may_change_it(self):
        root = User.objects.create_superuser(
            username="root", password="pw-12345678", email="root@example.com"
        )
        self.client.force_login(root)
        self.assertEqual(self.client.get(self.change_url).status_code, 200)

    def test_adding_is_refused(self):
        """One row, pinned pk: the add view is not a route anyone needs."""
        make_profile(business_name="Acme Wifi")
        root = User.objects.create_superuser(
            username="root2", password="pw-12345678", email="root2@example.com"
        )
        self.client.force_login(root)
        self.assertEqual(self.client.get(reverse("admin:core_businessprofile_add")).status_code, 403)
        self.assertEqual(BusinessProfile.objects.count(), 1)

    def test_deleting_is_not_offered(self):
        root = User.objects.create_superuser(
            username="root3", password="pw-12345678", email="root3@example.com"
        )
        make_profile(business_name="Acme")
        self.client.force_login(root)
        response = self.client.get(self.change_url)
        self.assertNotContains(response, "deletelink")

    def test_the_changelist_redirects_to_the_single_row(self):
        root = User.objects.create_superuser(
            username="root4", password="pw-12345678", email="root4@example.com"
        )
        make_profile(business_name="Acme")
        self.client.force_login(root)
        response = self.client.get(self.changelist)
        self.assertRedirects(response, self.change_url)

    def test_saving_through_the_admin_pins_the_pk(self):
        root = User.objects.create_superuser(
            username="root5", password="pw-12345678", email="root5@example.com"
        )
        make_profile(business_name="Acme")
        self.client.force_login(root)
        response = self.client.post(self.change_url, {
            "business_name": "Renamed Ltd",
            "primary_colour": "#123456",
            "support_phone": "",
            "address": "",
            "kra_pin": "",
            "currency_label": "KES",
            "welcome_en": "Hello",
            "welcome_sw": "Habari",
            "invoice_footer": "",
            "portal_domain": "wifi.example.co.ke",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(BusinessProfile.objects.count(), 1)
        self.assertEqual(
            BusinessProfile.objects.get().business_name, "Renamed Ltd"
        )


class AdminBrandingTests(TestCase):
    def test_the_admin_site_is_titled_with_the_business_name(self):
        from django.contrib import admin

        with override_settings(BILLING_BUSINESS_NAME="Nakuru Hotspot"):
            make_profile(_remove=True)
            cache.clear()
            root = User.objects.create_superuser(
                username="root6", password="pw-12345678", email="r6@example.com"
            )
            self.client.force_login(root)
            response = self.client.get(reverse("admin:index"))
        self.assertContains(response, "Nakuru Hotspot administration")
        self.assertNotContains(response, "Django administration")
        self.assertIsNotNone(admin.site.site_header)


class BrandingEscapingTests(TestCase):
    """Branding is stored user input that reaches the portal and printed invoices."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.hostile = 'Acme <script>alert(1)</script> "quoted" & co'

    def test_the_portal_header_escapes_the_business_name(self):
        from django.test import Client

        make_profile(_remove=True)
        make_profile(business_name=self.hostile)
        response = Client().get(reverse("portal:packages"))
        html = response.content.decode()
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_the_portal_header_escapes_the_support_phone(self):
        from django.test import Client

        make_profile(_remove=True)
        make_profile(            business_name="Acme", support_phone='"><script>alert(1)</script>'
        )
        response = Client().get(reverse("portal:packages"))
        html = response.content.decode()
        self.assertNotIn('<script>alert(1)</script>', html)

    def test_the_print_page_escapes_the_business_name(self):
        from billing.tests.helpers import make_product
        from billing import services as billing_services

        make_profile(_remove=True)
        make_profile(            business_name=self.hostile,
            address="Line <b>one</b>",
            invoice_footer="Thanks <i>now</i>",
        )
        product = make_product(price="100.00")
        invoice = billing_services.create_invoice(lines=[
            {"product": product, "qty": 1, "unit_price": "100.00"},
        ])
        billing_services.issue_invoice(invoice)

        manager = User.objects.create_superuser(
            username="printboss", password="pw-12345678", email="p@example.com"
        )
        self.client.force_login(manager)
        response = self.client.get(reverse("billing:invoice-print", args=[invoice.pk]))
        html = response.content.decode()
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("Line <b>one</b>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_the_colour_reaches_the_page_only_as_a_valid_hex(self):
        from django.test import Client

        make_profile(_remove=True)
        make_profile(business_name="Acme", primary_colour="#0af")
        response = Client().get(reverse("portal:packages"))
        html = response.content.decode()
        self.assertIn("--brand: #0af", html)

    def test_a_logo_filename_cannot_break_the_img_tag(self):
        """`src` is autoescaped, so a quote in the filename cannot escape the attribute."""
        from django.test import Client

        make_profile(_remove=True)
        cache.clear()
        profile = make_profile(business_name="Acme")
        profile.logo = 'branding/evil" onerror="alert(1)'
        profile.save()
        response = Client().get(reverse("portal:packages"))
        html = response.content.decode()
        self.assertNotIn('onerror="alert(1)"', html)


class ContextProcessorTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        make_profile(_remove=True)
        cache.clear()

    def test_flattened_values_are_always_populated(self):
        """Templates read these, so they must work with no row present."""
        from django.test import RequestFactory

        from core.context_processors import business as business_processor

        request = RequestFactory().get("/")
        context = business_processor(request)
        for key in ("business_name", "business_colour", "currency_label"):
            self.assertTrue(str(context[key]), f"{key} must never be empty")

    def test_the_profile_is_exposed_as_business(self):
        from django.test import RequestFactory

        from core.context_processors import business as business_processor

        make_profile(business_name="Exposed Ltd")
        context = business_processor(RequestFactory().get("/"))
        self.assertEqual(context["business"].business_name, "Exposed Ltd")

    def test_welcome_copy_follows_the_visitor_language(self):
        from portal.context_processors import welcome_copy

        make_profile(
            welcome_en="Welcome to the shop", welcome_sw="Karibu dukani"
        )
        self.assertEqual(welcome_copy("en"), "Welcome to the shop")
        self.assertEqual(welcome_copy("sw"), "Karibu dukani")

    def test_welcome_copy_falls_back_to_the_other_language(self):
        from portal.context_processors import welcome_copy

        make_profile(welcome_en="Only English")
        self.assertEqual(
            welcome_copy("sw"), "Only English",
            "showing one language beats showing nothing",
        )

    def test_welcome_copy_is_empty_when_neither_is_set(self):
        from portal.context_processors import welcome_copy

        make_profile(welcome_en="", welcome_sw="")
        self.assertEqual(welcome_copy("en"), "")


class PillowDependencyTests(TestCase):
    """ImageField cannot even load without Pillow.

    Worth an explicit test: Pillow was once only installed by hand inside a
    running container, so the app worked locally and failed on the first fresh
    build with `fields.E210 Cannot use ImageField because Pillow is not
    installed` -- which stopped the container before it served anything.
    """

    def test_pillow_is_installed(self):
        import PIL

        self.assertTrue(PIL.__version__, "Pillow must expose a version")

    def test_pillow_is_a_declared_dependency(self):
        from pathlib import Path

        requirements = Path(__file__).resolve().parents[2] / "requirements.txt"
        text = requirements.read_text(encoding="utf-8")
        self.assertIn("Pillow", text)
        # Pinned, like everything else in that file.
        self.assertRegex(text, r"(?m)^Pillow==[\d.]+$")

    def test_the_image_field_is_usable(self):
        """Exercises the code path that needs Pillow: validating an upload."""
        profile = make_profile(business_name="Acme", logo=None)
        with tempfile.TemporaryDirectory() as media:
            with self.settings(MEDIA_ROOT=media):
                profile.logo.save(
                    "logo.png",
                    SimpleUploadedFile("logo.png", PNG_1X1, content_type="image/png"),
                    save=True,
                )
                self.assertTrue(profile.logo.storage.exists(profile.logo.name))


class LogoUrlTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # A previously-run test in this class may have left a logo attached;
        # make_profile only touches the fields it is handed, so clear it here.
        make_profile(business_name="Acme", logo=None)

    def test_logo_url_is_empty_when_there_is_no_logo(self):
        self.assertEqual(conf.logo_url(), "")

    def test_logo_url_is_empty_with_no_profile_row(self):
        make_profile(_remove=True)
        cache.clear()
        self.assertEqual(conf.logo_url(), "")

    def test_logo_url_returns_the_stored_path(self):
        with tempfile.TemporaryDirectory() as media:
            with override_settings(MEDIA_ROOT=media):
                profile = make_profile(business_name="Acme", logo=None)
                profile.logo.save("logo.png", png_upload(), save=True)
                self.assertTrue(conf.logo_url().startswith("/media/branding/"))

    def test_a_logo_with_no_file_behind_it_does_not_raise(self):
        """A file deleted by hand must not 500 the invoice."""
        make_profile(business_name="Acme", logo=None)
        BusinessProfile.objects.filter(pk=1).update(logo="branding/gone.png")
        self.assertEqual(conf.logo_url(), "")


class CurrencyLabelTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        make_profile(_remove=True)
        cache.clear()

    def test_the_portal_uses_the_configured_label(self):
        from django.test import Client

        from packages.models import Package

        # Packages come from a management command, not a migration, so the test
        # database has none until one is created here.
        Package.objects.create(
            name="1 Hour",
            price=Decimal("10.00"),
            duration_minutes=60,
            data_limit_mb=None,
            speed_down_kbps=2000,
            speed_up_kbps=1000,
            max_devices=1,
            is_active=True,
        )
        make_profile(business_name="Acme", currency_label="Ksh")
        html = Client().get(reverse("portal:packages")).content.decode()
        self.assertIn("Ksh 10", html)
        self.assertNotIn("KES 10", html)

    def test_the_default_is_kes(self):
        self.assertEqual(branding.currency_label(), "KES")
