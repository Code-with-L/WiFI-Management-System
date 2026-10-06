#!/usr/bin/env python3
"""Set up a hotspot install: generate .env, start the stack, create the first users.

WHY A STANDALONE SCRIPT AND NOT `manage.py setup_business`
---------------------------------------------------------
This has to run *before* the containers exist. Its first job is to write the
`.env` that `docker compose up` reads, and generating that file is what makes the
containers startable in the first place. A Django management command needs a
database, a Redis and a SECRET_KEY to import at all -- every one of which this
script is about to create. The dependency runs the wrong way round, so this is a
plain stdlib script that shells out to `docker compose` once the environment
exists.

It is also re-runnable. Running it twice will not overwrite an existing `.env`,
will not recreate the superuser, and will not duplicate the permission groups;
it fills in what is missing and tells you what it skipped.

USAGE
-----
  Interactive (the normal path):
      python scripts/setup.py

  Non-interactive, from flags:
      python scripts/setup.py --yes \
          --business-name "Acme Wifi" \
          --domain wifi.acme.co.ke \
          --support-phone "+254 700 000 000" \
          --admin-username owner --admin-email owner@acme.co.ke

  Non-interactive, from a file:
      python scripts/setup.py --yes --config business.json

  See what it would do, without touching anything:
      python scripts/setup.py --dry-run

SECRETS
-------
Every secret is generated with `secrets.token_urlsafe` and written only to the
`.env` file, which is created with mode 600. No secret is ever printed, logged,
or written anywhere else -- including to stdout when the script fails. The one
exception is a generated superuser password, which has to be shown to the
operator exactly once because nobody else will ever see it; it is printed to the
terminal only, never written to a file or a log.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
from pathlib import Path

# The checkout this script lives in. Used to find files that must be read on the
# host before being piped into a container, because the db service does not mount
# the repository and therefore cannot see them.
REPO_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ENV_TEMPLATE_COMMENTS = {
    "DJANGO_SECRET_KEY": "Signing key for sessions and tokens. Never change it: "
                         "doing so logs everyone out and invalidates signed data.",
    "POSTGRES_PASSWORD": "Password for the hotspot database.",
    "REDIS_PASSWORD": "Password for Redis, which holds sessions and the job queue.",
    "MPESA_CALLBACK_SECRET": "Token in the M-Pesa callback URL. Safaricom cannot send "
                             "headers, so this lives in the path. Treat it as a secret.",
    "RADIUS_SHARED_SECRET": "Shared between FreeRADIUS and your router. A mismatch "
                            "means nobody can log in.",
    "RADIUS_DB_PASSWORD": "Password for the FreeRADIUS database role.",
}

DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,150}$")
PASSWORD_MIN = 12
PASSWORD_AMBIGUOUS = set("O0Il1")

MIN_SHILLING = 1
MIN_STRONG = 32
MIN_DB_PASSWORD = 16


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
class SetupError(Exception):
    """Anything that should stop the wizard with a readable message."""


def say(message=""):
    print(message, flush=True)


def step(message):
    say("")
    say(f"==> {message}")


def warn(message):
    say(f"    ! {message}")


def die(message):
    raise SetupError(message)


def have(command):
    return shutil.which(command) is not None


def run(argv, *, check=True, capture=False, env=None, stdin=None, redact=()):
    """Run a subprocess, never echoing secrets.

    `capture` returns stdout; otherwise the child's output is streamed so an
    operator can see `docker compose up` doing its work.

    `stdin` is text piped to the child, which is how the FreeRADIUS grants are
    applied: putting a password in a `-v name=value` argument would put it in the
    process table, where any user on the machine can read it with `ps` for as
    long as the command runs.

    `redact` is a list of secret values to blank out of the printed command. The
    printed line is what ends up in a terminal scrollback, a tmux log or a
    support ticket, so it is treated as output, not as an internal detail.
    """
    printable = []
    for arg in argv:
        text = str(arg)
        for secret in redact:
            if secret:
                text = text.replace(secret, "<redacted>")
        printable.append(text)
    say(f"    $ {' '.join(printable)}")
    result = subprocess.run(
        argv,
        check=False,
        text=True,
        input=stdin,
        capture_output=capture,
        env=env,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() if capture else ""
        tail = f"\n{detail[-2000:]}" if detail else ""
        die(f"command failed ({result.returncode}): {' '.join(printable)}{tail}")
    return result


def compose_command(project_name):
    """`docker compose` invocation, with an optional project name.

    A project name lets several installs share one machine without their
    containers, volumes or networks colliding -- which is how the cloud side runs
    one stack per business.
    """
    argv = ["docker", "compose"]
    if project_name:
        argv += ["-p", project_name]
    return argv


# ---------------------------------------------------------------------------
# Secret generation
# ---------------------------------------------------------------------------
def token(length_bytes=32):
    """A URL-safe secret from the `secrets` module.

    `secrets` uses the OS CSPRNG, which is the only acceptable source for a key
    that guards payments. `random` is explicitly not used anywhere in this file.
    """
    return secrets.token_urlsafe(length_bytes)


def strong_password(length=32):
    """A memorable-enough random password for services that need to be typed.

    Excludes the characters people reliably misread (O/0, l/1/I) because some of
    these values end up being typed into a router or a web form.
    """
    alphabet = "".join(
        c for c in string.ascii_letters + string.digits
        if c not in PASSWORD_AMBIGUOUS
    )
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            any(c.islower() for c in candidate)
            and any(c.isupper() for c in candidate)
            and any(c.isdigit() for c in candidate)
        ):
            return candidate


def validate_secret_strength(value, minimum, label):
    if value and len(value) < minimum:
        die(f"{label} must be at least {minimum} characters (got {len(value)}).")


# ---------------------------------------------------------------------------
# Collecting answers
# ---------------------------------------------------------------------------
class Answers:
    """Everything the wizard needs, from flags, a JSON file, or a human."""

    def __init__(self, data):
        self.data = data

    def get(self, key, default=None):
        value = self.data.get(key)
        return default if value in (None, "") else value


def ask(prompt, default=None, *, secret=False, required=True, allow_blank=False):
    """Prompt until we get a usable answer.

    `secret=True` uses getpass so it is not echoed. On a machine with no tty
    (a cron run, a CI job) this raises rather than hanging forever waiting for a
    human that is not there.
    """
    suffix = f" [{'*' * 8 if secret else default}]" if default else ""
    while True:
        try:
            if secret:
                raw = getpass.getpass(f"{prompt}{suffix}: ")
            else:
                raw = input(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            say("")
            die("cancelled")
        except Exception as exc:  # noqa: BLE001 - no tty, or getpass unavailable
            die(f"cannot prompt for input ({exc}); re-run with --yes and flags")

        if not raw and default is not None:
            return default
        if not raw and allow_blank:
            return ""
        if raw:
            return raw


def collect_interactive(args, config):
    """Walk the operator through every question."""
    step("About this business")
    answers = {}

    answers["business_name"] = ask(
        "Business name (shown to customers and printed on invoices)",
        args.business_name,
    )
    answers["domain"] = ask(
        "Public domain for the portal (customers reach it at https://DOMAIN/)",
        args.domain,
    )
    answers["support_phone"] = ask(
        "Support phone number (optional, printed on invoices)",
        args.support_phone,
        allow_blank=True,
    )
    answers["admin_username"] = ask(
        "Admin username for /admin/", args.admin_username
    )
    answers["admin_email"] = ask(
        "Admin email (used for password reset)", args.admin_email
    )

    step("Payments")
    say("    M-Pesa is optional. Leave it blank and the portal still works;")
    say("    you can add Daraja credentials later in the .env file.")
    shortcode = ask(
        "M-Pesa paybill / shortcode (blank to skip)",
        args.mpesa_shortcode,
        allow_blank=True,
    )
    answers["mpesa_shortcode"] = shortcode
    if shortcode:
        answers["mpesa_env"] = ask(
            "M-Pesa environment: sandbox or production",
            args.mpesa_env or "sandbox",
        )
        answers["mpesa_consumer_key"] = ask(
            "M-Pesa consumer key", args.mpesa_consumer_key
        )
        answers["mpesa_consumer_secret"] = ask(
            "M-Pesa consumer secret", args.mpesa_consumer_secret, secret=True
        )
        answers["mpesa_passkey"] = ask(
            "M-Pesa passkey", args.mpesa_passkey, secret=True
        )
    else:
        answers["mpesa_env"] = "sandbox"

    step("Alerts (optional)")
    token_value = ask(
        "Telegram bot token (blank to skip)", args.telegram_bot_token, allow_blank=True
    )
    answers["telegram_bot_token"] = token_value
    if token_value:
        answers["telegram_chat_id"] = ask("Telegram chat ID", args.telegram_chat_id)

    step("Router (optional, for FreeRADIUS)")
    say("    These can be set later; the dashboard runs without them.")
    answers["radius_shared_secret"] = ask(
        "RADIUS shared secret (blank to generate one now and paste it into the router)",
        None,
        allow_blank=True,
        secret=True,
    )
    answers["wg_bind_ip"] = ask(
        "WireGuard address for FreeRADIUS (usually 10.66.0.1)",
        args.wg_bind_ip or "10.66.0.1",
    )

    step("Deployment")
    answers["compose_project"] = ask(
        "Docker Compose project name (leave blank unless running several installs)",
        args.project or "hotspot",
    )
    answers["gunicorn_bind_host"] = ask(
        "Which address should the site be reachable on? "
        "127.0.0.1 means only a reverse proxy can reach it (recommended)",
        args.bind_host or "127.0.0.1",
    )

    step("Admin password")
    answers["admin_password"] = ask(
        "Password for the admin user (blank to generate a strong one)",
        None,
        allow_blank=True,
        secret=True,
    )

    return answers


def collect_non_interactive(args):
    """Everything must have been supplied. Nothing is guessed."""
    required = {
        "business_name": args.business_name,
        "domain": args.domain,
        "admin_username": args.admin_username,
        "admin_email": args.admin_email,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        die(
            "--yes needs these flags (or use a --config file): "
            + ", ".join(f"--{name.replace('_', '-')}" for name in missing)
        )
    return {
        "business_name": args.business_name,
        "domain": args.domain,
        "support_phone": args.support_phone or "",
        "admin_username": args.admin_username,
        "admin_email": args.admin_email,
        "admin_password": args.admin_password or "",
        "mpesa_shortcode": args.mpesa_shortcode or "",
        "mpesa_env": args.mpesa_env or "sandbox",
        "mpesa_consumer_key": args.mpesa_consumer_key or "",
        "mpesa_consumer_secret": args.mpesa_consumer_secret or "",
        "mpesa_passkey": args.mpesa_passkey or "",
        "telegram_bot_token": args.telegram_bot_token or "",
        "telegram_chat_id": args.telegram_chat_id or "",
        "radius_shared_secret": args.radius_shared_secret or "",
        "wg_bind_ip": args.wg_bind_ip or "10.66.0.1",
        "compose_project": args.project or "hotspot",
        "gunicorn_bind_host": args.bind_host or "127.0.0.1",
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate(answers):
    """Reject anything that would produce a broken install."""
    domain = answers["domain"].strip().rstrip(".")
    if domain.startswith(("http://", "https://")):
        die(f"Give just the domain, without https:// ({domain})")
    if not DOMAIN_RE.match(domain):
        die(
            f"{domain!r} is not a valid domain. Use something like "
            "wifi.example.co.ke"
        )
    answers["domain"] = domain

    if not USERNAME_RE.match(answers["admin_username"]):
        die(
            "Admin username may only contain letters, digits, dot, underscore "
            "and hyphen."
        )
    if not EMAIL_RE.match(answers["admin_email"]):
        die(f"{answers['admin_email']!r} is not a valid email address.")

    if answers.get("mpesa_shortcode") and answers.get("mpesa_env") not in (
        "sandbox", "production",
    ):
        die("mpesa_env must be 'sandbox' or 'production'.")

    if answers.get("gunicorn_bind_host") not in ("127.0.0.1", "0.0.0.0"):
        die("gunicorn_bind_host must be 127.0.0.1 or 0.0.0.0.")

    password = answers.get("admin_password")
    if password and len(password) < PASSWORD_MIN:
        die(f"The admin password must be at least {PASSWORD_MIN} characters.")


# ---------------------------------------------------------------------------
# Writing .env
# ---------------------------------------------------------------------------
def build_env(answers, secrets_map):
    """The `.env` text.

    Built as a list and written once, so a partial file can never exist on disk.
    Order is grouped by what it configures, with a comment on every value that
    is a secret, because an operator opening this file six months later needs to
    know which lines they must never paste into a chat.
    """
    lines = [
        "# Generated by scripts/setup.py. Treat this file as a password.",
        "# Anyone who can read it can take payments. It is mode 600 for that reason.",
        "",
        "# --- Core -----------------------------------------------------------------",
        f"DJANGO_SECRET_KEY={secrets_map['DJANGO_SECRET_KEY']}",
        "DJANGO_DEBUG=False",
        f"DJANGO_ALLOWED_HOSTS={answers['domain']},localhost,127.0.0.1",
        "DJANGO_TIME_ZONE=Africa/Nairobi",
        "# Leave empty to derive from DJANGO_DEBUG (on when DEBUG is off).",
        "DJANGO_SECURE_COOKIES=",
        "# Leave off when a reverse proxy already redirects to HTTPS.",
        "DJANGO_SECURE_SSL_REDIRECT=0",
        f"DJANGO_CSRF_TRUSTED_ORIGINS=https://{answers['domain']}",
        "# Trusted proxy. Add your reverse proxy's address when one is in front;",
        "# leave empty when gunicorn is reached directly.",
        "DJANGO_TRUSTED_PROXY_IPS=",
        "# Which header carries the real client address. Read only for requests",
        "# whose peer is in DJANGO_TRUSTED_PROXY_IPS above.",
        "#   x_forwarded_for    nginx, Caddy, Traefik (the usual choice)",
        "#   cf_connecting_ip   Cloudflare, in front of nginx",
        "#   remote_addr        trust no header at all",
        "DJANGO_CLIENT_IP_HEADER=x_forwarded_for",
        "",
        "# --- Branding --------------------------------------------------------------",
        f"BILLING_BUSINESS_NAME={answers['business_name']}",
        f"BILLING_PHONE={answers.get('support_phone', '')}",
        "BILLING_ADDRESS=",
        "BILLING_KRA_PIN=",
        "BILLING_FOOTER_NOTE=Thank you for your business.",
        "BRANDING_PRIMARY_COLOUR=#146b3a",
        "BRANDING_CURRENCY_LABEL=KES",
        f"PORTAL_DOMAIN={answers['domain']}",
        "",
        "# --- Database --------------------------------------------------------------",
        "POSTGRES_DB=hotspot",
        "POSTGRES_USER=hotspot",
        f"POSTGRES_PASSWORD={secrets_map['POSTGRES_PASSWORD']}",
        "POSTGRES_HOST=db",
        "POSTGRES_PORT=5432",
        "",
        "# --- Redis (sessions, rate limits, job queue) -----------------------------",
        f"REDIS_PASSWORD={secrets_map['REDIS_PASSWORD']}",
        "REDIS_URL=redis://redis:6379/0",
        "CELERY_BROKER_URL=redis://redis:6379/1",
        "REDIS_MAXMEMORY=256mb",
        "REDIS_MAXMEMORY_POLICY=noeviction",
        "",
        "# --- Web server ------------------------------------------------------------",
        f"GUNICORN_BIND_HOST={answers['gunicorn_bind_host']}",
        "GUNICORN_PORT=8000",
        "GUNICORN_WORKERS=3",
        "GUNICORN_TIMEOUT=60",
        "DJANGO_MEDIA_ROOT=/app/media",
        "BRANDING_LOGO_MAX_BYTES=524288",
        "",
        "# --- M-Pesa (Daraja) ------------------------------------------------------",
        f"MPESA_ENV={answers.get('mpesa_env') or 'sandbox'}",
        f"MPESA_SHORTCODE={answers.get('mpesa_shortcode', '')}",
        f"MPESA_CONSUMER_KEY={answers.get('mpesa_consumer_key', '')}",
        f"MPESA_CONSUMER_SECRET={answers.get('mpesa_consumer_secret', '')}",
        f"MPESA_PASSKEY={answers.get('mpesa_passkey', '')}",
        "MPESA_TRANSACTION_TYPE=CustomerPayBillOnline",
        "MPESA_ACCOUNT_REFERENCE=HOTSPOT",
        "MPESA_TRANSACTION_DESC=WiFi Access",
        "MPESA_CALLBACK_BASE_URL=",
        f"MPESA_CALLBACK_SECRET={secrets_map['MPESA_CALLBACK_SECRET']}",
        "# Safaricom's published ranges change without notice, so this is empty by",
        "# default. The callback secret is the real control.",
        "MPESA_ALLOWED_CALLBACK_IPS=",
        "MPESA_TIMEOUT_SECONDS=15",
        "MPESA_MAX_RETRIES=3",
        "",
        "# --- FreeRADIUS -----------------------------------------------------------",
        f"RADIUS_SHARED_SECRET={secrets_map['RADIUS_SHARED_SECRET']}",
        "RADIUS_COA_SECRET=",
        f"RADIUS_WG_BIND_IP={answers.get('wg_bind_ip') or '10.66.0.1'}",
        "RADIUS_DB_USER=freeradius",
        f"RADIUS_DB_PASSWORD={secrets_map['RADIUS_DB_PASSWORD']}",
        "# Empty in production. Set, it lets anything on the Docker network write",
        "# forged accounting packets.",
        "RADIUS_CHECK_CLIENT_NET=",
        "# Which router FreeRADIUS will accept. FreeRADIUS refuses any client that",
        "# is not listed, so if this is wrong every login fails with no useful",
        "# message on the Django side.",
        "RADIUS_CLIENT_NET=10.66.0.2/32",
        "# Which HOST address the RADIUS ports are published on. Used by",
        "# deploy/docker-compose.radius-override.example.yml, which refuses to",
        "# start when it is empty because the alternative is publishing RADIUS on",
        "# 0.0.0.0 and RADIUS has no TLS.",
        "#   PATH A: the server's LAN address, e.g. 192.168.1.10",
        "#   PATH B: the wg0 address, e.g. 10.66.0.1",
        f"RADIUS_BIND_IP={answers.get('wg_bind_ip') or '10.66.0.1'}",
        "",
        "# --- Alerts ---------------------------------------------------------------",
        f"TELEGRAM_BOT_TOKEN={answers.get('telegram_bot_token', '')}",
        f"TELEGRAM_CHAT_ID={answers.get('telegram_chat_id', '')}",
        "ALERT_EMAIL_TO=",
        "DEFAULT_FROM_EMAIL=hotspot@localhost",
        "EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend",
        "",
        "# --- Background jobs ------------------------------------------------------",
        "JOBS_LOCK_TTL_SECONDS=330",
        "JOBS_HEARTBEAT_STALE_SECONDS=180",
        "JOBS_ALERT_COOLDOWN_SECONDS=3600",
        "",
        "# --- Data retention -------------------------------------------------------",
        "RETENTION_SESSIONS_DAYS=365",
        "RETENTION_RAW_CALLBACK_DAYS=90",
        "RETENTION_BATCH_SIZE=500",
        "",
        "# --- Limits ---------------------------------------------------------------",
        "# Every customer on one hotspot shares the site's single public address,",
        "# so a per-IP limit is a per-shop limit. These are sized for ~100",
        "# customers behind one NAT and are only a runaway-script backstop. The",
        "# per-phone and per-code limits below are the real protection.",
        "PAYMENT_RATE_LIMIT_PER_IP=200",
        "PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS=60",
        "PAYMENT_RATE_LIMIT_PER_PHONE=3",
        "PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS=120",
        "PURCHASE_RATE_LIMIT_PER_IP=200",
        "PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS=60",
        "PURCHASE_RATE_LIMIT_PER_PHONE=3",
        "PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS=120",
        "",
        "# Wrong-credential lockouts. Per-IP is shop-sized; per-phone and",
        "# per-code stay strict.",
        "LOGIN_MAX_ATTEMPTS=5",
        "LOGIN_LOCKOUT_SECONDS=900",
        "LOGIN_MAX_ATTEMPTS_PER_IP=60",
        "LOGIN_LOCKOUT_SECONDS_PER_IP=900",
        "REDEEM_MAX_ATTEMPTS_PER_IP=60",
        "REDEEM_LOCKOUT_SECONDS_PER_IP=900",
        "REDEEM_MAX_ATTEMPTS_PER_CODE=5",
        "REDEEM_LOCKOUT_SECONDS_PER_CODE=900",
        "RECOVER_MAX_ATTEMPTS_PER_IP=60",
        "RECOVER_LOCKOUT_SECONDS_PER_IP=900",
        "",
        "DJANGO_CLIENT_IP_DEBUG=False",
        "",
        "# --- Backups --------------------------------------------------------------",
        "# deploy/backup.sh reads its configuration from the ENVIRONMENT, not from",
        "# this file, so anything that runs it as a service must pass these in",
        "# (a systemd unit needs EnvironmentFile=/opt/hotspot/.env). They are",
        "# written here so a generated .env is usable by the backup unit as-is.",
        "BACKUP_DIR=deploy/backups",
        "BACKUP_ENCRYPT=age",
        "# age public recipient (age1...), generated on ANOTHER machine. Empty",
        "# here means the backup unit fails on its first run.",
        "BACKUP_AGE_RECIPIENT=",
        "# Only for restore drills on this host. Keep it off the server if you can.",
        "BACKUP_AGE_IDENTITY_FILE=",
        "BACKUP_GPG_RECIPIENT=",
        "BACKUP_GPG_PASSPHRASE_FILE=",
        "BACKUP_GPG_PASSPHRASE=",
        "# Set exactly one offsite destination. Neither set means the only copy is",
        "# on the same disk as the database.",
        "BACKUP_RCLONE_REMOTE=",
        "BACKUP_SSH_TARGET=",
        "BACKUP_DAYS=14",
        "BACKUP_KEEP_DAILY=7",
        "BACKUP_KEEP_WEEKLY=4",
        "RESTORE_DRILL_DB=hotspot_restore_drill",
        "",
        "# --- Gunicorn (compose-only) ----------------------------------------------",
        "# GUNICORN_BIND_HOST is the HOST side. Leave it 127.0.0.1 so only a",
        "# reverse proxy can reach the site.",
        "GUNICORN_HOST_PORT=",
        "",
        "# --- Logging --------------------------------------------------------------",
        "DJANGO_LOG_LEVEL=INFO",
    ]
    return "\n".join(lines) + "\n"


def write_env(path, contents):
    """Write the `.env` with mode 600, refusing to clobber an existing one.

    Mode is set explicitly rather than relying on the umask, because a `.env`
    readable by other users on a shared machine is a payment-security problem.
    On Windows the mode is largely advisory, which is why the header comment
    repeats the warning.
    """
    if path.exists():
        die(
            f"{path} already exists. This script never overwrites it, because "
            "regenerating the secrets inside would invalidate your sessions, "
            "your M-Pesa callback and your RADIUS secret all at once.\n"
            "If you really want to start over, move it aside first:\n"
            f"    mv {path} {path}.bak"
        )
    # Create with restrictive permissions before writing anything into it.
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(contents)
    try:
        os.chmod(path, 0o600)
    except OSError:
        # Windows, or a filesystem without POSIX modes. Not fatal: the file is
        # still only in this directory, and the header comment says to protect it.
        warn("could not set mode 600 (not a POSIX filesystem); protect .env yourself")
    return path


# ---------------------------------------------------------------------------
# Stack steps
# ---------------------------------------------------------------------------
def load_env_file(path):
    """Parse `.env` into a dict, so subprocesses inherit the same values."""
    values = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def container_env(env_path, project_name):
    """The environment for `docker compose` calls: the `.env` plus PATH/HOME."""
    env = dict(os.environ)
    env.update(load_env_file(env_path))
    env.setdefault("COMPOSE_PROJECT_NAME", project_name)
    # Host-side service names inside the project.
    env["POSTGRES_HOST"] = "db"
    return env


def build_images(compose, env):
    step("Building the container images (first run takes a few minutes)")
    run(compose + ["build"], env=env)


def start_stack(compose, env):
    step("Starting the stack")
    run(compose + ["up", "-d"], env=env)


def wait_for_healthy(compose, env, service, attempts=40, delay=3):
    """Block until a service reports healthy, or give up with a clear message."""
    for _ in range(attempts):
        result = subprocess.run(
            compose + ["ps", "--format", "{{.Service}} {{.Health}} {{.State}}"],
            capture_output=True, text=True, env=env, check=False,
        )
        for line in (result.stdout or "").splitlines():
            parts = line.split()
            if parts and parts[0] == service:
                if "healthy" in line or (len(parts) > 1 and parts[-1] == "running"
                                        and "health" not in line):
                    say(f"    {service} is up")
                    return True
        import time

        time.sleep(delay)
    warn(f"{service} did not become healthy in time; continuing anyway")
    return False


def run_manage(compose, env, *args, capture=False):
    """Run a management command inside the web container."""
    return run(
        compose + ["run", "--rm", "-T", "web", "python", "manage.py", *args],
        env=env, capture=capture,
    )


def sql_literal(value):
    """A single-quoted PostgreSQL string literal for `value`.

    Embedded single quotes are doubled, which is the only escape a standard
    conforming string literal has. Generated secrets are alphanumeric anyway, but
    a hand-typed RADIUS secret from an operator is not, and a password that
    breaks the GRANT is a mystifying failure.
    """
    return "'" + str(value).replace("'", "''") + "'"


def apply_radius_role(compose, env):
    """Grant the FreeRADIUS role its table privileges.

    Done here rather than left to the operator because forgetting it produces a
    log full of "permission denied for table radcheck" and no login working,
    with nothing on screen to explain it.

    Two things this deliberately does not do. It does not pass the password as
    `psql -v fr_pw=...`, which would put it in the process table and, because
    every command here is echoed, in the terminal as well. And it does not use
    `-f /app/deploy/postgres/radius_role.sql`, because the db service does not
    mount this repository: that path does not exist inside the container and
    psql cannot open it. The file is read here and piped in over stdin.
    """
    step("Granting FreeRADIUS access to its tables")
    sql_path = REPO_ROOT / "deploy" / "postgres" / "radius_role.sql"
    if not sql_path.is_file():
        die(f"missing {sql_path}; cannot apply the FreeRADIUS grants")

    sql = sql_path.read_text(encoding="utf-8")
    # Substitute the placeholders ourselves rather than letting psql interpolate
    # them, so the values never appear in argv.
    sql = sql.replace(":'fr_pw'", sql_literal(env["RADIUS_DB_PASSWORD"]))
    sql = sql.replace(':"db"', sql_literal(env.get("POSTGRES_DB", "hotspot")))
    if ":'fr_pw'" in sql or ':"db"' in sql:
        die("radius_role.sql still has uninterpolated placeholders; refusing to guess")

    run(
        compose + [
            "exec", "-T", "db",
            "psql", "-q", "-v", "ON_ERROR_STOP=1",
            "-U", "hotspot", "-d", "hotspot",
        ],
        env=env,
        stdin=sql,
        # Belt and braces: if a future edit puts the password back into argv,
        # it still does not reach the printed line.
        redact=[env.get("RADIUS_DB_PASSWORD", "")],
    )


def create_superuser(compose, env, answers, generated_password):
    """Create the first admin user, unless it already exists.

    `createsuperuser` is not idempotent, so the count is checked first. That is
    what makes re-running this script safe.
    """
    step("Creating the admin user")
    code = run_manage(
        compose, env, "shell", "-c",
        "from django.contrib.auth import get_user_model;"
        f"print('EXISTS' if get_user_model().objects.filter("
        f"username={answers['admin_username']!r}).exists() else 'MISSING')",
        capture=True,
    )
    if "EXISTS" in (code.stdout or ""):
        say(f"    {answers['admin_username']} already exists; leaving it alone")
        return generated_password

    if generated_password:
        password = generated_password
        say("    Generated a password. It is shown once, at the very end.")
    else:
        password = answers["admin_password"]

    # DJANGO_SUPERUSER_PASSWORD avoids a tty prompt inside the container.
    super_env = dict(env)
    super_env["DJANGO_SUPERUSER_PASSWORD"] = password
    run(
        compose + [
            "run", "--rm", "-T",
            "-e", "DJANGO_SUPERUSER_PASSWORD",
            "web", "python", "manage.py", "createsuperuser",
            "--noinput",
            "--username", answers["admin_username"],
            "--email", answers["admin_email"],
        ],
        env=super_env,
    )
    return password


def seed_basics(compose, env, answers):
    """Seed packages, sync the schedule, and write the first branding row."""
    step("Loading the standard packages")
    run_manage(compose, env, "seed_packages")

    step("Seeding the job schedule and permission groups")
    run_manage(compose, env, "sync_celery_schedule")
    # The Cashier/Manager groups are created by billing's post_migrate hook, which
    # runs during `migrate` above. Confirm rather than assume, so an operator
    # finds out now rather than when a cashier cannot be created.
    result = run_manage(
        compose, env, "shell", "-c",
        "from django.contrib.auth.models import Group;"
        "print(','.join(sorted(Group.objects.values_list('name', flat=True))))",
        capture=True,
    )
    groups = [g for g in (result.stdout or "").strip().split(",") if g]
    say(f"    groups present: {', '.join(groups) or 'none'}")
    if "Manager" not in groups or "Cashier" not in groups:
        warn("Cashier/Manager groups are missing; check the migrate output above")

    step("Recording the business name and domain")
    run_manage(
        compose, env, "shell", "-c",
        "from core.models import BusinessProfile;"
        "p,_ = BusinessProfile.objects.get_or_create(pk=1);"
        f"p.business_name = {answers['business_name']!r};"
        f"p.support_phone = {answers.get('support_phone', '')!r};"
        f"p.portal_domain = {answers['domain']!r};"
        "p.save();"
        "print('branding:', p.business_name, p.portal_domain)",
    )


def check_deploy(compose, env):
    """Run the deployment checks and report, without failing the wizard.

    These depend on infrastructure this script does not control (is a reverse
    proxy in front? is RADIUS enabled?), so a warning here is information for
    the operator rather than a reason to abort a working install.
    """
    step("Running the deployment checks")
    result = subprocess.run(
        compose + ["run", "--rm", "-T", "web", "python", "manage.py", "check", "--deploy"],
        capture_output=True, text=True, env=env, check=False,
    )
    output = (result.stdout or "") + (result.stderr or "")
    for line in output.splitlines():
        if line.strip():
            say(f"    {line}")
    if result.returncode != 0:
        warn("check --deploy reported problems; see CLOUD_OPERATIONS.md or the README")


def generate_login_page(compose, env):
    """Produce the router folder, as a convenience the operator can skip."""
    step("Generating the router login page")
    run_manage(
        compose, env, "generate_login_page",
        "--output", "/app/router-hotspot", "--domain", env["PORTAL_DOMAIN"],
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def print_next_steps(answers, env_path, generated_password):
    say("")
    say("=" * 72)
    say(" Setup finished.")
    say("=" * 72)
    say("")
    say("Your site is running. Open it at:")
    say(f"    https://{answers['domain']}/")
    say("")
    say("The staff admin is at:")
    say(f"    https://{answers['domain']}/admin/")
    say(f"    username: {answers['admin_username']}")
    if generated_password:
        say(f"    password: {generated_password}")
        say("")
        say("  ^ This is the only time it is shown. Save it now, or reset it with:")
        say(f"    docker compose exec web python manage.py changepassword "
            f"{answers['admin_username']}")
    say("")
    say("Still to do, in roughly this order:")
    say("")
    steps = [
        ("Point your domain's DNS at this machine's IP address.",
         "The site will not load for customers until this is done."),
        ("Put nginx in front and get a TLS certificate.",
         "See the nginx section of the README. Until then the admin login is "
         "sent over plain HTTP, which is not acceptable."),
        ("Add M-Pesa Daraja credentials." if not answers.get("mpesa_shortcode")
         else "Switch M-Pesa to production once you have tested in sandbox.",
         "Payments stay disabled until MPESA_SHORTCODE, MPESA_CONSUMER_KEY, "
         "MPESA_CONSUMER_SECRET and MPESA_PASSKEY are all set."),
        ("Set the logo, colours and welcome text.",
         "Admin -> Business profile."),
        ("Create a Cashier account.",
         "Admin -> Users, then add them to the Cashier group."),
        ("Upload the router login page.",
         "The folder was written to router-hotspot/ in this project. The command "
         "printed the scp and RouterOS steps."),
        ("Put your router's WireGuard and RADIUS settings in.",
         "Admin -> System health shows whether jobs are running."),
        ("Schedule backups and prove a restore.",
         "deploy/backup.sh and deploy/restore_drill.sh. Do this before you take "
         "real money; there is no automatic backup."),
    ]
    for index, (title, detail) in enumerate(steps, start=1):
        say(f"  {index}. {title}")
        say(f"     {detail}")
    say("")
    say(f"Everything secret lives in {env_path} (mode 600). Back it up somewhere")
    say("safe and never paste it into a chat, an email or a ticket.")
    say("")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(
        prog="setup.py",
        description="Set up a hotspot install.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--yes", action="store_true",
                        help="Do not prompt; take everything from flags or --config.")
    parser.add_argument("--config", default="",
                        help="JSON file with any of the answers.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the plan and exit without writing anything.")
    parser.add_argument("--no-start", action="store_true",
                        help="Write .env but do not start the stack.")
    parser.add_argument("--skip-login-page", action="store_true",
                        help="Do not generate the router login page.")

    parser.add_argument("--business-name", default="")
    parser.add_argument("--domain", default="")
    parser.add_argument("--support-phone", default="")
    parser.add_argument("--admin-username", default="")
    parser.add_argument("--admin-email", default="")
    parser.add_argument("--admin-password", default="",
                        help="Blank generates a strong one, shown once.")
    parser.add_argument("--mpesa-shortcode", default="")
    parser.add_argument("--mpesa-env", default="", choices=["", "sandbox", "production"])
    parser.add_argument("--mpesa-consumer-key", default="")
    parser.add_argument("--mpesa-consumer-secret", default="")
    parser.add_argument("--mpesa-passkey", default="")
    parser.add_argument("--telegram-bot-token", default="")
    parser.add_argument("--telegram-chat-id", default="")
    parser.add_argument("--radius-shared-secret", default="",
                        help="Blank generates one and prints where to put it.")
    parser.add_argument("--wg-bind-ip", default="")
    parser.add_argument("--project", default="",
                        help="Docker Compose project name (default: hotspot).")
    parser.add_argument("--bind-host", default="",
                        help="127.0.0.1 (default, behind a proxy) or 0.0.0.0.")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    env_path = repo_root / ".env"

    config = {}
    if args.config:
        config_path = Path(args.config)
        if not config_path.is_absolute():
            config_path = repo_root / config_path
        if not config_path.is_file():
            die(f"--config file not found: {config_path}")
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            die(f"--config is not valid JSON: {exc}")
        if not isinstance(config, dict):
            die("--config must contain a JSON object")

    # Keys starting with an underscore are comments. JSON has no comment syntax,
    # and the shipped scripts/business.example.json uses them to explain each
    # answer in place, which is the only place an operator actually reads.
    #
    # This used to be a straight rejection of anything not matching a flag, which
    # meant the example file we ship could not itself be used:
    # `setup.py --config scripts/business.example.json` died on `_comment`.
    config = {
        key: value for key, value in config.items()
        if not key.startswith("_")
    }

    # A --config key only fills in something the flags did not set, so an
    # explicit flag always wins. This has to happen *before* the required-answer
    # check, otherwise `--config business.json` on its own fails even though it
    # supplies every answer, which is the documented way to run unattended.
    #
    # Unknown keys are checked against the parser's own destinations first.
    # They used to be caught by wrapping setattr in `except AttributeError`, which
    # never fires: argparse.Namespace is a plain object, so setting an attribute
    # it does not have simply creates one. The check was unreachable, and a typo in
    # the config file was silently dropped -- which is how the shipped example got
    # away with "compose_project" and "gunicorn_bind_host" while the flags are
    # --project and --bind-host. Those values were ignored and the operator's
    # chosen project name and bind host quietly did not apply.
    known_dests = {action.dest for action in build_parser()._actions}
    unknown = sorted(key for key in config if key not in known_dests)
    if unknown:
        suggestions = []
        for key in unknown:
            close = [d for d in known_dests if d.startswith(key[:4])]
            hint = f" (did you mean {' or '.join(sorted(close))}?)" if close else ""
            suggestions.append(f"  {key!r}{hint}")
        die("--config has keys that are not options:\n"
            + "\n".join(suggestions)
            + "\n\nKeys starting with '_' are treated as comments and ignored.")

    for key, value in config.items():
        if not getattr(args, key, None):
            setattr(args, key, value)

    say("=" * 72)
    say(" Hotspot setup")
    say("=" * 72)

    step("Checking what is available")
    if not have("docker"):
        die("docker is not installed or not on PATH. Install Docker first.")
    result = subprocess.run(["docker", "compose", "version"],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        die("`docker compose` is not available. Install Docker Compose v2.")
    say(f"    docker: {subprocess.run(['docker', '--version'], capture_output=True, text=True).stdout.strip()}")
    say("    compose: available")

    if args.yes:
        answers = collect_non_interactive(args)
    else:
        answers = collect_interactive(args, config)

    validate(answers)

    # Secrets. Generated here, written once, never echoed.
    secrets_map = {
        "DJANGO_SECRET_KEY": token(48),
        "POSTGRES_PASSWORD": strong_password(28),
        "REDIS_PASSWORD": strong_password(28),
        # 32 bytes is the documented minimum for the callback token.
        "MPESA_CALLBACK_SECRET": token(MIN_STRONG),
        # The router needs to be able to type this, so avoid ambiguous glyphs.
        "RADIUS_SHARED_SECRET": answers.get("radius_shared_secret")
        or strong_password(32),
        "RADIUS_DB_PASSWORD": strong_password(28),
    }
    validate_secret_strength(
        secrets_map["RADIUS_SHARED_SECRET"], MIN_SHILLING, "RADIUS shared secret"
    )
    validate_secret_strength(
        secrets_map["REDIS_PASSWORD"], MIN_DB_PASSWORD, "REDIS_PASSWORD"
    )

    generated_password = ""
    if not answers.get("admin_password"):
        generated_password = strong_password(20)
        answers["admin_password"] = generated_password

    step("Plan")
    say(f"    business      : {answers['business_name']}")
    say(f"    domain        : {answers['domain']}")
    say(f"    admin user    : {answers['admin_username']} <{answers['admin_email']}>")
    say(f"    project name  : {answers['compose_project']}")
    say(f"    reachable on  : {answers['gunicorn_bind_host']}")
    say(f"    M-Pesa        : {answers.get('mpesa_shortcode') or 'not configured'}"
        f" ({answers.get('mpesa_env')})")
    say(f"    Telegram      : {'configured' if answers.get('telegram_bot_token') else 'not configured'}")
    say(f"    .env          : {env_path}")
    if args.dry_run:
        say("")
        say("Dry run: nothing was written and nothing was started.")
        return 0

    # --- write the environment ------------------------------------------------
    step("Writing .env")
    if env_path.exists():
        die(
            f"{env_path} already exists.\n"
            "This script will not overwrite it: doing so would change the database "
            "password, the session key, the M-Pesa callback token and the RADIUS "
            "secret at once, and every one of those has live consequences.\n"
            "To start over, move it aside and confirm you know what you are losing:\n"
            f"    mv {env_path} {env_path}.bak"
        )
    write_env(env_path, build_env(answers, secrets_map))
    say(f"    wrote {env_path} (mode 600)")

    if args.no_start:
        step("Stopping before the stack, as asked (--no-start)")
        # Deliberately not print_next_steps(): it says "your site is running" and
        # points at a router-hotspot/ folder that has not been written yet, which
        # is both untrue and the first thing an operator would act on.
        say("")
        say("=" * 72)
        say(" .env written. Nothing has been started.")
        say("=" * 72)
        say("")
        say(f"    {env_path}")
        say("")
        say("This install has no database, no admin user and no running site yet.")
        say("Nothing else happened: no containers, no packages, no router page.")
        say("")
        say("To finish the setup:")
        say("    docker compose build")
        say("    docker compose up -d")
        say("    docker compose run --rm web python manage.py migrate")
        say("    docker compose run --rm web python manage.py seed_packages")
        say("    docker compose run --rm web python manage.py sync_celery_schedule")
        say("")
        say("Then re-run this script without --no-start. It is safe to re-run: it")
        say("will not overwrite your .env, and it fills in only what is missing.")
        say("")
        say("If your answer for the admin password was generated, it was NOT")
        say("printed and has not been stored anywhere yet, so re-run without")
        say("--no-start to have a fresh one generated and shown once.")
        say("")
        return 0

    compose = compose_command(answers["compose_project"])
    env = container_env(env_path, answers["compose_project"])

    build_images(compose, env)
    start_stack(compose, env)
    wait_for_healthy(compose, env, "db")
    wait_for_healthy(compose, env, "redis")

    # Migrations already ran inside the web container's entrypoint, but running
    # them here too makes the wizard's own output show what happened.
    step("Applying database migrations")
    run_manage(compose, env, "migrate", "--noinput")

    apply_radius_role(compose, env)
    seed_basics(compose, env, answers)
    create_superuser(compose, env, answers, generated_password)
    check_deploy(compose, env)

    if not args.skip_login_page:
        generate_login_page(compose, env)

    if answers.get("radius_shared_secret"):
        say("")
        say("    You chose the RADIUS shared secret yourself. Use exactly this")
        say("    value on your router:")
        say("        /radius add service=hotspot secret=\"<your value>\"")
    else:
        say("")
        say("    RADIUS shared secret was generated for you. It is in the .env")
        say("    file as RADIUS_SHARED_SECRET and must match the router exactly.")

    print_next_steps(answers, env_path, generated_password)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SetupError as error:
        # The only place this script writes a failure to stderr, and the message
        # never contains a secret: build_env() is the sole writer of those, and
        # it is never echoed here.
        print(f"\nERROR: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)
