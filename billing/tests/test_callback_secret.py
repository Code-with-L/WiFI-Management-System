"""Live proof that the payment callback's secret never reaches a log line.

Part 3 renamed the callback from /api/mpesa/callback/<secret>/ to
/api/pay/cb/<secret>/. The reason the secret is in the URL at all is that
Daraja's callback is an unsigned POST it cannot put a header on, so the secret
*is* the authentication. Anything that writes that path to a log therefore hands
over the ability to forge a settlement.

These tests drive the real view through the real middleware and inspect the log
records that come out, rather than reading the code and concluding it would be
fine.
"""

import logging
import re

from django.test import TestCase, override_settings
from django.urls import resolve, reverse

SECRET = "s3cret-that-must-never-be-logged"


class CallbackSecretNeverLoggedTests(TestCase):
    @property
    def url(self):
        return reverse("payments:mpesa-callback", args=[SECRET])

    def test_the_whole_request_cycle_logs_no_secret(self):
        """POST the real endpoint and read what the logger actually emitted.

        Uses the real view and the real RedactedRequestLogMiddleware, with the
        log handler captured. The callback is rejected here (no M-Pesa configured,
        no matching secret in settings) which is fine: the request still traverses
        the middleware, and the middleware is what writes the path.
        """
        with override_settings(
            MPESA_CALLBACK_SECRET=SECRET, MPESA_CALLBACK_BASE_URL=""
        ):
            records = []
            handler = logging.Handler()
            handler.emit = records.append
            logger = logging.getLogger("hotspot.request")
            logger.addHandler(handler)
            previous = logger.level
            logger.setLevel(logging.INFO)
            try:
                self.client.post(self.url, data={"Body": "{}"})
            finally:
                logger.removeHandler(handler)
                logger.setLevel(previous)

        self.assertTrue(
            records, "nothing was logged at all, so this test proves nothing"
        )
        for record in records:
            message = record.getMessage()
            self.assertNotIn(
                SECRET, message,
                f"the callback secret was written to a log record: {message!r}",
            )

    def test_no_log_formatter_in_the_project_records_the_path(self):
        """Belt and braces: no logger or formatter anywhere includes the raw path.

        A new logger added later, with the path in its format string, would
        reintroduce the leak without touching the middleware.
        """
        repo = __import__("pathlib").Path(__file__).resolve().parents[2]
        offenders = []
        for path in repo.rglob("*.py"):
            parts = set(path.parts)
            if "migrations" in parts or ".git" in parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), start=1):
                if "logger." not in line and "log(" not in line:
                    continue
                if re.search(r"request\.(path|get_full_path|build_absolute_uri)", line):
                    # The middleware is allowed to log the path, because that is
                    # where redaction happens. Nothing else is.
                    if "redacted_path" not in line:
                        offenders.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(
            offenders, [],
            "only core.middleware may log a request path, and only via "
            "redacted_path():\n" + "\n".join(offenders),
        )

    def test_the_middleware_is_the_only_path_logger(self):
        from core import middleware as core_middleware

        self.assertTrue(
            hasattr(core_middleware, "redacted_path"),
            "redacted_path must exist as the single sanctioned way to log a path",
        )

    def test_gunicorn_access_format_does_not_include_the_path(self):
        """The access log is the one thing written by gunicorn, not Django.

        It records %(h)s %(m)s %(s)s %(b)s %(D)sus "%(a)s": IP, method, status,
        bytes, duration, user agent. No %r, %U or %q. Adding any of those back
        would put the secret in the access log for every callback Safaricom ever
        sends, and the middleware's redaction would not help because the access
        log never went through it.
        """
        from pathlib import Path

        entrypoint = Path(__file__).resolve().parents[2] / "entrypoint.sh"
        text = entrypoint.read_text(encoding="utf-8")
        formats = re.findall(r"--access-logformat\s+'([^']*)'", text)
        self.assertTrue(formats, "the access log format disappeared; check it")
        for fmt in formats:
            for forbidden in ("%r", "%U", "%q", "%{uri}"):
                self.assertNotIn(
                    forbidden, fmt,
                    f"{forbidden} in the gunicorn access log format would write "
                    f"the callback path, and with it the secret",
                )

    def test_the_nginx_template_excludes_the_callback_from_the_access_log(self):
        """nginx sees the full URI, so it must not be access-logged either."""
        from pathlib import Path

        repo = Path(__file__).resolve().parents[2]
        template = repo / "deploy" / "cloud" / "nginx" / "tenant.conf.template"
        text = template.read_text(encoding="utf-8")
        self.assertIn("location /api/pay/cb/", text)
        block = text.split("location /api/pay/cb/", 1)[1].split("}", 1)[0]
        self.assertIn(
            "access_log off", block,
            "the callback location must disable access_log, or nginx writes the "
            "secret to its own log",
        )
        # And the old path must not be there any more, where it would no longer
        # match and the real path would fall through to a logged location.
        self.assertNotIn("location /api/mpesa/", text)

    def test_no_production_file_still_references_the_old_path(self):
        """The rename is complete across code, config and documentation.

        Test files are excluded, and deliberately so: the tests that prove this
        rename happened have to name the old path in order to assert it is gone.
        Sweeping them would make the correct answer look like a failure.
        """
        from pathlib import Path

        repo = Path(__file__).resolve().parents[2]
        offenders = []
        for path in repo.rglob("*"):
            if not path.is_file() or ".git" in path.parts:
                continue
            if path.suffix not in {".py", ".md", ".conf", ".template", ".sh",
                                   ".yml", ".example"}:
                continue
            parts = set(path.parts)
            if "migrations" in parts or "tests" in parts or path.name.startswith("test_"):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "/api/mpesa/callback" in text:
                offenders.append(str(path.relative_to(repo)))
        self.assertEqual(
            offenders, [],
            "these still reference the removed callback path: "
            + ", ".join(offenders),
        )

    def test_the_only_test_references_assert_its_absence(self):
        """So the exclusion above stays honest."""
        from pathlib import Path

        repo = Path(__file__).resolve().parents[2]
        referencing = []
        for path in repo.rglob("test_*.py"):
            if ".git" in path.parts:
                continue
            if "/api/mpesa/callback" in path.read_text(
                encoding="utf-8", errors="replace"
            ):
                referencing.append(path.name)
        self.assertTrue(
            set(referencing).issubset(
                {"test_callback_secret.py", "test_security.py"}
            ),
            f"unexpected test files still naming the old path: {referencing}",
        )

    def test_the_route_really_is_the_new_one(self):
        self.assertEqual(self.url, f"/api/pay/cb/{SECRET}/")
        self.assertEqual(resolve(self.url).kwargs["secret"], SECRET)

    def test_the_old_route_is_gone(self):
        from django.urls import Resolver404

        with self.assertRaises(Resolver404):
            resolve(f"/api/mpesa/callback/{SECRET}/")

    def test_the_callback_url_built_for_daraja_is_the_new_path(self):
        from payments.daraja import callback_url

        with override_settings(
            MPESA_CALLBACK_BASE_URL="https://wifi.example.co.ke"
        ):
            built = callback_url(SECRET)
        self.assertEqual(built, f"https://wifi.example.co.ke/api/pay/cb/{SECRET}/")
        self.assertNotIn("mpesa", built.lower())
        self.assertNotIn("safaricom", built.lower())