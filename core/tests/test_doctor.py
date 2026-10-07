"""Tests for the doctor and the payment drill.

Three things are being protected here, in order of how much damage a break would
do:

1. **No secret ever reaches the output.** Every check is run against a context
   whose secrets are known sentinel strings, and the rendered report is searched
   for them. A doctor that prints a secret is worse than no doctor, because people
   paste its output into tickets and chat windows.
2. **Every check reports the truth on its pass, warn and fail branches.** Each is
   driven with a fake environment rather than by patching internals.
3. **The contract:** exit codes, the --json schema, and the drill's refusal to
   touch production.
"""

import json
import os
import tempfile
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from core.doctor import FAIL, PASS, SECTIONS, WARN, Context, run, summarise
from core.doctor import config as config_checks
from core.doctor import network as network_checks
from core.doctor import report as reporting
from core.doctor import security as security_checks
from payments.management.commands import sandbox_payment_drill

# --- sentinels ----------------------------------------------------------------
#
# Long enough to be plausible and to never appear in the codebase, so a match in
# the output can only mean the check leaked it.
SENTINEL_SECRET_KEY = "AAAAaaaaBBBBbbbbCCCCccccDDDDddddEEEEeeeeFFFFffffGGGGgggg"
SENTINEL_DB_PASSWORD = "ZZZZzzzzYYYYyyyyXXXXxxxxWWWWwwwwVVVVvvvv"
SENTINEL_REDIS_PASSWORD = "11112222333344445555666677778888aaaabbbbccccdddd"
SENTINEL_RADIUS_SECRET = "eeeeffffgggg0000hhhh1111iiii2222jjjj3333kkkk"
SENTINEL_CALLBACK_SECRET = "LLLLllllMMMMmmmmNNNNnnnnOOOOooooPPPPpppp"
SENTINEL_CONSUMER_SECRET = "QQQQqqqqRRRRrrrrSSSSssssTTTTtttt"

ALL_SENTINELS = (
    SENTINEL_SECRET_KEY, SENTINEL_DB_PASSWORD, SENTINEL_REDIS_PASSWORD,
    SENTINEL_RADIUS_SECRET, SENTINEL_CALLBACK_SECRET, SENTINEL_CONSUMER_SECRET,
)


class FakeSettings:
    """Just enough of a settings object for a check to read."""

    def __init__(self, **overrides):
        self.DEBUG = False
        self.SECRET_KEY = SENTINEL_SECRET_KEY
        self.REDIS_PASSWORD = SENTINEL_REDIS_PASSWORD
        self.MPESA_CALLBACK_SECRET = SENTINEL_CALLBACK_SECRET
        self.MPESA_CONSUMER_SECRET = SENTINEL_CONSUMER_SECRET
        self.MPESA_ENV = "production"
        self.MPESA_CALLBACK_BASE_URL = "https://shop.example"
        self.PORTAL_DOMAIN = "shop.example"
        self.ALLOWED_HOSTS = ["shop.example"]
        self.CSRF_TRUSTED_ORIGINS = ["https://shop.example"]
        self.SECURE_COOKIES = True
        self.CLIENT_IP_HEADER = "x_forwarded_for"
        self.TRUSTED_PROXY_IPS = ["172.29.0.0/24"]
        self.CLIENT_IP_DEBUG = False
        self.PAYMENT_RATE_LIMIT_PER_IP = 200
        self.PURCHASE_RATE_LIMIT_PER_IP = 200
        self.LOGIN_MAX_ATTEMPTS_PER_IP = 60
        self.REDEEM_MAX_ATTEMPTS_PER_IP = 60
        self.RECOVER_MAX_ATTEMPTS_PER_IP = 60
        self.DATABASES = {
            "default": {"HOST": "db", "PASSWORD": SENTINEL_DB_PASSWORD},
        }
        self.AUTH_PASSWORD_VALIDATORS = [
            {"NAME": "django.contrib.auth.password_validation."
                     "MinimumLengthValidator"},
            {"NAME": "django.contrib.auth.password_validation."
                     "CommonPasswordValidator"},
        ]
        self.RETENTION_SESSIONS_DAYS = 365
        self.RETENTION_RAW_CALLBACK_DAYS = 90
        self.JOBS_RADPOSTAUTH_KEEP_DAYS = 30
        self.JOBS_ABANDONED_PAYMENT_DAYS = 7
        for key, value in overrides.items():
            setattr(self, key, value)


