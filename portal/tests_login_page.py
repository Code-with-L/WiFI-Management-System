"""Tests for the MikroTik hotspot login page generator.

The output is served by the router, not by Django, so these assert three things
that would otherwise only be caught by standing in front of a router:

* the MikroTik `$(...)` placeholders survive rendering (RouterOS substitutes
  them; if Django ate them the login form silently stops working),
* nothing loads from a CDN (a captive-portal browser on a metered link would
  leak that it is on a hotspot, and a page needing the internet is useless),
* branding values are escaped rather than interpolated raw.
"""

import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import CommandError, call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from core.branding import invalidate_cache
from core.models import BusinessProfile

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def set_profile(**fields):
    """Point the singleton at `fields`. The row is created by a migration."""
    fields.setdefault("business_name", "Acme Wifi")
    profile = BusinessProfile.objects.filter(pk=BusinessProfile.SINGLETON_PK).first()
    if profile is None:
        profile = BusinessProfile.objects.create(pk=1, **fields)
    else:
        for key, value in fields.items():
            setattr(profile, key, value)
        profile.save()
    invalidate_cache()
    return profile


class GenerateLoginPageTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(invalidate_cache)
        set_profile(
            business_name="Acme Wifi",
            primary_colour="#123456",
            currency_label="KES",
            support_phone="+254 700 000 000",
            portal_domain="wifi.example.co.ke",
            welcome_en="Welcome to Acme",
        )
        self.tmp = tempfile.mkdtemp()
        self.out = Path(self.tmp) / "router"

    def generate(self, *args, **kwargs):
        """Render into self.out, forcing an overwrite by default.

        Most tests here render twice (once with and once without an option), so
        force is the useful default. The one test that cares about the
        overwrite guard calls call_command directly instead.
        """
        out = StringIO()
        call_command(
            "generate_login_page",
            "--output", str(self.out),
            "--force",
            *args,
            stdout=out,
            **kwargs,
        )
        self.html = (self.out / "login.html").read_text(encoding="utf-8")
        self.stdout_text = out.getvalue()
        return self.html

    def test_it_writes_a_login_page(self):
        self.generate()
        self.assertTrue((self.out / "login.html").is_file())

    def test_the_buy_button_points_at_the_portal(self):
        """The whole reason this page is generated rather than stock."""
        html = self.generate()
        self.assertIn('href="https://wifi.example.co.ke/"', html)
        self.assertIn("Buy Wi-Fi", html)

    def test_the_domain_flag_overrides_the_profile(self):
        html = self.generate("--domain", "other.example.co.ke")
        self.assertIn('href="https://other.example.co.ke/"', html)

    def test_the_business_name_is_on_the_page(self):
        html = self.generate()
        self.assertIn("Acme Wifi", html)

    def test_the_brand_colour_is_applied(self):
        html = self.generate()
        self.assertIn("--brand: #123456", html)

    def test_the_support_number_is_shown(self):
        html = self.generate()
        self.assertIn("+254 700 000 000", html)

    def test_the_currency_label_is_shown(self):
        html = self.generate()
        self.assertIn("KES", html)

    def test_welcome_copy_is_shown(self):
        html = self.generate()
        self.assertIn("Welcome to Acme", html)

    def test_mikrotik_placeholders_survive_rendering(self):
        """RouterOS substitutes these at serve time; Django must not touch them."""
        html = self.generate()
        for placeholder in (
            "$(ifname)", "$(username)", "$(link-orig)", "$(link-login-only)",
        ):
            self.assertIn(placeholder, html, f"{placeholder} was consumed")

    def test_no_django_tags_leak_into_the_output(self):
        html = self.generate()
        self.assertNotIn("{{", html)
        self.assertNotIn("{%", html)

    def test_there_are_no_external_asset_references(self):
        """A captive-portal page must not reach out to the internet."""
        html = self.generate().lower()
        for needle in ("<link ", "@import", "cdn.", "googleapis", "jsdelivr",
                       "unpkg", 'src="http://', 'src="https://'):
            self.assertNotIn(needle, html, f"output references {needle}")
        # The only absolute URL allowed is the Buy button to our own portal.
        self.assertNotIn("fonts.googleapis", html)

    def test_the_error_block_is_opt_in(self):
        """$(error) shows on every login page otherwise, which looks broken."""
        self.assertNotIn("$(error)", self.generate())
        self.assertIn("$(error)", self.generate("--show-error"))

    def test_it_prints_the_upload_steps(self):
        self.generate()
        for step in ("scp", "/file import", "login-page=login.html",
                     "html-directory=hotspot", "walled-garden"):
            self.assertIn(step, self.stdout_text, f"missing upload step: {step}")

    def test_the_walled_garden_step_names_the_domain(self):
        self.generate("--domain", "wifi.example.co.ke")
        self.assertIn("dst-host=wifi.example.co.ke", self.stdout_text)

    def test_it_refuses_to_overwrite_without_force(self):
        self.generate()
        # Called directly, without --force, so the guard is actually exercised.
        with self.assertRaises(CommandError):
            call_command(
                "generate_login_page", "--output", str(self.out),
                "--domain", "wifi.example.co.ke", stdout=StringIO(),
            )

    def test_force_overwrites(self):
        self.generate()
        (self.out / "stale.txt").write_text("old", encoding="utf-8")
        self.generate()
        self.assertFalse((self.out / "stale.txt").exists())

    def test_it_creates_the_output_folder(self):
        nested = Path(self.tmp) / "a" / "b" / "c"
        call_command("generate_login_page", "--output", str(nested), "--domain", "x.co",
                     stdout=StringIO())
        self.assertTrue((nested / "login.html").is_file())


