"""Generate the MikroTik hotspot login page for this install.

The router serves its own login page out of its file system, so this renders a
folder that a human uploads. It is deliberately a management command rather than
part of the wizard: an operator regenerates it whenever the shop name, colour or
domain changes, which is a one-line thing to do from the admin's terminal.

    python manage.py generate_login_page
    python manage.py generate_login_page --output ./router-hotspot
    python manage.py generate_login_page --domain wifi.example.co.ke

Why the Buy button matters: the standard MikroTik page only has a code/PIN form,
so a customer with no code has nowhere to go. Pointing one button at the portal
is the whole point of generating the page here rather than using the stock one.

The domain is validated as a hostname before it is put in an href. That is
belt and braces -- Django escapes the value anyway -- but a hostname is a narrow
shape and refusing anything else means a typo in the profile cannot produce a
link to somewhere unexpected.
"""

import re
import shutil
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.template.loader import render_to_string

from core import branding

TEMPLATE = "portal/mikrotik_login.html"

# Where the folder goes when --output is not given.
OUTPUT_DEFAULT = "router-hotspot"

# A hostname, or an IP. Deliberately narrow: letters, digits, dots and hyphens,
# with a label that cannot be empty. No scheme, no path, no credentials, no
# spaces -- because this value ends up in an href on a page shown to every
# customer who connects to the hotspot.
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
# IPv4, accepted because a shop testing on a LAN may not have a domain yet.
IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")