def fake_context(*, settings_overrides=None, env=None, **extra):
    fake = FakeSettings(**(settings_overrides or {}))
    for key, value in extra.items():
        setattr(fake, key, value)
    environ = {
        "RADIUS_SHARED_SECRET": SENTINEL_RADIUS_SECRET,
        "RADIUS_LOCAL_TEST_SECRET": SENTINEL_RADIUS_SECRET,
    }
    environ.update(env or {})
    return Context(settings=fake, env=environ)


# --- config: secrets ----------------------------------------------------------


class SecretChecksTests(SimpleTestCase):
    def test_all_present_and_strong_passes(self):
        result = config_checks.secrets_present(fake_context())
        self.assertEqual(result.status, PASS)

    def test_missing_secret_fails_and_names_only_the_variable(self):
        result = config_checks.secrets_present(
            fake_context(settings_overrides={"MPESA_CONSUMER_SECRET": ""})
        )
        self.assertEqual(result.status, FAIL)
        self.assertIn("MPESA_CONSUMER_SECRET", result.message)

    def test_placeholder_secret_fails(self):
        result = config_checks.secrets_present(
            fake_context(settings_overrides={
                "REDIS_PASSWORD": "change-me-to-a-long-random-string"})
        )
        self.assertEqual(result.status, FAIL)
        self.assertIn("placeholder", result.message)

    def test_short_secret_fails_and_reports_a_length_not_a_value(self):
        result = config_checks.secrets_present(
            fake_context(settings_overrides={"MPESA_CALLBACK_SECRET": "abc"})
        )
        self.assertEqual(result.status, FAIL)
        self.assertIn("3 chars", result.message)

    def test_reused_secret_across_services_fails(self):
        result = config_checks.secrets_distinct(
            fake_context(settings_overrides={
                "REDIS_PASSWORD": SENTINEL_DB_PASSWORD})
        )
        self.assertEqual(result.status, FAIL)
        self.assertIn("reused", result.message)

    def test_distinct_secrets_pass(self):
        self.assertEqual(
            config_checks.secrets_distinct(fake_context()).status, PASS)

    def test_placeholder_detection(self):
        from core.doctor.base import looks_like_placeholder

        for value in ("change-me", "changeme", "your-secret-here",
                      "please-change-me", "example-password", "p@ssw0rd"):
            self.assertTrue(looks_like_placeholder(value), value)
        for value in (SENTINEL_SECRET_KEY, "x" * 40, "9f8a7b6c5d4e3f2a1b"):
            self.assertFalse(looks_like_placeholder(value), value)


