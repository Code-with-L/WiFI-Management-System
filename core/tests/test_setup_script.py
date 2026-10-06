"""Tests for scripts/setup.py.

The wizard's job is to produce a working install from nothing, and the things
most likely to go wrong are all quiet: a weak secret, a `.env` written with the
wrong permissions, an existing `.env` silently clobbered, or a secret ending up
in a log or on stdout. Those get most of the attention here.

setup.py is a standalone stdlib script by design -- it has to run before the
containers exist -- so it is imported by path rather than as a module.
"""

import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from django.test import SimpleTestCase

# core/tests/test_setup_script.py -> parents[0]=tests, [1]=core, [2]=repo root
REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "setup.py"


def load_setup_module():
    """Import scripts/setup.py by path."""
    spec = importlib.util.spec_from_file_location("hotspot_setup_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup = load_setup_module()


class SecretGenerationTests(unittest.TestCase):
    def test_tokens_are_long_and_unique(self):
        values = {setup.token(32) for _ in range(50)}
        self.assertEqual(len(values), 50, "token() must not repeat")
        for value in values:
            self.assertGreaterEqual(len(value), 32)

    def test_tokens_are_url_safe(self):
        """They go in a URL path (the M-Pesa callback) and in a .env line."""
        for _ in range(20):
            value = setup.token(32)
            self.assertTrue(
                all(c.isalnum() or c in "-_" for c in value),
                f"{value!r} has a character that is not URL-safe",
            )

    def test_passwords_avoid_ambiguous_glyphs(self):
        """Some of these get typed into a router or a web form by a human."""
        for _ in range(30):
            password = setup.strong_password(24)
            for glyph in setup.PASSWORD_AMBIGUOUS:
                self.assertNotIn(glyph, password)

    def test_passwords_have_mixed_case_and_digits(self):
        for _ in range(20):
            password = setup.strong_password(24)
            self.assertTrue(any(c.islower() for c in password))
            self.assertTrue(any(c.isupper() for c in password))
            self.assertTrue(any(c.isdigit() for c in password))

    def test_passwords_are_the_requested_length(self):
        self.assertEqual(len(setup.strong_password(28)), 28)

    def test_it_uses_the_secrets_module_not_random(self):
        """A payment key from a predictable PRNG is not a payment key."""
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("import secrets", source)
        self.assertNotIn("import random", source)

    def test_short_secrets_are_rejected(self):
        with self.assertRaises(setup.SetupError):
            setup.validate_secret_strength("tooshort", 32, "Thing")


class ValidationTests(unittest.TestCase):
    def base(self, **overrides):
        answers = {
            "business_name": "Acme Wifi",
            "domain": "wifi.acme.co.ke",
            "support_phone": "",
            "admin_username": "owner",
            "admin_email": "owner@acme.co.ke",
            "admin_password": "correct horse battery",
            "mpesa_shortcode": "",
            "mpesa_env": "sandbox",
            "compose_project": "hotspot",
            "gunicorn_bind_host": "127.0.0.1",
        }
        answers.update(overrides)
        return answers

    def test_a_good_answers_set_validates(self):
        setup.validate(self.base())

    def test_the_domain_is_normalised(self):
        answers = self.base(domain="wifi.acme.co.ke.")
        setup.validate(answers)
        self.assertEqual(answers["domain"], "wifi.acme.co.ke")

    def test_a_domain_with_a_scheme_is_rejected(self):
        with self.assertRaises(setup.SetupError):
            setup.validate(self.base(domain="https://wifi.acme.co.ke"))

    def test_a_bogus_domain_is_rejected(self):
        for bad in ("not a domain", "wifi..example", "-x.example.com",
                    "wifi.example.com/path", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(setup.SetupError):
                    setup.validate(self.base(domain=bad))

    def test_a_bad_email_is_rejected(self):
        with self.assertRaises(setup.SetupError):
            setup.validate(self.base(admin_email="not-an-email"))

    def test_a_bad_username_is_rejected(self):
        for bad in ("has space", "quote'", "semi;colon"):
            with self.subTest(bad=bad):
                with self.assertRaises(setup.SetupError):
                    setup.validate(self.base(admin_username=bad))

    def test_a_short_admin_password_is_rejected(self):
        with self.assertRaises(setup.SetupError):
            setup.validate(self.base(admin_password="short"))

    def test_a_bad_bind_host_is_rejected(self):
        with self.assertRaises(setup.SetupError):
            setup.validate(self.base(gunicorn_bind_host="example.com"))

    def test_a_bad_mpesa_env_is_rejected(self):
        with self.assertRaises(setup.SetupError):
            setup.validate(self.base(mpesa_shortcode="174379",
                                     mpesa_env="live"))


class EnvWritingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env_path = self.tmp / ".env"
        self.answers = {
            "business_name": "Acme Wifi",
            "domain": "wifi.acme.co.ke",
            "support_phone": "+254 700 000 000",
            "admin_username": "owner",
            "admin_email": "owner@acme.co.ke",
            "mpesa_env": "sandbox",
            "mpesa_shortcode": "",
            "mpesa_consumer_key": "",
            "mpesa_consumer_secret": "",
            "mpesa_passkey": "",
            "telegram_bot_token": "",
            "telegram_chat_id": "",
            "wg_bind_ip": "10.66.0.1",
            "gunicorn_bind_host": "127.0.0.1",
        }
        self.secrets_map = {
            "DJANGO_SECRET_KEY": "s" * 64,
            "POSTGRES_PASSWORD": "p" * 28,
            "REDIS_PASSWORD": "r" * 28,
            "MPESA_CALLBACK_SECRET": "c" * 43,
            "RADIUS_SHARED_SECRET": "x" * 32,
            "RADIUS_DB_PASSWORD": "d" * 28,
        }

    def write(self):
        setup.write_env(self.env_path, setup.build_env(self.answers, self.secrets_map))
        return self.env_path.read_text(encoding="utf-8")

    def test_it_writes_every_secret_key(self):
        content = self.write()
        for key in self.secrets_map:
            self.assertIn(f"{key}=", content, f"{key} missing from the .env")

    def test_no_placeholder_survives(self):
        """`change-me` would make settings.py refuse to boot."""
        content = self.write()
        self.assertNotIn("change-me", content)

    def test_debug_is_off_by_default(self):
        self.assertIn("DJANGO_DEBUG=False", self.write())

    def test_secure_cookies_is_left_empty_to_derive(self):
        """Empty now means "derive from DEBUG", which is what the comment says."""
        self.assertIn("DJANGO_SECURE_COOKIES=", self.write())

    def test_the_domain_and_allowed_hosts_agree(self):
        content = self.write()
        self.assertIn("DJANGO_ALLOWED_HOSTS=wifi.acme.co.ke,", content)
        self.assertIn("PORTAL_DOMAIN=wifi.acme.co.ke", content)
        self.assertIn("DJANGO_CSRF_TRUSTED_ORIGINS=https://wifi.acme.co.ke", content)

    def test_the_broker_is_on_its_own_redis_database(self):
        content = self.write()
        self.assertIn("REDIS_URL=redis://redis:6379/0", content)
        self.assertIn("CELERY_BROKER_URL=redis://redis:6379/1", content)

    def test_retention_windows_are_written(self):
        content = self.write()
        self.assertIn("RETENTION_SESSIONS_DAYS=365", content)
        self.assertIn("RETENTION_RAW_CALLBACK_DAYS=90", content)

    def test_redis_uses_noeviction(self):
        """Queued payment jobs must never be evicted."""
        self.assertIn("REDIS_MAXMEMORY_POLICY=noeviction", self.write())

    def test_it_refuses_to_overwrite_an_existing_env(self):
        self.env_path.write_text("DJANGO_SECRET_KEY=existing\n", encoding="utf-8")
        with self.assertRaises(setup.SetupError) as caught:
            self.write()
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual(
            self.env_path.read_text(encoding="utf-8"),
            "DJANGO_SECRET_KEY=existing\n",
            "the existing file must be left exactly as it was",
        )

    def test_the_error_explains_how_to_recover(self):
        self.env_path.write_text("x\n", encoding="utf-8")
        with self.assertRaises(setup.SetupError) as caught:
            self.write()
        self.assertIn(".bak", str(caught.exception))

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_the_file_is_mode_600(self):
        self.write()
        mode = stat.S_IMODE(os.stat(self.env_path).st_mode)
        self.assertEqual(mode, 0o600, "a readable .env is a payment-security problem")

    def test_the_header_warns_that_it_is_a_secret(self):
        self.assertIn("Treat this file as a password", self.write())

    def test_a_value_containing_a_hash_is_written_verbatim(self):
        """A `#` inside a value is a comment to some .env parsers.

        Written verbatim rather than quoted, because the docker-compose `.env`
        format takes the whole rest of the line as the value. That is why the
        phone field is validated upstream rather than escaped here: an operator
        typing a `#` here is a data-entry problem, not something to paper over
        with quoting that would then be read back differently.
        """
        self.answers["support_phone"] = "+254 700 #4"
        line = [ln for ln in self.write().splitlines()
                if ln.startswith("BILLING_PHONE=")]
        self.assertEqual(line, ["BILLING_PHONE=+254 700 #4"])

    def test_env_parsing_round_trips(self):
        self.write()
        parsed = setup.load_env_file(self.env_path)
        self.assertEqual(parsed["DJANGO_DEBUG"], "False")
        self.assertEqual(parsed["PORTAL_DOMAIN"], "wifi.acme.co.ke")
        self.assertEqual(parsed["POSTGRES_PASSWORD"], "p" * 28)

    def test_load_env_file_ignores_comments_and_blanks(self):
        path = self.tmp / "x.env"
        path.write_text("# a comment\n\nA=1\nB=\n  # indented comment\n", encoding="utf-8")
        parsed = setup.load_env_file(path)
        self.assertEqual(parsed, {"A": "1", "B": ""})


class NoSecretLeakTests(unittest.TestCase):
    """The wizard must not print or log any secret.

    Checked against the source rather than only the runtime, because the risky
    paths are the error branches nobody exercises.
    """

    def setUp(self):
        self.source = SCRIPT.read_text(encoding="utf-8")

    def test_no_print_of_a_secret_value(self):
        for line in self.source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for secret_key in ("DJANGO_SECRET_KEY", "POSTGRES_PASSWORD",
                               "REDIS_PASSWORD", "MPESA_CALLBACK_SECRET",
                               "RADIUS_SHARED_SECRET", "RADIUS_DB_PASSWORD"):
                if secret_key in stripped and "=" in stripped:
                    # An assignment is fine; printing or logging it is not.
                    self.assertNotIn("say(", stripped,
                                     f"{stripped!r} prints a {secret_key}")
                    self.assertNotIn("print(", stripped)

    def test_the_subprocess_helper_does_not_log_the_env(self):
        """`run()` takes the env separately precisely so it is never echoed."""
        self.assertIn("capture=capture,", self.source)
        self.assertIn("env=env,", self.source)

    def test_only_the_superuser_password_is_ever_shown(self):
        """It has to be, once, or nobody can log in."""
        self.assertIn("generated_password", self.source)

    def test_failures_do_not_dump_the_environment(self):
        self.assertNotIn("os.environ.items()", self.source)
        self.assertNotIn("env.items()", self.source)


class ComposeCommandTests(unittest.TestCase):
    def test_the_project_name_is_included_when_given(self):
        argv = setup.compose_command("acme")
        self.assertEqual(argv[:2], ["docker", "compose"])
        self.assertIn("-p", argv)
        self.assertIn("acme", argv)

    def test_it_is_omitted_when_blank(self):
        self.assertNotIn("-p", setup.compose_command(""))


class ContainerEnvTests(unittest.TestCase):
    def test_hostnames_are_rewritten_for_the_compose_network(self):
        tmp = Path(tempfile.mkdtemp())
        env_file = tmp / ".env"
        env_file.write_text(
            "POSTGRES_HOST=localhost\nREDIS_PASSWORD=pw\n", encoding="utf-8"
        )
        env = setup.container_env(env_file, "acme")
        self.assertEqual(env["POSTGRES_HOST"], "db")
        self.assertEqual(env["REDIS_PASSWORD"], "pw")
        self.assertEqual(env["COMPOSE_PROJECT_NAME"], "acme")


class NonInteractiveCollectionTests(unittest.TestCase):
    """`--yes` must never guess and must never hang waiting for a human."""

    class Args:
        business_name = ""
        domain = ""
        support_phone = ""
        admin_username = ""
        admin_email = ""
        admin_password = ""
        mpesa_shortcode = ""
        mpesa_env = ""
        mpesa_consumer_key = ""
        mpesa_consumer_secret = ""
        mpesa_passkey = ""
        telegram_bot_token = ""
        telegram_chat_id = ""
        radius_shared_secret = ""
        wg_bind_ip = ""
        project = ""
        bind_host = ""

    def test_missing_required_answers_are_named(self):
        with self.assertRaises(setup.SetupError) as caught:
            setup.collect_non_interactive(self.Args())
        message = str(caught.exception)
        for name in ("--business-name", "--domain", "--admin-username",
                     "--admin-email"):
            self.assertIn(name, message)

    def test_supplied_answers_are_collected(self):
        args = self.Args()
        args.business_name = "Acme"
        args.domain = "wifi.acme.co.ke"
        args.admin_username = "owner"
        args.admin_email = "owner@acme.co.ke"
        answers = setup.collect_non_interactive(args)
        self.assertEqual(answers["business_name"], "Acme")
        self.assertEqual(answers["compose_project"], "hotspot")
        self.assertEqual(answers["gunicorn_bind_host"], "127.0.0.1")


class ConfigFileTests(unittest.TestCase):
    """`--config business.json` must be enough on its own.

    Regression: the config was merged *after* the required-answer check, so the
    documented unattended path failed with "needs these flags" even though the
    file supplied every answer.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_config_keys_become_defaults_for_flags(self):
        """The merge the CLI performs: a config key fills an unset flag."""
        config = {
            "business_name": "From Config",
            "domain": "wifi.config.co.ke",
            "admin_username": "cfguser",
            "admin_email": "cfg@config.co.ke",
        }
        parser = setup.build_parser()
        parsed = parser.parse_args(["--yes"])
        for key, value in config.items():
            if not getattr(parsed, key, None):
                setattr(parsed, key, value)
        answers = setup.collect_non_interactive(parsed)
        self.assertEqual(answers["business_name"], "From Config")
        self.assertEqual(answers["domain"], "wifi.config.co.ke")
        self.assertEqual(answers["admin_username"], "cfguser")

    def test_every_config_key_maps_to_a_real_flag(self):
        """An unknown key is a typo, and a typo must not be silently ignored."""
        parser = setup.build_parser()
        destinations = {action.dest for action in parser._actions}
        known = {
            "business_name", "domain", "support_phone", "admin_username",
            "admin_email", "admin_password", "mpesa_shortcode", "mpesa_env",
            "mpesa_consumer_key", "mpesa_consumer_secret", "mpesa_passkey",
            "telegram_bot_token", "telegram_chat_id", "radius_shared_secret",
            "wg_bind_ip", "project", "bind_host",
        }
        self.assertTrue(known.issubset(destinations),
                        f"config keys without a flag: {known - destinations}")

    def test_the_shipped_example_config_is_valid_json(self):
        """Guards the documented unattended path against a malformed example."""
        example = REPO / "scripts" / "business.example.json"
        self.assertTrue(example.is_file(),
                        "the README documents a JSON path, so ship an example")
        data = json.loads(example.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)
        for key in ("business_name", "domain", "admin_username", "admin_email"):
            self.assertIn(key, data)

    def test_the_shipped_example_actually_loads(self):
        """The example we ship must be usable as the example.

        Regression: every `_`-prefixed key in it was rejected as an unknown
        option, so `setup.py --config scripts/business.example.json` -- the
        command the documentation tells an operator to run -- died immediately
        with "--config has an unknown key '_comment'". The test above only
        checked the file parsed as JSON, which it did; it never checked that
        main() would accept it.

        Two bugs, actually. The `_comment` keys, and then `compose_project` /
        `gunicorn_bind_host`, which are not the flags `--project` /
        `--bind-host`. Those were dropped *silently*, because the unknown-key
        check was wrapped around a setattr that cannot fail.
        """
        example = REPO / "scripts" / "business.example.json"
        data = json.loads(example.read_text(encoding="utf-8"))

        parser = setup.build_parser()
        destinations = {action.dest for action in parser._actions}

        # Underscore keys are comments and are dropped before the merge, so
        # what remains must all be real flags.
        real_keys = {k for k in data if not k.startswith("_")}
        unknown = {key for key in real_keys if key not in destinations}
        self.assertEqual(
            unknown, set(),
            f"{example.name} has keys that are not CLI flags: {unknown}. "
            f"Check the dest names against `setup.py --help`.",
        )

        # The keys that were wrong have to be the fixed ones, so that a future
        # "tidying" of the example cannot reintroduce the same mistake.
        self.assertIn("project", data, "the flag is --project, so the key is 'project'")
        self.assertIn("bind_host", data,
                      "the flag is --bind-host, so the key is 'bind_host'")
        self.assertNotIn("compose_project", data)
        self.assertNotIn("gunicorn_bind_host", data)

    def test_main_gets_past_config_validation_for_the_example(self):
        """Prove main() accepts the file, not just that the JSON parses.

        The point of this test is narrow: the example must survive the config
        merge. Where it stops afterwards depends on the machine, and the first
        version of this test assumed one particular machine and failed on the
        other.

        Inside the app container there is no docker CLI, so main() stops at the
        docker check. On a CI runner docker is installed, so with the same
        --dry-run it runs to completion and returns 0. Both are correct outcomes
        and neither says anything about the config; only a complaint about the
        keys does.
        """
        example = REPO / "scripts" / "business.example.json"
        message = self.run_main(["--dry-run", "--yes", "--config", str(example)])
        self.assertNotIn(
            "not options", message,
            "main() rejected the example's keys:\n" + message,
        )
        self.assertNotIn("unknown key", message)
        self.assertNotIn("needs these flags", message)

    @staticmethod
    def run_main(argv):
        """main()'s error message, with its banner output kept out of the log.

        Returns "" when main() completed rather than raising, because that is a
        legitimate outcome and the caller has to distinguish it from a rejection.

        Calling main() prints a multi-line banner, which lands in the middle of
        the test report and makes a passing run look like it failed.
        """
        import contextlib
        import io

        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                setup.main(argv)
        except setup.SetupError as exc:
            return str(exc)
        return ""

    def test_a_genuinely_unknown_key_is_rejected_loudly(self):
        """The check that was dead code, now proven alive.

        Regression: the guard was `except AttributeError` around setattr on an
        argparse.Namespace, which simply creates the attribute. Unknown keys were
        never reported, so a typo in a config file meant a required answer stayed
        empty with no clue why.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({
                "business_name": "Acme",
                "domain": "wifi.acme.co.ke",
                "admin_username": "owner",
                "admin_email": "owner@acme.co.ke",
                "bussiness_name_typo": "Acme",     # transposed
                "nonsense": 1,
            }), encoding="utf-8")

            message = self.run_main(["--dry-run", "--yes", "--config", str(bad)])
            self.assertIn("not options", message)
            self.assertIn("nonsense", message)
            self.assertIn("bussiness_name_typo", message)
            # And it should say the useful thing about comment keys, since the
            # example relies on them.
            self.assertIn("comments", message.lower())

    def test_underscore_keys_are_treated_as_comments(self):
        """JSON has no comments, so the example uses _-prefixed keys for them."""
        data = json.loads(
            (REPO / "scripts" / "business.example.json").read_text(encoding="utf-8")
        )
        comments = [k for k in data if k.startswith("_")]
        self.assertTrue(comments,
                        "the example should still carry its explanatory keys")

    def test_underscore_keys_do_not_need_to_be_flags(self):
        """The whole point: comment keys are never validated as options."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "c.json"
            cfg.write_text(json.dumps({
                "business_name": "Acme",
                "domain": "wifi.acme.co.ke",
                "admin_username": "owner",
                "admin_email": "owner@acme.co.ke",
                "_a_comment": "ignored",
                "_another": ["also", "ignored"],
            }), encoding="utf-8")
            message = self.run_main(["--dry-run", "--yes", "--config", str(cfg)])
            self.assertNotIn("_a_comment", message)


class SqlLiteralTests(unittest.TestCase):
    """Quoting for the FreeRADIUS grant, which is now piped over stdin."""

    def test_plain_secret_is_quoted(self):
        self.assertEqual(setup.sql_literal("hunter2"), "'hunter2'")

    def test_embedded_single_quote_is_doubled(self):
        # A hand-typed RADIUS secret can contain a quote. Unescaped, it closes
        # the literal and the GRANT either errors or -- worse -- succeeds with a
        # different password than the role actually has.
        self.assertEqual(setup.sql_literal("it's"), "'it''s'")
        self.assertEqual(setup.sql_literal("''"), "''''''")

    def test_backslash_is_left_alone(self):
        # Standard_conforming_strings is on, so a backslash inside a literal is
        # itself, not an escape.
        self.assertEqual(setup.sql_literal("a\\b"), "'a\\b'")

    def test_generated_secret_round_trips(self):
        secret = setup.token(24)
        self.assertTrue(setup.sql_literal(secret).startswith("'"))
        self.assertTrue(setup.sql_literal(secret).endswith("'"))


class RadiusRoleSqlTests(unittest.TestCase):
    """The grant SQL must reach psql without the password touching argv.

    Regression: it used to be `psql -v fr_pw=<secret> -f /app/deploy/...`. The db
    service does not mount the repository, so that path did not exist inside the
    container, and the password was in the process table and in the echoed
    command line.
    """

    def test_sql_file_exists_on_the_host(self):
        self.assertTrue(
            (REPO / "deploy" / "postgres" / "radius_role.sql").is_file(),
            "the wizard reads this file to pipe it into the db container",
        )

    def test_no_psql_invocation_carries_the_password_in_argv(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn(
            'f"fr_pw=', source,
            "the password must not be formatted into a psql argument",
        )
        self.assertNotIn(
            "-f\", \"/app/deploy/postgres/radius_role.sql", source,
            "the db container has no /app mount, so -f cannot name the file",
        )

    def test_the_grant_passes_both_placeholders_the_sql_needs(self):
        """radius_role.sql interpolates :'fr_pw' AND :"db".

        Missing the second made `GRANT CONNECT ON DATABASE ""` name an empty
        database. ON_ERROR_STOP plus a check for leftovers keeps that class of
        mistake from being silent.
        """
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn(":'fr_pw'", source)
        self.assertIn(':"db"', source)
        self.assertIn("ON_ERROR_STOP", source)
        self.assertIn("uninterpolated placeholders", source)

    def test_run_redacts_secrets_from_the_printed_command(self):
        """The echoed command line is output, so it gets the same treatment."""
        import io
        import contextlib

        secret = "super-secret-value"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            # A harmless command; the point is what run() prints.
            setup.run(
                ["python", "-c", "print('x')", secret],
                env=dict(os.environ),
                capture=True,
                redact=[secret],
            )
        printed = buffer.getvalue()
        self.assertNotIn(secret, printed,
                         "a redacted secret reached the terminal")
        self.assertIn("<redacted>", printed)

    def test_run_still_prints_unredacted_arguments(self):
        """Redaction must not swallow the useful part of the command."""
        import io
        import contextlib

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            setup.run(
                ["python", "-c", "print('x')", "harmless"],
                env=dict(os.environ),
                capture=True,
            )
        printed = buffer.getvalue()
        self.assertIn("harmless", printed)
        self.assertNotIn("<redacted>", printed)


class NoStartTests(unittest.TestCase):
    """`--no-start` writes .env and stops.

    Regression: it used to call print_next_steps(), which says "your site is
    running", gives an admin URL, and points at a router-hotspot/ folder that is
    only written later. Every one of those claims was false, and an operator
    acting on them would be debugging a site that does not exist.
    """

    @staticmethod
    def _no_start_block():
        source = SCRIPT.read_text(encoding="utf-8")
        marker = source.index("if args.no_start:")
        return source[marker:marker + 2000]

    def test_no_start_does_not_call_the_running_summary(self):
        # Searched line by line with comments stripped, because the block
        # explains this decision in a comment that names the very function it is
        # careful not to call.
        block = self._no_start_block()
        code = "\n".join(
            line for line in block.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotRegex(
            code, r"(?m)^\s*print_next_steps\(",
            "--no-start must not reuse the 'setup finished' next steps",
        )

    def test_no_start_does_not_claim_the_site_is_running(self):
        block = self._no_start_block()
        code = "\n".join(
            line for line in block.splitlines()
            if not line.lstrip().startswith("#")
        )
        for claim in ("Your site is running", "The staff admin is at"):
            self.assertNotIn(claim, code)

    def test_no_start_tells_the_operator_what_to_do_instead(self):
        code = self._no_start_block()
        self.assertIn("Nothing has been started", code)
        self.assertIn("docker compose up -d", code)
        # It must say the state is unfinished, not imply there is an admin user.
        self.assertIn("no admin user", code)

    def test_the_shared_next_steps_still_describe_a_started_stack(self):
        """The started path keeps its normal, accurate summary."""
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("Your site is running", source)
        self.assertIn("print_next_steps(answers, env_path, generated_password)",
                      source)


class ScriptContractTests(SimpleTestCase):
    def test_the_script_is_stdlib_only(self):
        """It has to run before any dependency is installed."""
        source = SCRIPT.read_text(encoding="utf-8")
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith(("import ", "from ")):
                self.assertNotIn("django", stripped.lower())
                self.assertNotIn("celery", stripped.lower())

    def test_it_documents_why_it_is_not_a_management_command(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("WHY A STANDALONE SCRIPT", source)

    def test_next_steps_cover_the_money_safety_items(self):
        """An install that takes payments without TLS or backups is not ready."""
        source = SCRIPT.read_text(encoding="utf-8")
        for topic in ("TLS", "backup", "Cashier", "M-Pesa", "restore"):
            self.assertIn(topic, source, f"next steps never mention {topic}")