class Command(BaseCommand):
    help = "Render the MikroTik hotspot login page ready to upload to the router."

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            default=OUTPUT_DEFAULT,
            help="Folder to write into (default: ./router-hotspot).",
        )
        parser.add_argument(
            "--domain",
            default="",
            help=(
                "Public hostname for the Buy button. Defaults to the business "
                "profile's portal_domain, then PORTAL_DOMAIN."
            ),
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite an existing output folder.",
        )
        parser.add_argument(
            "--show-error",
            action="store_true",
            help="Include MikroTik's $(error) block in the generated page.",
        )

    def handle(self, *args, **options):
        domain = self._resolve_domain(options["domain"])
        output = Path(options["output"])

        if output.exists() and any(output.iterdir()):
            if not options["force"]:
                raise CommandError(
                    f"{output} already exists and is not empty. "
                    "Pass --force to overwrite it."
                )
            shutil.rmtree(output)
        output.mkdir(parents=True, exist_ok=True)

        logo_copied = self._copy_logo(output)

        html = render_to_string(
            TEMPLATE,
            {
                # Read through the branding accessors rather than the row, so a
                # missing profile still produces a usable page.
                "business_name": branding.business_name(),
                "business_colour": branding.primary_colour(),
                "currency_label": branding.currency_label(),
                "support_phone": branding.profile_value("support_phone", ""),
                "welcome_text": branding.profile_value("welcome_en", ""),
                "domain": domain,
                "buy_url": f"https://{domain}/",
                "logo_filename": f"logo{logo_copied}" if logo_copied else "",
                "show_error": options["show_error"],
            },
        )

        login_path = output / "login.html"
        login_path.write_text(html, encoding="utf-8")

        self._report(output, login_path, domain, logo_copied, logo_copied is not None)

    def _resolve_domain(self, override):
        """Pick and validate the domain for the Buy button."""
        candidate = (
            override
            or branding.profile_value("portal_domain", "")
            or getattr(settings, "PORTAL_DOMAIN", "")
        ).strip()

        # Trailing dot and any stray whitespace or path are the usual typos.
        candidate = candidate.rstrip(".").strip()

        if not candidate:
            raise CommandError(
                "No portal domain is configured, so the Buy button would have "
                "nowhere to point.\n"
                "Set it in one of these places and run this again:\n"
                "  * the admin: /admin/core/businessprofile/ -> Portal domain\n"
                "  * the environment: PORTAL_DOMAIN=wifi.example.co.ke\n"
                "  * this command: --domain wifi.example.co.ke"
            )

        if candidate.startswith(("http://", "https://")):
            raise CommandError(
                f"Give just the hostname, not a URL: {candidate!r} "
                "(drop the https://)."
            )
        if "/" in candidate:
            raise CommandError(f"Give just the hostname, with no path: {candidate!r}")

        is_ipv4 = bool(IPV4_RE.match(candidate))
        if not is_ipv4:
            if not DOMAIN_RE.match(candidate):
                raise CommandError(
                    f"{candidate!r} is not a valid hostname. Use something like "
                    "wifi.example.co.ke"
                )
            for label in candidate.split("."):
                if len(label) > 63:
                    raise CommandError(
                        f"{candidate!r} has a label longer than 63 characters."
                    )
        else:
            for octet in candidate.split("."):
                if not 0 <= int(octet) <= 255:
                    raise CommandError(f"{candidate!r} is not a valid IPv4 address.")

        return candidate

    def _copy_logo(self, output):
        """Copy the uploaded logo beside the page, returning its filename.

        The router serves the page from its own files, so a relative reference to
        a logo on the Django host would 404 for every customer. Returns the
        extension, or None when there is no usable logo.
        """
        profile = branding.get_profile()
        if profile is None or not profile.logo:
            return None
        try:
            if not profile.logo.storage.exists(profile.logo.name):
                self.stdout.write(
                    self.style.WARNING(
                        "note: the logo file is missing from storage; "
                        "generating the page without it."
                    )
                )
                return None
            source = Path(profile.logo.path)
        except (ValueError, OSError, NotImplementedError):
            # Remote storage (S3, GCS) has no local path. Not supported here:
            # the router needs the bytes as a file next to the page.
            self.stdout.write(
                self.style.WARNING(
                    "note: the logo is on remote storage, which cannot be copied "
                    "for the router. Generating the page without it."
                )
            )
            return None

        extension = source.suffix.lower()
        if extension == ".svg":
            # An SVG is fine in a browser, but RouterOS's own file server does not
            # set an image content type for it and some captive-portal browsers
            # ignore it. PNG is the safe copy.
            self.stdout.write(
                self.style.WARNING(
                    "note: the logo is an SVG, which is skipped so the page works "
                    "on every captive-portal browser. Export a PNG in the admin."
                )
            )
            return None

        shutil.copyfile(source, output / f"logo{extension}")
        return extension

    def _report(self, output, login_path, domain, logo_ext, _has_logo):
        self.stdout.write(self.style.SUCCESS(f"Wrote {login_path}"))
        for name in sorted(p.name for p in output.iterdir()):
            self.stdout.write(f"  {name}")
        if not logo_ext:
            self.stdout.write(
                self.style.WARNING(
                    "  (no logo included; upload one in the admin and re-run)"
                )
            )

        self.stdout.write("")
        self.stdout.write("Upload to the router, then point the hotspot profile at it.")
        self.stdout.write("")
        self.stdout.write("  1. Copy the folder to the router")
        self.stdout.write(f"       scp -r {output.name}/ admin@ROUTER_IP:/")
        self.stdout.write("")
        self.stdout.write("  2. On the router, import the files")
        self.stdout.write("       /file import login.html")
        self.stdout.write("       # repeat for any logo file listed above")
        self.stdout.write("")
        self.stdout.write("  3. Point the hotspot profile at the page")
        self.stdout.write(
            "       /ip hotspot profile set [find name=default] "
            "login-page=login.html"
        )
        self.stdout.write(
            "       /ip hotspot profile set [find name=default] html-directory=hotspot"
        )
        self.stdout.write("")
        self.stdout.write("  4. Allow the portal in the walled garden, or customers")
        self.stdout.write("     cannot reach the Buy button")
        self.stdout.write(
            f"       /ip hotspot walled-garden add dst-host={domain} comment=portal"
        )
        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"The Buy button points at https://{domain}/ -- check that address "
                "loads from a phone on the hotspot before walking away."
            )
        )
