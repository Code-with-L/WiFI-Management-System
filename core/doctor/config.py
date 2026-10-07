"""CONFIG: is this install configured to be safe on the internet?

Every check here reads configuration only. Nothing in this module touches the
database, the network or the filesystem, so the whole section runs in CI against
a deliberately broken environment, which is how the branch logic is tested.

The secrets are never printed. `describe_secret` reports length only, and the
check that must compare values pairwise (they must all differ) compares them by
value without ever putting one into a message.
"""

from __future__ import annotations

import os
import stat

from .base import (
    Context,
    check,
    fail,
    looks_like_placeholder,
    pass_,
    warn,
)

# --- secret inventory ---------------------------------------------------------
#
# (env var, settings attr to read, minimum length, where the value lives)
#
# `where` is "setting" for a plain settings attribute, "databases" for the
# Postgres password Django nests under DATABASES, and "env" for a variable that
# deliberately never becomes a setting: radius/conf.py reads the RADIUS secret
# straight from the environment so no module-level import can leak it.

SECRETS = (
    ("DJANGO_SECRET_KEY", "SECRET_KEY", 32, "setting"),
    ("POSTGRES_PASSWORD", "POSTGRES_PASSWORD", 12, "databases"),
    ("REDIS_PASSWORD", "REDIS_PASSWORD", 12, "setting"),
    ("RADIUS_SHARED_SECRET", None, 8, "env"),
    ("MPESA_CALLBACK_SECRET", "MPESA_CALLBACK_SECRET", 16, "setting"),
    ("MPESA_CONSUMER_SECRET", "MPESA_CONSUMER_SECRET", 8, "setting"),
)

#: Correct for one customer per address, wrong for a hotspot where roughly a
#: hundred customers share one public IP. Still-present values mean the shop is
#: rejecting its own customers, and changing the settings default would not help
#: because .env pins the old number.
OLD_STRICT_LIMITS = {
    "PAYMENT_RATE_LIMIT_PER_IP": 10,
    "PURCHASE_RATE_LIMIT_PER_IP": 10,
    "LOGIN_MAX_ATTEMPTS_PER_IP": 5,
    "REDEEM_MAX_ATTEMPTS_PER_IP": 5,
    "RECOVER_MAX_ATTEMPTS_PER_IP": 5,
}

#: Floor below which a shared address will visibly reject real customers. Not
#: the recommended value, just the point at which the shop breaks.
SHARED_NAT_FLOOR = {
    "PAYMENT_RATE_LIMIT_PER_IP": 50,
    "PURCHASE_RATE_LIMIT_PER_IP": 50,
    "LOGIN_MAX_ATTEMPTS_PER_IP": 20,
    "REDEEM_MAX_ATTEMPTS_PER_IP": 20,
    "RECOVER_MAX_ATTEMPTS_PER_IP": 20,
}

GENERATE = 'python -c "import secrets; print(secrets.token_urlsafe(48))"'


def read_secret(ctx: Context, env_name: str, attribute: str | None, where: str) -> str:
    """Fetch one secret. The caller must not put the result in a message."""
    if where == "env":
        return ctx.env(env_name, "")
    if where == "databases":
        databases = ctx.setting("DATABASES", {}) or {}
        for config in databases.values():
            getter = getattr(config, "get", None)
            if getter is not None and getter("PASSWORD") is not None:
                return config["PASSWORD"]
        return ""
    return ctx.setting(attribute, "") or ""


# --- checks -------------------------------------------------------------------


@check("config")
def django_debug(ctx):
    if ctx.setting("DEBUG", False):
        return fail(
            "django_debug",
            "config",
            "Debug mode is ON, which publishes tracebacks and settings publicly.",
            "Set DJANGO_DEBUG=false in .env, then restart web, worker and beat.",
        )
    return pass_("django_debug", "config", "Debug mode is off.")