class GenerateLoginPageDomainTests(TestCase):
    """The domain reaches an href shown to every customer, so it is validated."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(invalidate_cache)
        set_profile(portal_domain="wifi.example.co.ke")
        self.tmp = tempfile.mkdtemp()
        self.out = Path(self.tmp) / "r"

    def run_with(self, domain):
        return call_command(
            "generate_login_page", "--output", str(self.out),
            "--domain", domain, "--force", stdout=StringIO(),
        )

    def test_a_missing_domain_is_an_explained_error(self):
        set_profile(portal_domain="")
        with self.settings(PORTAL_DOMAIN=""):
            with self.assertRaises(CommandError) as caught:
                self.run_with("")
        self.assertIn("PORTAL_DOMAIN", str(caught.exception))

    def test_a_url_is_rejected(self):
        with self.assertRaises(CommandError) as caught:
            self.run_with("https://wifi.example.co.ke")
        self.assertIn("just the hostname", str(caught.exception))

    def test_a_path_is_rejected(self):
        with self.assertRaises(CommandError):
            self.run_with("wifi.example.co.ke/buy")

    def test_a_shell_metacharacter_is_rejected(self):
        """Belt and braces: nothing here reaches a shell, but refuse it anyway."""
        for hostile in (
            'evil.example.com"onmouseover="x',
            "wifi.example.com;rm -rf /",
            "wifi example.co.ke",
            "wifi.example.co.ke\nSet-Cookie: x",
        ):
            with self.subTest(hostile=hostile):
                with self.assertRaises(CommandError):
                    self.run_with(hostile)

    def test_a_bad_hostname_is_rejected(self):
        for bad in ("-leading.example.com", "wifi..example.com", "a" * 64 + ".com"):
            with self.subTest(bad=bad):
                with self.assertRaises(CommandError):
                    self.run_with(bad)

    def test_an_ipv4_address_is_accepted(self):
        """A shop testing on a LAN may not have a domain yet."""
        self.run_with("10.66.0.1")
        self.assertIn('href="https://10.66.0.1/"',
                      (self.out / "login.html").read_text(encoding="utf-8"))

    def test_an_out_of_range_octet_is_rejected(self):
        with self.assertRaises(CommandError):
            self.run_with("10.66.0.999")

    def test_a_trailing_dot_is_tolerated(self):
        self.run_with("wifi.example.co.ke.")
        self.assertIn('href="https://wifi.example.co.ke/"',
                      (self.out / "login.html").read_text(encoding="utf-8"))


class GenerateLoginPageEscapingTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(invalidate_cache)
        self.tmp = tempfile.mkdtemp()
        self.out = Path(self.tmp) / "r"

    def generate(self, *args):
        call_command("generate_login_page", "--output", str(self.out),
                     "--force", *args, stdout=StringIO())
        return (self.out / "login.html").read_text(encoding="utf-8")

    def test_a_hostile_business_name_is_escaped(self):
        set_profile(business_name='Acme <script>alert(1)</script>')
        html = self.generate("--domain", "wifi.example.co.ke")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_a_hostile_support_number_is_escaped(self):
        set_profile(support_phone='"><script>alert(1)</script>')
        html = self.generate("--domain", "wifi.example.co.ke")
        self.assertNotIn('<script>alert(1)</script>', html)

    def test_a_hostile_welcome_text_is_escaped(self):
        set_profile(welcome_en="<img src=x onerror=alert(1)>")
        html = self.generate("--domain", "wifi.example.co.ke")
        self.assertNotIn("<img src=x", html)
        self.assertIn("&lt;img", html)


class GenerateLoginPageLogoTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(invalidate_cache)
        set_profile(logo=None)
        self.media = tempfile.mkdtemp()
        self.tmp = tempfile.mkdtemp()
        self.out = Path(self.tmp) / "r"

    def generate(self, *args):
        call_command("generate_login_page", "--output", str(self.out),
                     "--force", *args, stdout=StringIO())
        return self.out

    def test_no_logo_means_no_img_tag(self):
        """The template guards on logo_filename, so with no logo there is no tag."""
        out = self.generate("--domain", "wifi.example.co.ke")
        html = (out / "login.html").read_text(encoding="utf-8")
        self.assertNotIn("<img", html)
        self.assertFalse(list(out.glob("logo*")))

    def test_a_png_logo_is_copied_beside_the_page(self):
        """The router serves the page from its own files, so the logo must be local."""
        with self.settings(MEDIA_ROOT=self.media):
            profile = set_profile(logo=None)
            profile.logo.save(
                "logo.png",
                SimpleUploadedFile("logo.png", PNG_1X1, content_type="image/png"),
                save=True,
            )
            out = self.generate("--domain", "wifi.example.co.ke")
            self.assertTrue((out / "logo.png").is_file())
            html = (out / "login.html").read_text(encoding="utf-8")
            self.assertIn('src="logo.png"', html)
            # Relative, so the router resolves it in its own hotspot directory.
            self.assertNotIn('src="/media', html)

    def test_an_svg_logo_is_skipped_with_a_warning(self):
        """RouterOS does not serve SVG with an image content type."""
        with self.settings(MEDIA_ROOT=self.media):
            profile = set_profile(logo=None)
            profile.logo.save(
                "logo.svg",
                SimpleUploadedFile(
                    "logo.svg",
                    b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
                    content_type="image/svg+xml",
                ),
                save=True,
            )
            out = StringIO()
            call_command("generate_login_page", "--output", str(self.out),
                         "--domain", "wifi.example.co.ke", "--force", stdout=out)
            self.assertIn("SVG", out.getvalue())
            self.assertFalse((self.out / "logo.svg").exists())

    def test_a_missing_logo_file_is_skipped_rather_than_crashing(self):
        with self.settings(MEDIA_ROOT=self.media):
            profile = set_profile(logo=None)
            profile.logo.save(
                "logo.png",
                SimpleUploadedFile("logo.png", PNG_1X1, content_type="image/png"),
                save=True,
            )
        # Something removed the file behind our back.
        shutil.rmtree(self.media, ignore_errors=True)
        out = StringIO()
        call_command("generate_login_page", "--output", str(self.out),
                     "--domain", "wifi.example.co.ke", "--force", stdout=out)
        self.assertIn("missing", out.getvalue())
        self.assertTrue((self.out / "login.html").is_file())