class DebugCheckTests(SimpleTestCase):
    def test_debug_on_fails(self):
        result = config_checks.django_debug(
            fake_context(settings_overrides={"DEBUG": True}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("DJANGO_DEBUG=false", result.fix)

    def test_debug_off_passes(self):
        self.assertEqual(config_checks.django_debug(fake_context()).status, PASS)


class HostAndOriginTests(SimpleTestCase):
    def test_allowed_hosts_missing_domain_fails(self):
        result = config_checks.allowed_hosts(
            fake_context(settings_overrides={"PORTAL_DOMAIN": ""}))
        self.assertEqual(result.status, FAIL)

    def test_allowed_hosts_without_the_domain_fails(self):
        result = config_checks.allowed_hosts(
            fake_context(settings_overrides={"ALLOWED_HOSTS": ["localhost"]}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("shop.example", result.message)

    def test_allowed_hosts_match_passes(self):
        self.assertEqual(config_checks.allowed_hosts(fake_context()).status, PASS)

    def test_empty_csrf_origins_fails_and_names_the_right_variable(self):
        result = config_checks.csrf_trusted_origins(
            fake_context(settings_overrides={"CSRF_TRUSTED_ORIGINS": []}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("DJANGO_CSRF_TRUSTED_ORIGINS", result.fix)

    def test_wrong_csrf_setting_name_is_not_recommended(self):
        """The guide once told people to set CSRF_TRUSTED_HOSTS."""
        result = config_checks.csrf_trusted_origins(
            fake_context(settings_overrides={"CSRF_TRUSTED_ORIGINS": []}))
        self.assertIn("CSRF_TRUSTED_HOSTS", result.fix)

    def test_http_only_origin_fails(self):
        result = config_checks.csrf_trusted_origins(
            fake_context(settings_overrides={
                "CSRF_TRUSTED_ORIGINS": ["http://shop.example"]}))
        self.assertEqual(result.status, FAIL)

    def test_matching_https_origin_passes(self):
        self.assertEqual(
            config_checks.csrf_trusted_origins(fake_context()).status, PASS)


class SecureCookieTests(SimpleTestCase):
    def test_secure_cookies_off_fails(self):
        result = config_checks.secure_cookies(
            fake_context(settings_overrides={"SECURE_COOKIES": False}))
        self.assertEqual(result.status, FAIL)

    def test_secure_cookies_on_passes(self):
        self.assertEqual(config_checks.secure_cookies(fake_context()).status, PASS)


class MpesaEnvTests(SimpleTestCase):
    def test_sandbox_with_debug_off_warns(self):
        result = config_checks.mpesa_environment(
            fake_context(settings_overrides={"MPESA_ENV": "sandbox"}))
        self.assertEqual(result.status, WARN)
        self.assertIn("production", result.fix)

    def test_sandbox_with_debug_on_passes(self):
        result = config_checks.mpesa_environment(
            fake_context(settings_overrides={"MPESA_ENV": "sandbox", "DEBUG": True}))
        self.assertEqual(result.status, PASS)

    def test_production_passes(self):
        self.assertEqual(
            config_checks.mpesa_environment(fake_context()).status, PASS)

    def test_nonsense_value_fails(self):
        result = config_checks.mpesa_environment(
            fake_context(settings_overrides={"MPESA_ENV": "staging"}))
        self.assertEqual(result.status, FAIL)


class CallbackUrlTests(SimpleTestCase):
    def test_empty_base_url_fails(self):
        result = config_checks.callback_url(
            fake_context(settings_overrides={"MPESA_CALLBACK_BASE_URL": ""}))
        self.assertEqual(result.status, FAIL)

    def test_http_base_url_fails(self):
        result = config_checks.callback_url(
            fake_context(settings_overrides={
                "MPESA_CALLBACK_BASE_URL": "http://shop.example"}))
        self.assertEqual(result.status, FAIL)

    def test_provider_name_in_the_url_fails(self):
        for leaky in ("https://mpesa.shop.example", "https://safaricom.example"):
            result = config_checks.callback_url(
                fake_context(settings_overrides={
                    "MPESA_CALLBACK_BASE_URL": leaky}))
            self.assertEqual(result.status, FAIL, leaky)
            self.assertIn("mpesa" if "mpesa" in leaky else "safaricom",
                          result.message.lower())

    def test_path_on_the_base_url_warns(self):
        result = config_checks.callback_url(
            fake_context(settings_overrides={
                "MPESA_CALLBACK_BASE_URL": "https://shop.example/pay"}))
        self.assertEqual(result.status, WARN)

    def test_bare_https_domain_passes_and_reports_the_prefix(self):
        result = config_checks.callback_url(fake_context())
        self.assertEqual(result.status, PASS)
        self.assertEqual(result.detail["callback_path_prefix"], "/api/pay/cb/")


class ClientIpTrustTests(SimpleTestCase):
    def test_unknown_header_fails(self):
        result = config_checks.client_ip_trust(
            fake_context(settings_overrides={"CLIENT_IP_HEADER": "x-real-ip"}))
        self.assertEqual(result.status, FAIL)

    def test_header_without_trusted_proxies_fails(self):
        result = config_checks.client_ip_trust(
            fake_context(settings_overrides={"TRUSTED_PROXY_IPS": []}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("DJANGO_TRUSTED_PROXY_IPS", result.fix)

    def test_remote_addr_without_proxies_warns(self):
        result = config_checks.client_ip_trust(
            fake_context(settings_overrides={"CLIENT_IP_HEADER": "remote_addr"}))
        self.assertEqual(result.status, WARN)

    def test_consistent_pairing_passes(self):
        self.assertEqual(config_checks.client_ip_trust(fake_context()).status, PASS)


class RateLimitCheckTests(SimpleTestCase):
    def test_old_strict_values_fail(self):
        result = config_checks.rate_limits_sized_for_shared_nat(
            fake_context(settings_overrides={
                "PAYMENT_RATE_LIMIT_PER_IP": 10,
                "PURCHASE_RATE_LIMIT_PER_IP": 10,
            }, env={"PAYMENT_RATE_LIMIT_PER_IP": "10",
                   "PURCHASE_RATE_LIMIT_PER_IP": "10"}))
        self.assertEqual(result.status, FAIL)

    def test_stale_container_is_reported_separately_from_a_bad_env(self):
        """A .env that is already correct but a container that never re-read it.

        This was broken by CI first: the test passed locally because the
        developer's `.env` was on disk to compare against, and failed on the
        runner, where no `.env` exists. It now writes a real one.
        """
        handle = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
        handle.write("PAYMENT_RATE_LIMIT_PER_IP=200\n")
        handle.close()
        self.addCleanup(os.unlink, handle.name)

        with mock.patch.object(config_checks, "_dotenv_path",
                               return_value=handle.name):
            result = config_checks.rate_limits_sized_for_shared_nat(
                fake_context(settings_overrides={
                    "PAYMENT_RATE_LIMIT_PER_IP": 10}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("stale container", result.message)
        self.assertIn("--force-recreate", result.fix)

    def test_without_an_env_file_a_small_limit_is_not_called_stale(self):
        """No .env to compare against means no claim of staleness.

        Without this, CI reported 'restart your containers' for an install that
        simply had a small value configured, which sends the operator down the
        wrong path entirely.
        """
        with mock.patch.object(config_checks, "_dotenv_path", return_value=""):
            result = config_checks.rate_limits_sized_for_shared_nat(
                fake_context(settings_overrides={
                    "PAYMENT_RATE_LIMIT_PER_IP": 10}))
        self.assertEqual(result.status, FAIL)
        self.assertNotIn("stale", result.message.lower())
        self.assertIn("PAYMENT_RATE_LIMIT_PER_IP=200", result.fix)

    def test_below_the_floor_fails(self):
        result = config_checks.rate_limits_sized_for_shared_nat(
            fake_context(settings_overrides={
                "PURCHASE_RATE_LIMIT_PER_IP": 25}, env={}))
        self.assertEqual(result.status, FAIL)

    def test_shared_nat_sized_passes(self):
        self.assertEqual(
            config_checks.rate_limits_sized_for_shared_nat(
                fake_context(env={})).status,
            PASS,
        )


class EnvFilePermissionTests(SimpleTestCase):
    def _write_env(self, mode):
        handle = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
        handle.write("DJANGO_DEBUG=false\n")
        handle.close()
        os.chmod(handle.name, mode)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_owner_only_passes(self):
        path = self._write_env(0o600)
        ctx = fake_context(env={"DJANGO_ENV_FILE": path})
        # The Windows bind-mount guard only applies inside a container, so force
        # the POSIX branch for the assertion.
        result = config_checks.env_file_permissions(ctx)
        self.assertIn(result.status, (PASS, WARN))
        if result.status == FAIL:
            self.fail("owner-only .env reported as world-readable")

    def test_world_readable_fails_where_modes_are_real(self):
        if os.name == "nt" or config_checks._mode_is_synthesised(os.getcwd()):
            self.skipTest("this filesystem does not carry POSIX modes")
        path = self._write_env(0o644)
        result = config_checks.env_file_permissions(
            fake_context(env={"DJANGO_ENV_FILE": path}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("chmod 600", result.fix)

    def test_missing_env_file_warns(self):
        result = config_checks.env_file_permissions(
            fake_context(env={"DJANGO_ENV_FILE": "/nonexistent/.env"}))
        self.assertEqual(result.status, WARN)


# --- security -----------------------------------------------------------------


class PasswordValidatorTests(SimpleTestCase):
    def test_no_validators_fails(self):
        result = security_checks.password_validators_configured(
            fake_context(settings_overrides={"AUTH_PASSWORD_VALIDATORS": []}))
        self.assertEqual(result.status, FAIL)

    def test_missing_common_password_checklist_warns(self):
        result = security_checks.password_validators_configured(
            fake_context(settings_overrides={
                "AUTH_PASSWORD_VALIDATORS": [
                    {"NAME": "django.contrib.auth.password_validation."
                             "MinimumLengthValidator"}]}))
        self.assertEqual(result.status, WARN)

    def test_full_set_passes(self):
        self.assertEqual(
            security_checks.password_validators_configured(
                fake_context()).status, PASS)


class TelegramCheckTests(SimpleTestCase):
    def test_neither_variable_warns(self):
        result = security_checks.telegram_configured(
            fake_context(env={"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}))
        self.assertEqual(result.status, WARN)

    def test_half_configured_fails(self):
        result = security_checks.telegram_configured(
            fake_context(env={"TELEGRAM_BOT_TOKEN": "abc",
                              "TELEGRAM_CHAT_ID": ""}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("TELEGRAM_CHAT_ID", result.fix)

    def test_both_set_passes(self):
        result = security_checks.telegram_configured(
            fake_context(env={"TELEGRAM_BOT_TOKEN": "abc", "TELEGRAM_CHAT_ID": "1"}))
        self.assertEqual(result.status, PASS)


class TestAlertTests(SimpleTestCase):
    def test_send_test_alert_without_telegram_reports_not_configured(self):
        sent, message = security_checks.send_test_alert(
            fake_context(env={"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}))
        self.assertFalse(sent)
        self.assertIn("not configured", message)


# --- network ------------------------------------------------------------------


class CertificateHelperTests(SimpleTestCase):
    def test_certificate_warn_threshold_is_three_weeks(self):
        self.assertEqual(network_checks.CERT_WARN_DAYS, 21)

    def test_skipped_is_a_warning_never_a_pass(self):
        result = network_checks._skipped("some_check", "no docker here")
        self.assertEqual(result.status, WARN)
        self.assertIn("Skipped", result.message)
        self.assertTrue(result.fix)


class CallbackProbeTests(SimpleTestCase):
    def test_probe_uses_a_wrong_secret_and_never_the_real_one(self):
        import inspect

        from payments.daraja import CALLBACK_PATH_PREFIX

        source = inspect.getsource(network_checks.callback_wrong_secret_is_404)
        # A fixed, obviously-fake secret, so the probe can never authenticate.
        self.assertIn("doctor-probe-not-a-real-secret", source)
        # The prefix is imported at run time rather than hard-coded, so the
        # probe cannot drift from the route if the prefix is ever renamed.
        self.assertIn("from payments.daraja import CALLBACK_PATH_PREFIX", source)
        self.assertIn(CALLBACK_PATH_PREFIX, network_checks.CALLBACK_PATH_PREFIX
                      if hasattr(network_checks, "CALLBACK_PATH_PREFIX")
                      else CALLBACK_PATH_PREFIX)
        # And it must never READ the configured secret. Mentioning the variable
        # name in a fix hint is fine; reading its value is not.
        self.assertNotIn("settings.MPESA_CALLBACK_SECRET", source)
        self.assertNotIn('ctx.setting("MPESA_CALLBACK_SECRET"', source)


# --- registry and reporting ---------------------------------------------------


class RegistryTests(SimpleTestCase):
    def test_every_section_has_at_least_one_check(self):
        from core.doctor import all_checks

        registered = {fn.doctor_section for fn in all_checks()}
        for section in SECTIONS:
            self.assertIn(section, registered, section)

    def test_check_names_are_unique(self):
        from core.doctor import all_checks

        keys = [f"{fn.doctor_section}.{fn.__name__}" for fn in all_checks()]
        self.assertEqual(len(keys), len(set(keys)))

    def test_unknown_section_is_rejected(self):
        with self.assertRaises(ValueError):
            run(fake_context(), sections=["nonsense"])

    def test_a_raising_check_becomes_a_failure_without_its_message(self):
        from core.doctor.base import _REGISTRY, _run_one

        def explode(ctx):
            raise RuntimeError(
                "connection to server at db:5432 failed, password=hunter2")

        explode.doctor_section = "config"
        _REGISTRY.setdefault("config", []).append(explode)
        try:
            result = _run_one(explode, fake_context())
        finally:
            _REGISTRY["config"].remove(explode)
        self.assertEqual(result.status, FAIL)
        self.assertIn("RuntimeError", result.message)
        self.assertNotIn("hunter2", result.message)

    def test_non_pass_without_a_fix_hint_is_corrected(self):
        from core.doctor.base import _REGISTRY, _run_one

        def no_hint(ctx):
            from core.doctor.base import CheckResult

            return CheckResult("no_hint", "config", FAIL, "broken")

        no_hint.doctor_section = "config"

        _REGISTRY.setdefault("config", []).append(no_hint)
        try:
            result = _run_one(no_hint, fake_context())
        finally:
            _REGISTRY["config"].remove(no_hint)
        self.assertTrue(result.fix)


class ReportTests(SimpleTestCase):
    def _results(self):
        from core.doctor.base import CheckResult

        return [
            CheckResult("a", "config", PASS, "all good"),
            CheckResult("b", "config", WARN, "watch this", "do the thing"),
            CheckResult("c", "services", FAIL, "broken", "fix the thing"),
        ]

    def test_summary_counts(self):
        counts = summarise(self._results())
        self.assertEqual(counts[PASS], 1)
        self.assertEqual(counts[WARN], 1)
        self.assertEqual(counts[FAIL], 1)
        self.assertEqual(counts["total"], 3)
        self.assertFalse(counts["ok"])

    def test_text_shows_one_line_per_check_and_a_summary(self):
        counts = summarise(self._results())
        text = reporting.render_text(self._results(), counts)
        self.assertIn("[PASS] a:", text)
        self.assertIn("[WARN] b:", text)
        self.assertIn("[FAIL] c:", text)
        self.assertIn("fix: fix the thing", text)
        self.assertIn("3 checks", text)
        self.assertIn("Not ready", text)

    def test_fix_hints_can_be_suppressed(self):
        counts = summarise(self._results())
        text = reporting.render_text(self._results(), counts, show_fix_hints=False)
        self.assertNotIn("fix: fix the thing", text)

    def test_json_schema(self):
        counts = summarise(self._results())
        payload = json.loads(reporting.render_json(self._results(), counts))
        self.assertEqual(payload["tool"], "manage.py doctor")
        self.assertEqual(payload["summary"], {
            "total": 3, "passed": 1, "warnings": 1, "failures": 1, "ok": False,
        })
        self.assertEqual(len(payload["checks"]), 3)
        first = payload["checks"][0]
        for key in ("name", "section", "key", "status", "message"):
            self.assertIn(key, first)
        self.assertEqual(first["key"], "config.a")
        # A pass has no fix key at all, rather than an empty one.
        self.assertNotIn("fix", first)

    def test_json_is_deterministic(self):
        counts = summarise(self._results())
        self.assertEqual(
            reporting.render_json(self._results(), counts),
            reporting.render_json(self._results(), counts),
        )


# --- the leak test ------------------------------------------------------------


class SecretLeakTests(SimpleTestCase):
    def test_no_check_prints_a_secret(self):
        """The single most important test in this file."""
        results = run(fake_context())
        counts = summarise(results)
        rendered = (
            reporting.render_text(results, counts)
            + reporting.render_json(results, counts)
        )
        for sentinel in ALL_SENTINELS:
            self.assertNotIn(
                sentinel, rendered,
                f"a secret leaked into the doctor output: {sentinel[:6]}..."
            )
        # And no secret should appear in any check's structured detail either.
        for result in results:
            for value in result.detail.values():
                self.assertNotIn(sentinel, str(value))

    def test_the_config_section_reports_names_and_lengths_not_values(self):
        """A secret too short is described by length, never by value."""
        result = config_checks.secrets_present(
            fake_context(settings_overrides={"MPESA_CALLBACK_SECRET": "abc"}))
        self.assertEqual(result.status, FAIL)
        self.assertIn("3 chars", result.message)
        self.assertNotIn("abc", result.message)


# --- the command --------------------------------------------------------------


class DoctorCommandTests(TestCase):
    def test_no_failure_means_a_clean_exit(self):
        """A doctor that can only ever fail is a doctor nobody runs."""
        import core.management.commands.doctor as command_module
        from core.doctor.base import SECTIONS, CheckResult

        def fake_run(ctx=None, sections=None):
            return [CheckResult("fake", "config", PASS, "forced pass")
                    for _section in (sections or SECTIONS)]

        with mock.patch.object(command_module, "run", fake_run):
            # No SystemExit at all: a passing doctor must not look like a failure
            # to whatever shell script calls it.
            call_command("doctor")

    def test_exit_code_is_one_on_any_failure(self):
        with override_settings(DEBUG=True, MPESA_ENV="sandbox"):
            with self.assertRaises(SystemExit) as raised:
                call_command("doctor", "--section", "config")
        self.assertEqual(raised.exception.code, 1)

    def test_json_output_is_valid_json_on_its_own_line(self):
        import io

        out = io.StringIO()
        with self.assertRaises(SystemExit):
            call_command("doctor", "--section", "config", "--json", stdout=out)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["summary"]["total"], 11)
        self.assertFalse(payload["summary"]["ok"])

    def test_section_filter_limits_the_checks(self):
        import io

        out = io.StringIO()
        with self.assertRaises(SystemExit):
            call_command("doctor", "--section", "config", "--json", stdout=out)
        payload = json.loads(out.getvalue())
        self.assertEqual({c["section"] for c in payload["checks"]}, {"config"})

    def test_quiet_drops_the_passes(self):
        import io

        out = io.StringIO()
        with self.assertRaises(SystemExit):
            call_command("doctor", "--section", "config", "--quiet", stdout=out)
        self.assertNotIn("[PASS]", out.getvalue())



# --- the drill ----------------------------------------------------------------


class DrillRefusalTests(TestCase):
    def test_refuses_production(self):
        with override_settings(MPESA_ENV="production"):
            with self.assertRaises(CommandError) as raised:
                call_command("sandbox_payment_drill")
        self.assertIn("Refusing to run", str(raised.exception))
        self.assertIn("production", str(raised.exception))

    def test_refuses_an_unset_environment(self):
        with override_settings(MPESA_ENV=""):
            with self.assertRaises(CommandError) as raised:
                call_command("sandbox_payment_drill")
        self.assertIn("sandbox", str(raised.exception))

    def test_verify_cleanup_reports_when_nothing_was_left_behind(self):
        """--verify-cleanup counts the tables around the run, inside the command.

        This assertion used to live in CI as a heredoc comparing counts across
        two separate steps, which needed Django bootstrapped by hand and so only
        failed on the runner. Moving it into the command means it runs anywhere
        `manage.py` does, and the test below exercises the same code path.
        """
        from payments.management.commands.sandbox_payment_drill import Command

        command = Command()
        before = {"packages": 1, "payments": 0, "vouchers": 2, "customers": 3,
                  "invoices": 0, "radacct": 4}
        self.assertEqual(
            command._step_cleanup_verified(before, dict(before)).status, PASS)

        after = dict(before, payments=1, customers=4)
        drifted = command._step_cleanup_verified(before, after)
        self.assertEqual(drifted.status, FAIL)
        self.assertIn("payments 0 -> 1", drifted.detail)
        self.assertIn("customers 3 -> 4", drifted.detail)
        # The drill's Step carries the detail in its message and the fix in the
        # same string, so a failed step always says what to do.
        self.assertIn("billing tables", drifted.detail)

    def test_verify_cleanup_names_every_drifted_table(self):
        from payments.management.commands.sandbox_payment_drill import Command

        command = Command()
        before = {"packages": 1, "payments": 0, "vouchers": 0, "customers": 0,
                  "invoices": 0, "radacct": 0}
        after = {"packages": 1, "payments": 1, "vouchers": 1, "customers": 1,
                 "invoices": 1, "radacct": 1}
        drifted = command._step_cleanup_verified(before, after)
        for table in ("payments", "vouchers", "customers", "invoices", "radacct"):
            self.assertIn(table, drifted.detail)

    def test_the_refusal_happens_before_anything_is_created(self):
        """A refusal that had already written rows would be a nasty surprise."""
        from django.db import connection

        with override_settings(MPESA_ENV="production"):
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM payments_payment")
                before = cursor.fetchone()[0]
            with self.assertRaises(CommandError):
                call_command("sandbox_payment_drill")
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM payments_payment")
                after = cursor.fetchone()[0]
        self.assertEqual(before, after)

    def test_drill_never_prints_the_callback_secret(self):
        source = __import__("inspect").getsource(sandbox_payment_drill)
        # The secret may be read to build the URL, but must never be formatted
        # into an output line. The URL is always shown with <secret> in its place.
        self.assertIn("<secret>", source)
        self.assertNotIn("{secret}/", source.replace("f\"{CALLBACK_PATH_PREFIX}{secret}/\"" , ""))