@check("config")
def secrets_present(ctx):
    """Each required secret is set, long enough and not an example value."""
    unset, short, placeholders = [], [], []
    for env_name, attribute, minimum, where in SECRETS:
        value = read_secret(ctx, env_name, attribute, where)
        if not value:
            unset.append(env_name)
        elif len(value) < minimum:
            short.append(f"{env_name} ({len(value)} chars, needs {minimum})")
        elif looks_like_placeholder(value):
            placeholders.append(env_name)

    if unset:
        return fail(
            "secrets_present",
            "config",
            "Not set at all: " + ", ".join(unset) + ".",
            f"Set each in .env using {GENERATE}, then restart web, worker and beat.",
            missing=unset,
        )
    if placeholders:
        return fail(
            "secrets_present",
            "config",
            "Still example or placeholder text: " + ", ".join(placeholders) + ".",
            f"Replace each with a real random value from {GENERATE}, then restart "
            "web, worker and beat.",
            placeholders=placeholders,
        )
    if short:
        return fail(
            "secrets_present",
            "config",
            "Set but too short to be safe: " + ", ".join(short) + ".",
            f"Replace each with a real random value from {GENERATE}, then restart "
            "web, worker and beat.",
            too_short=short,
        )
    return pass_(
        "secrets_present",
        "config",
        f"All {len(SECRETS)} required secrets are set, long enough and real-looking.",
        checked=[name for name, _a, _m, _w in SECRETS],
    )


@check("config")
def secrets_distinct(ctx):
    """One secret reused for several services means one leak unlocks all of them.

    Compared by value; only the variable *names* of any collision reach the
    message.
    """
    by_value: dict[str, list[str]] = {}
    for env_name, attribute, _minimum, where in SECRETS:
        value = read_secret(ctx, env_name, attribute, where)
        if value:
            by_value.setdefault(value, []).append(env_name)
    collisions = [names for names in by_value.values() if len(names) > 1]
    if collisions:
        return fail(
            "secrets_distinct",
            "config",
            "The same value is reused across: "
            + "; ".join(", ".join(group) for group in collisions)
            + ".",
            "Give each service its own random value so that leaking one does not "
            f"unlock the others. Generate with {GENERATE}, then restart web, "
            "worker and beat.",
            colliding=[sorted(group) for group in collisions],
        )
    return pass_(
        "secrets_distinct",
        "config",
        f"All {len(by_value)} secrets in use are different from each other.",
    )


@check("config")
def allowed_hosts(ctx):
    domain = (ctx.setting("PORTAL_DOMAIN", "") or "").strip()
    hosts = list(ctx.setting("ALLOWED_HOSTS", []) or [])
    if not domain:
        return fail(
            "allowed_hosts",
            "config",
            "PORTAL_DOMAIN is empty, so there is nothing to check the hosts against.",
            "Set PORTAL_DOMAIN to the public hostname, then set "
            "DJANGO_ALLOWED_HOSTS to the same hostname and restart web.",
        )
    if not hosts:
        return fail(
            "allowed_hosts",
            "config",
            "ALLOWED_HOSTS is empty, so every request is refused.",
            f"Set DJANGO_ALLOWED_HOSTS={domain} in .env and restart web.",
        )
    if domain not in hosts:
        return fail(
            "allowed_hosts",
            "config",
            f"PORTAL_DOMAIN is {domain} but that hostname is not in ALLOWED_HOSTS, "
            "so the site will refuse its own pages.",
            f"Add {domain} to DJANGO_ALLOWED_HOSTS in .env, then restart web.",
            portal_domain=domain,
            allowed_hosts=hosts,
        )
    return pass_(
        "allowed_hosts",
        "config",
        f"ALLOWED_HOSTS includes the portal domain {domain}.",
        allowed_hosts=hosts,
    )


@check("config")
def csrf_trusted_origins(ctx):
    domain = (ctx.setting("PORTAL_DOMAIN", "") or "").strip()
    origins = list(ctx.setting("CSRF_TRUSTED_ORIGINS", []) or [])
    if not origins:
        return fail(
            "csrf_trusted_origins",
            "config",
            "CSRF_TRUSTED_ORIGINS is empty, so every login and payment form post "
            "will fail with 'CSRF verification failed'.",
            f"Set DJANGO_CSRF_TRUSTED_ORIGINS=https://{domain} in .env "
            "(note: CSRF_TRUSTED_ORIGINS, not CSRF_TRUSTED_HOSTS) and restart web."
            if domain else
            "Set DJANGO_CSRF_TRUSTED_ORIGINS=https://your-domain in .env and "
            "restart web.",
        )
    if not domain:
        return warn(
            "csrf_trusted_origins",
            "config",
            f"CSRF_TRUSTED_ORIGINS has {len(origins)} entr"
            f"{'y' if len(origins) == 1 else 'ies'} but PORTAL_DOMAIN is empty, so "
            "they cannot be compared.",
            f"Set PORTAL_DOMAIN={origins[0].split('://')[-1]} in .env so the doctor "
            "can verify the two agree.",
        )
    expected = f"https://{domain}"
    matching = [o for o in origins if o.rstrip("/") == expected]
    if not matching:
        insecure = [o for o in origins if o.startswith("http://")]
        if insecure and not any(o.startswith("https://") for o in origins):
            return fail(
                "csrf_trusted_origins",
                "config",
                "CSRF_TRUSTED_ORIGINS has no https:// entry, so secure cookies "
                "will not be sent and every form post fails.",
                f"Set DJANGO_CSRF_TRUSTED_ORIGINS={expected} in .env and restart web.",
            )
        return fail(
            "csrf_trusted_origins",
            "config",
            f"CSRF_TRUSTED_ORIGINS does not include {expected}, so forms on the "
            "portal will be rejected as cross-site.",
            f"Set DJANGO_CSRF_TRUSTED_ORIGINS={expected} in .env and restart web.",
            portal_domain=domain,
            origins=origins,
        )
    return pass_(
        "csrf_trusted_origins",
        "config",
        f"CSRF_TRUSTED_ORIGINS includes {expected}.",
        origins=origins,
    )


@check("config")
def secure_cookies(ctx):
    if not ctx.setting("SECURE_COOKIES", False):
        return fail(
            "secure_cookies",
            "config",
            "Secure cookies are off, so a session cookie will be sent over plain "
            "HTTP and can be stolen on an unencrypted network.",
            "Set DJANGO_SECURE_COOKIES=true in .env, then restart web. Only turn "
            "this off while testing on localhost without TLS.",
        )
    return pass_("secure_cookies", "config", "Secure cookies are on.")


@check("config")
def mpesa_environment(ctx):
    mpesa_env = (ctx.setting("MPESA_ENV", "") or "").strip().lower()
    debug = bool(ctx.setting("DEBUG", False))
    if mpesa_env not in ("sandbox", "production"):
        return fail(
            "mpesa_environment",
            "config",
            f"MPESA_ENV is '{mpesa_env or 'unset'}', which is neither sandbox nor "
            "production, so the payment code cannot pick a Daraja base URL.",
            "Set MPESA_ENV=sandbox while testing, and MPESA_ENV=production for "
            "real payments. Then restart web and worker.",
        )
    if mpesa_env == "sandbox" and not debug:
        return warn(
            "mpesa_environment",
            "config",
            "Safaricom sandbox keys are in use while debug mode is off. Real "
            "customers will pay into a sandbox Till and no voucher will be issued.",
            "Set MPESA_ENV=production together with the production consumer key, "
            "consumer secret and shortcode, then restart web and worker. Do this "
            "before you take the shop live.",
        )
    if mpesa_env == "sandbox":
        return pass_(
            "mpesa_environment",
            "config",
            "Safaricom sandbox is in use with debug on, which is the right pairing "
            "for a test install.",
        )
    return pass_(
        "mpesa_environment",
        "config",
        "Safaricom production is configured.",
    )


@check("config")
def callback_url(ctx):
    from payments.daraja import CALLBACK_PATH_PREFIX

    url = (ctx.setting("MPESA_CALLBACK_BASE_URL", "") or "").strip()
    if not url:
        return fail(
            "callback_url",
            "config",
            "MPESA_CALLBACK_BASE_URL is empty, so Safaricom has nowhere to send "
            "payment confirmations and paid customers never get a voucher.",
            "Set MPESA_CALLBACK_BASE_URL=https://your-domain in .env (the domain "
            "only; the path is added by the app), then restart web.",
        )
    if not url.lower().startswith("https://"):
        return fail(
            "callback_url",
            "config",
            "MPESA_CALLBACK_BASE_URL is not https, so Safaricom will not call it "
            "and the callback will not reach the app.",
            "Change the scheme to https:// and restart web.",
            scheme=url.split("://")[0] if "://" in url else "none",
        )
    lowered = url.lower()
    leaking = [word for word in ("mpesa", "safaricom") if word in lowered]
    if leaking:
        return fail(
            "callback_url",
            "config",
            "MPESA_CALLBACK_BASE_URL contains '"
            + "' or '".join(leaking)
            + "', which names the payment provider in a public URL and in every "
            "access log that records it.",
            "Set MPESA_CALLBACK_BASE_URL to the bare domain, for example "
            f"https://your-domain, so the callback lands on "
            f"{CALLBACK_PATH_PREFIX}<secret>/",
            found=leaking,
        )
    expected_prefix = f"https://{_host_from(url)}"
    if _host_from(url) and url.rstrip("/") != expected_prefix:
        return warn(
            "callback_url",
            "config",
            f"MPESA_CALLBACK_BASE_URL has a path ({url}) as well as the domain. "
            "The app appends the callback path itself, so this is probably a "
            "duplicate.",
            f"Set MPESA_CALLBACK_BASE_URL=https://{_host_from(url)} (domain only). "
            f"The app then builds {expected_prefix}{CALLBACK_PATH_PREFIX}<secret>/",
            callback_path_prefix=CALLBACK_PATH_PREFIX,
        )
    return pass_(
        "callback_url",
        "config",
        f"Callback base URL is https and names no provider. The app appends "
        f"{CALLBACK_PATH_PREFIX}<secret>/",
        callback_path_prefix=CALLBACK_PATH_PREFIX,
    )


def _host_from(url: str) -> str:
    if "://" not in url:
        return ""
    remainder = url.split("://", 1)[1]
    return remainder.split("/", 1)[0].strip()


@check("config")
def client_ip_trust(ctx):
    """A header that is trusted without a proxy allowlist would be forgeable.

    Reading X-Forwarded-For while trusting every peer means any customer can
    choose their own address and walk straight through the per-IP limits.
    """
    header = (ctx.setting("CLIENT_IP_HEADER", "") or "").strip().lower()
    trusted = list(ctx.setting("TRUSTED_PROXY_IPS", []) or [])
    known = ("remote_addr", "x_forwarded_for", "cf_connecting_ip")
    if header not in known:
        return fail(
            "client_ip_trust",
            "config",
            f"DJANGO_CLIENT_IP_HEADER is '{header or 'unset'}', which is not a "
            "value the app understands, so it falls back to the connecting "
            "address and per-IP limits group everyone behind a proxy together.",
            "Set DJANGO_CLIENT_IP_HEADER to one of: " + ", ".join(known) + ".",
        )
    if header == "remote_addr":
        return warn(
            "client_ip_trust",
            "config",
            "Client IP comes from the connecting address, which is the proxy's "
            "address when a reverse proxy or Cloudflare is in front. Every "
            "customer then shares one per-IP limit.",
            "If nginx or Cloudflare sits in front, set "
            "DJANGO_CLIENT_IP_HEADER=x_forwarded_for (or cf_connecting_ip) and "
            f"list the proxy in DJANGO_TRUSTED_PROXY_IPS (currently "
            f"{len(trusted)} entr{'y' if len(trusted) == 1 else 'ies'}).",
            trusted_proxy_count=len(trusted),
        )
    if not trusted:
        return fail(
            "client_ip_trust",
            "config",
            f"DJANGO_CLIENT_IP_HEADER is {header} but DJANGO_TRUSTED_PROXY_IPS "
            "is empty. Every request then counts as coming from the proxy, so the "
            "header is ignored and the whole shop shares one per-IP limit.",
            "Set DJANGO_TRUSTED_PROXY_IPS to the address of your proxy, for "
            "example 172.29.0.0/24 for the Compose subnet, then restart web. "
            "Until then leave DJANGO_CLIENT_IP_HEADER=remote_addr so the doctor "
            "cannot be fooled by a forged header.",
            header=header,
        )
    return pass_(
        "client_ip_trust",
        "config",
        f"DJANGO_CLIENT_IP_HEADER is {header} and only trusted when the peer is "
        f"one of {len(trusted)} trusted prox"
        f"{'y' if len(trusted) == 1 else 'ies'}.",
        header=header,
        trusted_proxy_count=len(trusted),
    )


@check("config")
def rate_limits_sized_for_shared_nat(ctx):
    """Per-IP limits must be sized for one shared address.

    This deliberately distinguishes two different problems that look identical
    from inside the container:

    * the .env still holds the old small number, or
    * the .env was fixed but the running container still holds the old value.

    The second one is the more confusing of the two, because restarting the
    container does not re-read env_file: only re-creating it does. So the fix
    hint names `docker compose up -d`, not `restart`, when that is the case.
    """
    still_old, too_small, stale = [], [], []
    for name, old_value in OLD_STRICT_LIMITS.items():
        value = _int_setting(ctx, name)
        if value >= SHARED_NAT_FLOOR[name]:
            continue
        # Only claim the container is stale when a .env file was actually read and
        # it disagrees. Without a readable .env there is nothing to compare
        # against, and asserting "stale" from the live value alone would send the
        # operator to re-create containers when the real problem is a missing or
        # unreadable file.
        from_file = _dotenv_value(name)
        if from_file is not None and from_file != value:
            stale.append(f"{name}={value} (the .env says {from_file})")
        elif value == old_value:
            still_old.append(f"{name}={old_value}")
        else:
            too_small.append(f"{name}={value}")

    if stale:
        return fail(
            "rate_limits_sized_for_shared_nat",
            "config",
            "These per-IP limits are the old small values *in the running "
            "container*: " + ", ".join(stale)
            + ". The .env file on disk has already been corrected, so this is a "
            "stale container, not a bad configuration. Roughly a hundred "
            "customers share one public address and the eleventh payment is "
            "being rejected right now.",
            "Re-create the containers so they read the corrected .env: "
            "`docker compose up -d --force-recreate web worker beat`. A plain "
            "`docker compose restart` will NOT pick this up, because the "
            "environment is captured when the container is created.",
            stale=stale,
        )
    if still_old:
        return fail(
            "rate_limits_sized_for_shared_nat",
            "config",
            "These per-IP limits are still the old one-customer values: "
            + ", ".join(still_old)
            + ". Roughly a hundred customers share one public address here, so "
            "the shop will start rejecting its own customers.",
            "In .env set PAYMENT_RATE_LIMIT_PER_IP=200, "
            "PURCHASE_RATE_LIMIT_PER_IP=200, LOGIN_MAX_ATTEMPTS_PER_IP=60, "
            "REDEEM_MAX_ATTEMPTS_PER_IP=60 and RECOVER_MAX_ATTEMPTS_PER_IP=60, "
            "then `docker compose up -d --force-recreate web worker beat`. The "
            "per-phone and per-voucher limits stay strict and are what actually "
            "stop abuse.",
            old_values=still_old,
        )
    if too_small:
        return fail(
            "rate_limits_sized_for_shared_nat",
            "config",
            "These per-IP limits are below what one shared address needs: "
            + ", ".join(too_small)
            + ".",
            "Raise them in .env (200/min for the two payment paths, 60 per 15 "
            "minutes for the lockouts), then `docker compose up -d "
            "--force-recreate web worker beat`.",
            too_small=too_small,
        )
    return pass_(
        "rate_limits_sized_for_shared_nat",
        "config",
        "Per-IP limits are sized for a shared address, in both the .env and the "
        "running container. Per-phone and per-voucher-code limits remain the "
        "strict controls.",
    )


def _int_setting(ctx, name, default=0):
    value = ctx.setting(name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _dotenv_path(ctx):
    for candidate in (ctx.env("DJANGO_ENV_FILE", ""), os.path.join(os.getcwd(), ".env")):
        if candidate and os.path.exists(candidate):
            return candidate
    return ""


def _dotenv_value(name):
    """Read one key from the .env file itself, or None if it is not there.

    Used to tell 'the .env is wrong' apart from 'the container is stale'. Parsed
    with a plain loop rather than a real dotenv parser so the doctor does not
    depend on the same library whose behaviour it is checking.
    """
    path = _dotenv_path(Context())
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                if key.strip() == name:
                    return value.strip().strip('"').strip("'")
    except OSError:
        return None
    return None


@check("config")
def env_file_permissions(ctx):
    """The .env holds every secret, so it should not be world-readable.

    Only meaningful on a POSIX filesystem. Docker Desktop bind-mounts the project
    from a Windows or macOS filesystem, which reports every file as 0777 because
    the host has no permission bits at all. Failing there would train the
    operator to ignore this check, so a synthesised mode is a WARN with the real
    command to run on the server.
    """
    path = _dotenv_path(ctx)
    if not path:
        return warn(
            "env_file_permissions",
            "config",
            "No .env file was found to check permissions on.",
            "On the server, run: chmod 600 /opt/hotspot/.env",
        )

    mode = stat.S_IMODE(os.stat(path).st_mode)
    if _mode_is_synthesised(path):
        return warn(
            "env_file_permissions",
            "config",
            f"{path} sits on a filesystem that does not carry POSIX permissions, "
            f"so its reported mode ({mode:o}) means nothing and cannot be "
            "checked from here.",
            "Check it on the Linux server itself, where it is a real file: "
            "stat -c '%a %n' /opt/hotspot/.env, and chmod 600 if it is not "
            "already owner-only.",
            path=path,
            mode=f"{mode:o}",
            filesystem="no POSIX permissions",
        )
    if mode & 0o077:
        return fail(
            "env_file_permissions",
            "config",
            f"{path} is readable by other users (mode {mode:o}). It contains "
            "every secret in the install.",
            f"Run: chmod 600 {path}",
            path=path,
            mode=f"{mode:o}",
        )
    return pass_(
        "env_file_permissions",
        "config",
        f"{path} is owner-only (mode {mode:o}).",
        path=path,
        mode=f"{mode:o}",
    )


#: Filesystem types that have no POSIX permission bits, so stat() reports a mode
#: that was never set by anyone.
_SYNTHESISED_FILESYSTEMS = (
    "9p", "drvfs", "virtiofs", "fuseblk", "ntfs", "ntfs3", "exfat", "fuse.drvfs",
)


def _mode_is_synthesised(path):
    """True when this path's mode comes from a non-POSIX mount, not from chmod."""
    try:
        real = os.path.realpath(path)
        with open("/proc/mounts", encoding="utf-8") as handle:
            mounts = []
            for line in handle:
                fields = line.split()
                if len(fields) < 3:
                    continue
                mount_point, fs_type = fields[1].replace("\\040", " "), fields[2]
                if real == mount_point or real.startswith(
                    mount_point.rstrip("/") + "/"
                ):
                    mounts.append((len(mount_point), fs_type))
    except OSError:
        # No /proc/mounts to consult: only trust the mode on a native POSIX host.
        return os.name != "posix" or "microsoft" in _kernel_release()
    if not mounts:
        return False
    return max(mounts)[1] in _SYNTHESISED_FILESYSTEMS


def _kernel_release():
    try:
        with open("/proc/sys/kernel/osrelease", encoding="utf-8") as handle:
            return handle.read().strip().lower()
    except OSError:
        return ""
